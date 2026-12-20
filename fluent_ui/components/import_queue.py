"""A serial desktop import queue around the existing ImportThread/ResourceImporter."""
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass,field
import threading,uuid
from PySide6.QtCore import QObject,Signal,Slot,QTimer,QThread,QEvent,QEventLoop,Qt
from PySide6.QtWidgets import QApplication
from services.resource_import import ImportTarget
from services.ocr_service import ocr_service
from services.library_index import ROOT


# A bounded cadence, not a debounce: long jobs keep publishing visible
# updates; a quick job flushes immediately at its existing finish boundary.
_COMMIT_REFRESH_MS = 180


@dataclass
class ImportRequest:
    sources:list
    target:ImportTarget
    owner:object
    delete_after:bool=False
    id:str=field(default_factory=lambda:uuid.uuid4().hex)
    state:str='waiting'
    done:int=0
    total:int=0
    saved:int=0
    duplicates:int=0
    kept:int=0
    conflicts:int=0
    phase:str=''
    skipped:int=0
    failed:int=0
    paths:list=field(default_factory=list)
    errors:list=field(default_factory=list)
    operation:object=None
    result:object=None
    before:tuple|None=None
    kind:str='import'
    background:bool=False
    source_kind:str='unknown'
    stop_receipt:object=None
    stop_recovery_only:bool=False
    recovery_reason:str=''
    inbox_sources:dict=field(default_factory=dict)


class ImportQueue(QObject):
    changed=Signal(str)
    files_finished=Signal(object)
    resources_committed=Signal(object,object)
    duplicate_requested=Signal(object)
    batch_requested=Signal(object)
    _io_completed=Signal(str, str, object)

    def __init__(self,storage,parent):
        super().__init__(parent);self.storage=storage;self.requests={};self.waiting=deque();self.worker=None
        self.current=None;self._closing=False;self._decisions={};self._dialogs={}
        self._pending_batches={}
        self._inbox_claims={}
        self._inbox_skips={}
        self.changed.connect(self._release_inbox_sources)
        self._quit_deferred=False
        self._admission=ThreadPoolExecutor(max_workers=1,thread_name_prefix='import-admission')
        self._pending_io={}
        self._launch_id=None
        self._io_completed.connect(self._admission_result,Qt.QueuedConnection)
        self._settle_timer=QTimer(self);self._settle_timer.setSingleShot(True)
        self._settle_timer.timeout.connect(self._settle_worker)
        self._committed_paths=set();self._committed_parents=set()
        self._job_commit_paths=set();self._job_commit_parents=set()
        self._refresh_timer=QTimer(self);self._refresh_timer.setSingleShot(True)
        self._refresh_timer.timeout.connect(self._flush_committed)
        self.duplicate_requested.connect(self._show_duplicate)
        self.batch_requested.connect(self._show_batch)
        self.ocr=ocr_service(storage);self.ocr.changed.connect(self._ocr_changed)
        parent.aboutToQuit.connect(self.shutdown)

    def restore(self, owner):
        from services.task_recovery import ImportCheckpoint
        for rid,value in ImportCheckpoint.discover(self.storage.index):
            if rid in self.requests:continue
            request=ImportRequest(value['sources'],ImportTarget(value['parent'],value.get('position',0)),owner,id=rid,state='interrupted')
            request.before=tuple(value['before']) if value.get('before') else None
            request.delete_after=value.get('delete_after',False)
            request.phase=value.get('reason','发现未完成任务，请确认后继续')
            with self.storage.index.connect(search=False) as db:
                import json
                units=[json.loads(r[0]) for r in db.execute(
                    "SELECT payload FROM task_checkpoints WHERE task_id=? AND kind='import' AND unit_id!=''",(rid,))]
            request.recovery_reason=ImportCheckpoint.resume_block_reason(value,units)
            files=[u for u in units if not u['directory']]
            request.total=len(files) if value.get('planned') else len(request.sources)
            request.done=sum(u['state'] in {'done','skipped','failed'} for u in files)
            self.requests[rid]=request
        self.changed.emit('')

    def resume(self,rid):
        if self._closing or getattr(self.storage, '_library_switching', False):return
        request=self.requests[rid]
        if request.state not in {'interrupted','waiting_source'}:return
        reason=self.recovery_block_reason(rid)
        if reason:raise RuntimeError(reason)
        request.state='waiting';request.errors=[];request.paths=[]
        from services.crash_evidence import record_import
        record_import(rid,'queued',source=self._source_kind(request.sources),recovery=True)
        self.waiting.append(rid);self._track_active()
        self.changed.emit(rid);QTimer.singleShot(0,self,self._next)

    def recovery_block_reason(self,rid):
        # Dialog presentation uses the last known checkpoint state. Resume is
        # revalidated against SQLite by the worker before it can start.
        return self.requests[rid].recovery_reason

    def abandon(self,rid):
        request=self.requests.get(rid)
        if not request or request.state not in {'interrupted','waiting_source'}:return
        return self._stop(request,recovery_only=True)

    @staticmethod
    def _source_kind(sources):
        from services.resource_import import ImportBytes
        from PySide6.QtGui import QImage
        kinds={('ole_image' if isinstance(source,ImportBytes) else 'clipboard_image' if isinstance(source,QImage) else
                'network_url' if isinstance(source,str) and source.startswith(('http://','https://')) else
                'local_file' if isinstance(source,str) else 'unknown') for source in sources}
        return next(iter(kinds)) if len(kinds)==1 else 'mixed' if kinds else 'unknown'

    def inbox_candidate(self, path, stamp):
        return stamp is not None and path not in self._inbox_claims and self._inbox_skips.get(path) != stamp

    def prune_inbox_skips(self, present):
        for path in self._inbox_skips.keys() - present:
            del self._inbox_skips[path]

    def submit_inbox(self, sources, owner):
        sources = {path:stamp for path,stamp in sources.items() if self.inbox_candidate(path, stamp)}
        if not sources:
            return None
        rid = self.submit(sources, ImportTarget(), owner, delete_after=True, background=True,
                          inbox_sources=sources)
        self._inbox_claims.update(dict.fromkeys(sources, rid))
        return rid

    @Slot(str)
    def _release_inbox_sources(self, rid):
        request = self.requests.get(rid)
        if (request is None or not request.inbox_sources or self.current == rid
                or request.state not in {'completed', 'failed', 'cancelled', 'interrupted',
                                         'waiting_source', 'stop_failed', 'recognizing',
                                         'ocr_interrupted'}):
            return
        # The file work is terminal even if its independent OCR tail remains.
        for path in request.inbox_sources:
            if self._inbox_claims.get(path) == rid:
                del self._inbox_claims[path]
        request.inbox_sources.clear()

    def submit(self,sources,target,owner,*,delete_after=False,operation=None,kind='import',
               background=False,source_kind=None,inbox_sources=None):
        if self._closing or getattr(self.storage, '_library_switching', False):
            raise RuntimeError('正在加载…')
        if target.insert_position is None:target=ImportTarget(target.parent_node,0)
        request=ImportRequest(list(sources),target,owner,delete_after);request.total=len(request.sources)
        request.operation=operation
        request.kind=kind
        request.background=background
        request.inbox_sources=inbox_sources or {}
        if background:owner.window().installEventFilter(self)
        from services.crash_evidence import IMPORT_SOURCES
        request.source_kind=source_kind if source_kind in IMPORT_SOURCES else ('operation' if operation else self._source_kind(request.sources))
        self.requests[request.id]=request;self.waiting.append(request.id);self._track_active()
        sources=tuple(request.sources)
        portable=operation is None and all(isinstance(item,str) and not item.startswith(('http://','https://')) for item in sources)
        from services.task_recovery import ImportCheckpoint
        recovery=ImportCheckpoint(self.storage,request.id)
        self._run_admission(request.id,'persist',recovery.create,sources if portable else (),target,None,delete_after,
                            resolve_before=True,unsupported=not portable)
        self.changed.emit(request.id)
        return request.id

    @staticmethod
    def _discard_sources(request):
        from services.resource_import import ImportBytes
        # The queue owns these copied virtual-file payloads. If no worker
        # consumed them, releasing the list alone does not retire their bytes.
        for source in request.sources:
            if isinstance(source,ImportBytes):
                source.data=b''
                source.fallback_url=''
        request.sources.clear()

    @property
    def busy(self):
        return bool(self.worker or self.waiting or self._pending_io or self._decisions
                    or any(r.state=='stopping' for r in self.requests.values()))

    def _track_active(self):
        app=self.parent()
        if not hasattr(app, '_active_import_queues'):
            app._active_import_queues=set()
        app._active_import_queues.add(self)

    def _advance(self):
        self._next()
        if (self.worker is not None or self._pending_io
                or any(r.state=='stopping' for r in self.requests.values())):
            return
        if self._closing or not self.busy:
            getattr(self.parent(), '_active_import_queues', set()).discard(self)
            if self._quit_deferred:
                self._quit_deferred=False
                self.parent().quit()

    def _run_admission(self,rid,stage,function,*args,**kwargs):
        future=self._admission.submit(function,*args,**kwargs)
        self._pending_io[rid]=stage
        future.add_done_callback(lambda done:self._io_completed.emit(rid,stage,done))

    @Slot(str,str,object)
    def _admission_result(self,rid,stage,result):
        self._pending_io.pop(rid,None)
        request=self.requests[rid]
        if self._launch_id==rid:
            self._launch_id=None
        if stage=='persist':
            if result.exception() is None:
                request.before=result.result()
                from services.crash_evidence import record_import
                record_import(rid,'queued',source=request.source_kind,count=len(request.sources),recovery=False)
                if request.state=='stopping':
                    self._retire(request)
            elif request.state=='stopping':
                # create() is one transaction: a failed admission left nothing
                # for the stop writer to retire. No worker can have started.
                request.state='cancelled';self._discard_sources(request)
            else:
                request.state='failed';request.failed=1;self._discard_sources(request)
                request.errors.append(str(result.exception()))
            self.changed.emit(rid)
        elif request.state=='waiting' and not self._closing:
            error=result.exception()
            if error is None:
                header,position=result.result()
                if getattr(self.storage, '_library_switching', False):
                    request.state='interrupted';self.changed.emit(rid)
                else:
                    self._start_worker(request,header,position)
            else:
                request.state='interrupted'
                request.phase=str(error)
                from services.task_recovery import RecoveryWait
                if isinstance(error,RecoveryWait):
                    request.recovery_reason=request.phase
                else:
                    request.errors.append(request.phase)
                self.changed.emit(rid)
        self._advance()

    def _next(self):
        if self.worker or self._launch_id is not None or self._closing:return
        while self.waiting:
            rid=self.waiting[0];request=self.requests[rid]
            if request.state!='waiting':
                self.waiting.popleft();continue
            if rid in self._pending_io:return
            self.waiting.popleft()
            self._launch_id=rid
            from services.task_recovery import ImportCheckpoint
            recovery=ImportCheckpoint(self.storage,rid)
            self._run_admission(rid,'preflight',recovery.launch,request.target,request.before,resuming=bool(request.phase))
            return

    def _start_worker(self,request,header,position):
        from services.task_recovery import ImportCheckpoint
        recovery=ImportCheckpoint(self.storage,request.id)
        request.state='running';self.current=request.id
        self._job_commit_paths.clear();self._job_commit_parents.clear()
        from services.crash_evidence import record_import
        source=request.source_kind if request.source_kind!='unknown' else self._source_kind(request.sources)
        request.source_kind=source
        record_import(request.id,'worker_create',source=source,recovery=bool(request.phase))
        from fluent_ui.views.gallery_view import ImportThread
        try:
            worker=self.worker=ImportThread(request.sources,self.storage,request.target.parent_node,
                delete_after=request.delete_after,insert_position=position,parent=self)
        except Exception:
            # A Python exception here leaves no worker to emit finished/destroyed.
            self.current=None
            self._launch_failed(request,header,'worker_create')
            return
        record_import(request.id,'worker_ready',source=source,recovery=bool(request.phase))
        worker.job_id=request.id;worker.duplicate_resolver=lambda old,new:self._ask_duplicate(request,old,new)
        worker.duplicate_batch_resolver=lambda candidates:self._ask_batch(request,candidates)
        worker.operation=request.operation
        worker.inbox_sources=request.inbox_sources
        worker.finish_storage = self._finish_storage
        if header and not header.get('unsupported') and not header.get('delete_after'):
            recovery.resuming=bool(request.phase)
            worker.recovery=recovery
        worker.progress.connect(lambda done,total,r=request:self._progress(r,done,total))
        worker.stage.connect(lambda message,r=request:self._stage(r,message))
        worker.committed.connect(self._committed, Qt.QueuedConnection)
        worker.finished.connect(self._thread_finished, Qt.QueuedConnection)
        worker.destroyed.connect(self._worker_destroyed)
        self.changed.emit(request.id)
        try:
            worker.start(QThread.LowPriority)
        except Exception:
            # A wrapper can fail after native launch. Never dispose a live
            # worker or commit its result twice; finished still owns it.
            if worker.isRunning() or worker.isFinished():
                return
        else:
            if worker.isRunning() or worker.isFinished():
                return
        # Native start can also return without creating a thread. Keep the
        # normal destroyed -> advance boundary even for a never-started worker.
        self._launch_failed(request,header,'worker_ready')
        worker.deleteLater()
        return

    def _launch_failed(self,request,header,stage):
        from services.crash_evidence import record_import
        from services.task_recovery import ImportCheckpoint
        record_import(request.id,stage,'unexpected',source=request.source_kind)
        # No import ran. Keep the checkpoint and let the user retry local files.
        request.state='interrupted'
        request.recovery_reason=ImportCheckpoint.resume_block_reason(header,())
        if header.get('unsupported'):
            request.state='waiting_source'
            request.phase='此任务需要重新提供来源，不能安全重放'
            self._discard_sources(request)
        elif header.get('delete_after'):
            request.phase='删除来源任务需人工核对，不能自动重放'
        else:
            request.phase='发现未完成任务，请确认后继续'
        if self.worker is None:
            self.changed.emit(request.id)

    def _progress(self,request,done,total):
        request.done=done;request.total=total;self.changed.emit(request.id)

    def _stage(self,request,message):
        request.phase=message;self.changed.emit(request.id)

    @Slot(object, object)
    def _committed(self,paths,parents):
        first_resource = bool(paths) and not self._job_commit_paths
        self._committed_paths.update(paths);self._committed_parents.update(parents)
        self._job_commit_paths.update(paths);self._job_commit_parents.update(parents)
        if first_resource:
            self._flush_committed()  # Directory-only deltas never consume the first resource.
        elif not self._refresh_timer.isActive():
            self._refresh_timer.start(_COMMIT_REFRESH_MS)

    @Slot()
    def _flush_committed(self, *, all_parents=False):
        self._refresh_timer.stop()
        if not all_parents and not (self._committed_paths or self._committed_parents):
            return
        paths=self._committed_paths;parents=self._committed_parents
        self._committed_paths=set();self._committed_parents=set()
        self.resources_committed.emit(paths, None if all_parents else parents)

    @Slot()
    def _thread_finished(self):
        if self.sender() is self.worker and self.worker is not None:
            self._settle_worker()

    @Slot()
    def _settle_worker(self):
        worker=self.worker
        if worker is None:return
        # finished may precede native thread-local cleanup. Keep ownership;
        # check completion without suspending the GUI or starting the successor.
        if not worker.wait(0):
            self._settle_timer.start(20)
            return
        request=self.requests[self.current]
        from services.crash_evidence import record_import
        record_import(request.id,'thread_end',source=request.source_kind)
        saved,duplicates,failed=worker.outcome
        if not worker.result_emitted:
            record_import(request.id,'finalize','worker_ended')
            failed+=int(not worker.cancel_event.is_set())
        record_import(request.id,'result_commit',saved=saved,duplicates=duplicates,failed=failed)
        try:self._finished(worker,request,saved,duplicates,failed)
        except Exception:
            from services.crash_evidence import record_import
            record_import(request.id,'finalize','result_commit',saved=saved,duplicates=duplicates,failed=failed)
            if request.state not in {'stopping','stop_failed'}:
                request.state='interrupted'
                request.phase='发现未完成任务，请确认后继续'
        finally:
            if request.state not in {'waiting_source', 'interrupted'}:
                request.sources.clear()
            worker.deleteLater()

    @Slot()
    def _worker_destroyed(self):
        request_id=self.current
        self.worker=None;self.current=None
        self._settle_stop(self.requests[request_id])
        self._release_inbox_sources(request_id)
        # Start the next worker after the old QObject destructor returns.
        def advance():
            self.changed.emit(request_id)
            self._advance()
        QTimer.singleShot(0,self,advance)

    def _finish_storage(self, worker):
        """Run on the import thread, while its library is still owned by this queue."""
        if worker.recovery_waiting or worker.cancel_event.is_set():
            return None
        from services.task_recovery import ImportCheckpoint
        source=ImportCheckpoint(self.storage,worker.job_id)
        saved, duplicates, failed = worker.outcome
        completed = not worker.cancel_event.is_set() and (not failed or saved or duplicates)
        if completed and worker.result_paths and self.storage.config.get('ocr_auto', False) and self.ocr.available:
            # Only portable imports have per-unit acceptance receipts. Retain
            # existing best-effort path resolution for custom/volatile sources.
            ids=(source.accepted_resource_ids() if worker.recovery is not None else
                 [rid for rid in self.storage.index.resource_ids(dict.fromkeys(worker.result_paths)) if rid])
            if ids:
                # The OCR writer transfers recovery ownership in the exact
                # transaction that admits its durable work and returns the ID.
                return self.ocr.enqueue(ids,automatic=True,job_id=worker.job_id,origin='import',
                                        wait_for_commit=True,finish_import=True,import_cancel=worker.cancel_event)
        source.forget()
        return None

    def _finished(self,worker,request,saved,duplicates,failed):
        request.saved=saved;request.duplicates=duplicates;request.failed=failed
        request.kept=worker.kept_count
        request.paths=list(dict.fromkeys(worker.result_paths));request.errors=list(worker.errors)
        request.result=worker.result
        request.skipped=worker.cancelled_count
        if request.inbox_sources:
            self._inbox_skips.update({path:request.inbox_sources[path] for path in worker.inbox_skipped
                                      if path in request.inbox_sources})
        # Recovery may include units accepted on an earlier run, and custom
        # operations don't use the normal commit stream. Reconcile those once,
        # alongside the tail already waiting for the GUI.
        missing = set(request.paths) - self._job_commit_paths
        if missing:
            self._committed_paths.update(missing)
            self._committed_parents.update(self._job_commit_parents)
            self._committed_parents.update((ROOT, request.target.parent_node))
        from services.resource_import import ProgressiveImport
        self._flush_committed(all_parents=request.operation is not None and not isinstance(request.operation, ProgressiveImport))
        self._job_commit_paths.clear();self._job_commit_parents.clear()
        terminal='cancelled' if worker.cancel_event.is_set() else 'failed' if failed and not (saved or duplicates) else 'completed'
        if isinstance(worker.result,dict) and worker.result.get('target_lost'):
            terminal='failed'  # Partial catalog successes remain in request.paths.
        if worker.recovery_waiting:terminal='waiting_source';request.phase=worker.recovery_waiting
        elif self._closing and worker.cancel_event.is_set():terminal='interrupted'
        if request.state in {'stopping','stop_failed'}:
            if worker.finalize_error:request.errors.append(worker.finalize_error)
            self.files_finished.emit(request)
            return  # The stop receipt owns the terminal transition.
        request.state='finalizing';self.changed.emit(request.id)
        self.files_finished.emit(request)
        if request.state in {'stopping','stop_failed'}:return
        request.state=terminal
        if terminal=='completed' and worker.new_resource_count>0 and failed==0:
            from services.send_sound import completed_sound
            completed_sound(self.storage.config,'import')
        if worker.finalize_error:
            request.errors.append(worker.finalize_error)
            request.phase = worker.finalize_error
            request.state = 'interrupted'
        elif worker.ocr_job and terminal == 'completed':
            # A committed root image can have independent OCR even though its
            # QQ destination disappeared. OCR completion must not rewrite this failure.
            request.state = 'recognizing'
            self._ocr_changed()
        if request.state=='completed':request.done=request.total

    def _ocr_changed(self):
        for rid,request in tuple(self.requests.items()):
            if request.state not in {'recognizing','ocr_interrupted'}:continue
            job=self.ocr.jobs.get(rid)
            if job:
                request.state=('recognizing' if job['state']=='running' else 'ocr_interrupted'
                    if job['state'] in {'interrupted','waiting_source'} else 'completed'
                    if job['state']=='completed' else 'cancelled')
                if request.state=='completed':request.done=request.total
            self.changed.emit(rid)

    def cancel(self,rid):
        request=self.requests.get(rid)
        if not request or request.state in {'stopping','completed','cancelled','failed'}:return
        return self._stop(request,recovery_only=request.stop_recovery_only)

    def _stop(self,request,*,recovery_only):
        rid=request.id
        if self.current==rid and self.worker:self.worker.cancel()
        # Wake pending decisions even if durable control is unavailable.
        request.state='stopping'
        request.stop_recovery_only=recovery_only
        self._track_active()
        for key,(job,event,choice) in list(self._decisions.items()):
            if job==rid:
                choice[0]='skip';event.set()
                if key in self._dialogs:self._dialogs[key].abort()
                self._pending_batches.pop(key,None)
        if self._pending_io.get(rid)=='persist':
            # A delete written first would be a no-op and the later receipt
            # could resurrect a cancelled request. Retire only after create.
            self.changed.emit(rid)
            return None
        return self._retire(request)

    def _retire(self,request):
        from fluent_ui.components.ocr_controls import on_ocr_commit
        rid=request.id
        try:request.stop_receipt=self.ocr.cancel_import(rid,recovery_only=request.stop_recovery_only)
        except RuntimeError as exc:
            request.stop_receipt=None
            request.state='stop_failed';request.errors.append(str(exc));self.changed.emit(rid)
            self._advance()
            return
        on_ocr_commit(request.stop_receipt,self,lambda _:self._settle_stop(request))
        self.changed.emit(rid)
        return request.stop_receipt

    def _settle_stop(self,request):
        receipt=request.stop_receipt
        if request.state!='stopping' or self.current==request.id or receipt is None or not receipt.done():return
        error=receipt.exception()
        if error is None:
            request.state='cancelled';self._discard_sources(request)
        else:
            request.state='stop_failed';request.errors.append(str(error))
        self.changed.emit(request.id)
        QTimer.singleShot(0,self,self._advance)

    def _ask_duplicate(self,request,old,new):
        event=threading.Event();choice=['skip'];key=uuid.uuid4().hex
        self._decisions[key]=(request.id,event,choice)
        self.duplicate_requested.emit((key,request,old,new))
        while not event.wait(.05):
            if self._closing or (self.worker and self.worker.cancel_event.is_set()):break
        self._decisions.pop(key,None);return choice[0]

    def _show_duplicate(self,payload):
        key,request,old,new=payload
        if key not in self._decisions or request.state in {'cancelled','stopping','stop_failed'}:return
        from fluent_ui.components.duplicate_dialog import DuplicateDialog
        self._flush_committed()
        def decide(choice):
            item=self._decisions.get(key)
            if item:item[2][0]=choice;item[1].set()
            self._dialogs.pop(key,None)
        dialog=DuplicateDialog(request.owner.window(),old,new,decide)
        dialog.finished.connect(dialog.deleteLater)
        self._dialogs[key]=dialog;dialog.show()

    def _ask_batch(self,request,candidates):
        event=threading.Event();choice=[None];key=uuid.uuid4().hex
        self._decisions[key]=(request.id,event,choice)
        self.batch_requested.emit((key,request,candidates))
        while not event.wait(.05):
            if self._closing or self.worker.cancel_event.is_set():break
        self._decisions.pop(key,None)
        return choice[0] if isinstance(choice[0],list) else ['skip']*len(candidates)

    def _show_batch(self,payload):
        key,request,candidates=payload
        if key not in self._decisions or request.state in {'cancelled','stopping','stop_failed'}:return
        from fluent_ui.components.duplicate_dialog import DuplicateBatchDialog
        request.state='decision';request.conflicts=len(candidates);self.changed.emit(request.id)
        request.saved,request.duplicates,request.failed=self.worker.staged_counts
        request.paths=list(dict.fromkeys(self.worker.result_paths))
        # The already accepted items should be available when the user is
        # asked about the remaining duplicates, even inside one timer window.
        self._flush_committed()
        self.files_finished.emit(request)
        def decide(choices):
            item=self._decisions.get(key)
            if item:item[2][0]=choices;item[1].set()
            if not self._closing and request.state=='decision':request.state='running';self.changed.emit(request.id)
            self._dialogs.pop(key,None)
        def show():
            dialog=DuplicateBatchDialog(request.owner.window(),candidates,self.storage,decide)
            dialog.finished.connect(dialog.deleteLater)
            self._dialogs[key]=dialog;dialog.show()
        owner=request.owner.window()
        if request.background and not (owner.isVisible() and not owner.isMinimized() and owner.isActiveWindow()):
            self._pending_batches[key]=(request,show)
        else:show()

    def eventFilter(self,watched,event):
        if event.type()==QEvent.WindowActivate:
            for key,(request,show) in tuple(self._pending_batches.items()):
                if request.owner.window() is watched:
                    self._pending_batches.pop(key,None)
                    if key in self._decisions and request.state=='decision':show()
        return False

    def _request_stop(self):
        self._closing=True
        self._pending_batches.clear()
        # run() may have committed and returned while Windows is still unwinding
        # the native thread. Do not relabel an already completed import interrupted.
        if self.worker is not None and not self.worker.isFinished():
            self.worker.cancel()
        for _,event,choice in tuple(self._decisions.values()):choice[0]='skip';event.set()
        for dialog in tuple(self._dialogs.values()):dialog.abort()

    def defer_quit(self):
        if self.worker is None and not self._pending_io and not self.busy:return False
        if not self._quit_deferred:
            self._quit_deferred=True
            self._request_stop()
            QTimer.singleShot(0,self,self._advance)
        return True

    def shutdown(self):
        self._request_stop()
        def idle():
            return (self.worker is None and not self._pending_io
                    and not any(r.state=='stopping' for r in self.requests.values()))
        if not idle():
            # Continue dispatching timers and publication receipts during
            # explicit teardown, without accepting new input.
            loop=QEventLoop()
            poll=QTimer();poll.setInterval(20)
            def check():
                if idle():loop.quit()
            poll.timeout.connect(check);poll.start()
            try:loop.exec(QEventLoop.ExcludeUserInputEvents)
            finally:poll.stop()
        self._admission.shutdown(wait=False)
        getattr(self.parent(), '_active_import_queues', set()).discard(self)


def import_queue(storage):
    if not hasattr(storage,'desktop_imports'):storage.desktop_imports=ImportQueue(storage,QApplication.instance())
    return storage.desktop_imports
