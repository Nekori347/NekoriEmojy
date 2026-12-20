"""A single, cancelable library OCR queue. Existing storage remains authoritative."""
from collections import deque
from concurrent.futures import ThreadPoolExecutor
import logging
import json
import threading
import uuid
from PySide6.QtCore import QObject,Signal
from services.ocr_component import OcrComponent,OcrProcess
from services.ocr_data import OCR_VERSION,source_stamp


class OcrService(QObject):
    changed=Signal()
    text_changed=Signal(str)
    imported=Signal(str)
    control_failed=Signal(str)
    component_finished=Signal(bool,str)
    component_removed=Signal()

    def __init__(self,storage,parent=None,process=None,*,start=True):
        super().__init__(parent)
        self.storage=storage
        self.config=storage.config
        self.component=OcrComponent(self.config.base_dir)
        self.process=process or OcrProcess(self.component)
        # Commands must not take the inference condition (or a SQLite writer)
        # on the Qt thread. A *library-owned*, lazy FIFO like SendTargetService's
        # recent writer also allows edits/cancellation during blocked inference.
        self._controls=ThreadPoolExecutor(max_workers=1,thread_name_prefix="NekoriOCRControl")
        self._admission=threading.RLock();self._control_count=0
        self._sealed=False;self._library_request=None
        self._condition=threading.Condition()
        self._queue=deque();self._pending=set()
        self._thread=None;self._closing=False;self._generation=0;self._busy=False
        self._install_thread=None;self._install_busy=False;self._install_cancel=threading.Event()
        self.install_state='';self.install_error='';self.download=(0,0)
        self.summary=json.loads(storage.index.meta('ocr_task_summary','{}'))
        self.jobs={job['id']:job for job in json.loads(storage.index.meta('ocr_task_jobs','[]'))}
        self.session_jobs=set()
        if self.summary.get('id') and self.summary['id'] not in self.jobs:self.jobs[self.summary['id']]=self.summary
        self._current_job=None;self._active_item=None
        self._import_callback = None
        self.imported.connect(self._auto_enqueue)
        self.component_finished.connect(self._on_component_finished)
        self.component_removed.connect(self._on_removed)
        if start:
            self.start()

    def start(self):
        """Recover saved jobs after the owning Library becomes active."""
        if self._import_callback is not None or self._closing:
            return
        recover=False
        for job in self.jobs.values():
            if job.get('state') == 'running':
                job['state'] = 'interrupted';recover=True
        if self.summary.get('id'):
            self.summary = self.jobs[self.summary['id']]
        if self.jobs:
            self._dispatch(self._recover,recover)
        self._import_callback = self.imported.emit
        self.storage.import_listeners.append(self._import_callback)
        self.changed.emit()

    def _recover(self,state_changed):
        from services.task_recovery import ImportCheckpoint
        with self.storage.index.connect(search=False) as db:
            # Keep the legacy ownership decision and stale-unit cleanup in the
            # same transaction that reconciles the persisted OCR job state.
            ImportCheckpoint.retire_legacy_handoffs(db)
            if state_changed:self._write_summary(db)
            # The normal completion transaction already removed its units.
            # Only legacy/stale terminal receipts need a write on reopening.
            terminal=[(job['id'],) for job in self.jobs.values()
                      if job['state'] in {'completed','cancelled'} and db.execute(
                          "SELECT 1 FROM task_checkpoints WHERE task_id=? AND kind='ocr' LIMIT 1",
                          (job['id'],)).fetchone()]
            if terminal:db.executemany("DELETE FROM task_checkpoints WHERE task_id=? AND kind='ocr'",terminal)

    @property
    def available(self):return self.component.installed and not self.installing

    @property
    def installing(self):return self._install_busy

    @property
    def busy(self):return bool(self._control_count or self._busy or self._queue)

    def _dispatch(self, action, *args, **kwargs):
        with self._admission:
            if self._sealed or getattr(self.storage, '_library_switching', False):
                raise RuntimeError('图库已停止接收文字识别任务')
            self._control_count+=1
            def execute():
                try:
                    return action(*args, **kwargs)
                except Exception as exc:
                    logging.getLogger(__name__).exception("OCR control command failed")
                    self.control_failed.emit(str(exc))
                    raise
                finally:
                    with self._admission:self._control_count-=1
                    self.changed.emit()
            return self._controls.submit(execute)

    def _save_summary(self):
        with self.storage.index.connect(search=False) as db:
            self._write_summary(db)

    def _write_summary(self,db,job=None,updates=None):
        jobs = dict(self.jobs)
        if updates:jobs.update(updates)
        if job is not None:jobs[job['id']]=job
        jobs=list(jobs.values())
        recent = {job['id'] for job in jobs[-20:]}
        retained = [job for job in jobs if job['id'] in recent or job['state'] in
                    {'running', 'interrupted', 'waiting_source'}]
        db.executemany("INSERT INTO library_meta(key,value) VALUES (?,?) "
                           "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                           [('ocr_task_summary', json.dumps(job if job is not None else (updates or {}).get(self.summary.get('id'),self.summary), ensure_ascii=False)),
                            ('ocr_task_jobs', json.dumps(retained, ensure_ascii=False))])

    def has_checkpoints(self,job_id):
        with self.storage.index.connect(search=False) as db:
            return db.execute("SELECT 1 FROM task_checkpoints WHERE task_id=? AND kind='ocr' LIMIT 1",
                              (job_id,)).fetchone() is not None

    def _items(self,job_id,rid=None):
        with self.storage.index.connect(search=False) as db:
            return {r[0]:json.loads(r[1]) for r in db.execute(
                "SELECT unit_id,payload FROM task_checkpoints WHERE task_id=? AND kind='ocr'"+
                (' AND unit_id=?' if rid is not None else '')+' ORDER BY rowid',
                (job_id,rid) if rid is not None else (job_id,))}

    def _record_items(self,job_id,ids,force,overwrite,automatic,marker=None,job=None,finish_import=False,drop=()):
        # One batch read/transaction, no source stats or decoding on the GUI.
        records={r['id']:r for r in self.storage.index.resource_records([r for r in ids if not r.startswith('__')])}
        rows=[]
        for rid in ids:
            record=records.get(rid)
            rows.append((job_id,rid,'ocr',json.dumps(dict(state='pending',force=force,overwrite=overwrite,
                automatic=automatic,revision=self.storage.index._ocr_state(record)['revision'] if record else None,
                path=record['relative_path'] if record else None))))
        with self.storage.index.connect(search=False) as db:
            if finish_import:
                from services.task_recovery import ImportCheckpoint
                db.execute('BEGIN IMMEDIATE')
                ImportCheckpoint(self.storage,job_id).handoff(db)
                if drop:
                    db.executemany("DELETE FROM task_checkpoints WHERE task_id=? AND unit_id=? AND kind='ocr'",
                                   [(job_id,rid) for rid in drop])
            db.executemany('INSERT OR IGNORE INTO task_checkpoints VALUES (?,?,?,?)',rows)
            if marker:db.execute('DELETE FROM task_checkpoints WHERE task_id=? AND unit_id=?',(job_id,marker))
            self._write_summary(db,job)
            if finish_import and job['state']=='completed':
                db.execute("DELETE FROM task_checkpoints WHERE task_id=? AND kind='ocr'",(job_id,))

    def abandon(self,job_id):
        if self.jobs[job_id]['state'] not in {'interrupted','waiting_source'}:return
        return self.cancel(job_id=job_id)

    def resume(self,job_id):
        if self.jobs[job_id]['state'] not in {'interrupted','waiting_source'}:return
        if not self.available:raise RuntimeError('请先安装 OCR 组件')
        return self._dispatch(self._resume,job_id)

    def _resume(self,job_id):
        if self.jobs[job_id]['state'] not in {'interrupted','waiting_source'}:return
        items=self._items(job_id)
        if not items:raise RuntimeError('旧任务没有可靠的恢复清单')
        with self._condition:
            job=dict(self.jobs[job_id],state='running',error='')
            job['generation']+=1;job['total']=len(items)
            for name in ('done','failed','skipped'):job[name]=sum(v.get('outcome')==name for v in items.values())
            remaining=[(rid,item) for rid,item in items.items() if item['state']!='done']
            if not remaining:job['state']='completed'
            with self.storage.index.connect(search=False) as db:
                self._write_summary(db,job)
                if not remaining:
                    db.execute("DELETE FROM task_checkpoints WHERE task_id=? AND kind='ocr'",(job_id,))
            self.jobs[job_id]=self.summary=job
            self.session_jobs.add(job_id)
            for rid,item in remaining:
                self._queue.append((rid,item['force'],False,item['automatic'],job['generation'],job_id))
                self._pending.add((job_id,rid))
            self._ensure_thread();self._condition.notify_all()
        self.changed.emit()

    def _auto_enqueue(self,rid):
        if not self._closing and self.config.get('ocr_auto',False) and self.available:
            self.enqueue([rid],automatic=True)

    def enqueue(self,resource_ids,*,force=False,overwrite=False,automatic=False,job_id=None,origin='manual',
                wait_for_commit=False,finish_import=False,import_cancel=None):
        if finish_import and (not wait_for_commit or origin!='import' or not job_id):
            raise ValueError('OCR handoff requires a committed, matching import job')
        if wait_for_commit and threading.current_thread() is threading.main_thread():
            raise RuntimeError('OCR checkpoint waits belong to the import worker')
        if not self.available:raise RuntimeError('请先安装 OCR 组件')
        ids=tuple(dict.fromkeys(resource_ids))
        job_id=job_id or uuid.uuid4().hex
        receipt=self._dispatch(self._enqueue,job_id,ids,force,overwrite,automatic,origin,finish_import,import_cancel)
        # The importer may forget its source checkpoint only after durable handoff.
        if wait_for_commit:return receipt.result()
        return job_id

    def _enqueue(self,job_id,ids,force,overwrite,automatic,origin,finish_import=False,import_cancel=None):
        # Handoff and stop use the same FIFO. A stop submitted first retires
        # the source; the late handoff must not create OCR or report a fault.
        if finish_import and import_cancel is not None and import_cancel.is_set():return None
        with self._condition:
            before=self.jobs.get(job_id)
            if before and before['state']=='running':
                job=dict(before)
            else:
                job=dict(id=job_id,origin='automatic' if automatic and origin=='manual' else origin,
                         force=force,state='running',done=0,total=0,failed=0,skipped=0,error='',generation=(before or {}).get('generation',-1)+1)
            new=[rid for rid in ids if (job_id,rid) not in self._pending and (job_id,rid)!=self._active_item]
            drop=()
            if finish_import and before and before['state']!='running':
                # A legacy partial mixed receipt remains import-owned until
                # its source manifest completes. Do not repeat completed OCR
                # units when that same import eventually hands off.
                previous=self._items(job_id)
                if before.get('origin')=='import':
                    drop=previous.keys()-set(new)
                    finished={rid:item for rid,item in previous.items()
                              if rid in new and item.get('state')=='done'
                              and item.get('outcome') in {'done','failed','skipped'}}
                    new=[rid for rid in new if rid not in finished]
                    for item in finished.values():job[item['outcome']]+=1
                    job['total']+=len(finished)
                else:drop=previous.keys()
            job['total']+=len(new)
            if job['total']==sum(job[name] for name in ('done','failed','skipped')):
                job['state']='completed'
            self._record_items(job_id,new,force,overwrite,automatic,job=job,finish_import=finish_import,drop=drop)
            # Current inference may hold 'before'; preserve its dictionary identity.
            if before and before['state']=='running':
                before.update(job);job=before
            self.jobs[job_id]=self.summary=job
            self.session_jobs.add(job_id)
            for rid in new:
                self._pending.add((job_id,rid))
                self._queue.append((rid,force,overwrite,automatic,job['generation'],job_id))
            self._ensure_thread()
            self._condition.notify_all()
        return job_id

    def supplement(self,failed_only=False,*,force=False,job_id=None):
        """Resolve the library on the worker, not thousands of stats on the GUI."""
        with self._admission:
            existing=self._library_request or self._running_library()
            if existing:return existing
            if self._sealed:return
            if not self.available:raise RuntimeError('请先安装 OCR 组件')
            job_id=job_id or uuid.uuid4().hex
            previous=self.jobs.get(job_id,{})
            remaining=previous.get('resume_ids') if force and previous.get('state') in {'cancelled','interrupted'} else None
            ids=remaining if remaining is not None else ['__failed__' if failed_only else '__scan__']
            def submit():
                try:return self._enqueue(job_id,ids,force,False,False,'library')
                finally:
                    with self._admission:self._library_request=None
            self._dispatch(submit)
            self._library_request=job_id
        return job_id

    def _running_library(self):
        return next((j['id'] for j in tuple(self.jobs.values()) if j.get('origin')=='library' and j['state']=='running'),None)

    @property
    def library_busy(self):return bool(self._library_request or self._running_library())

    def _ensure_thread(self):
        if self._thread is None or not self._thread.is_alive():
            self._thread=threading.Thread(target=self._run,name='NekoriOCR',daemon=True)
            self._thread.start()

    def _run(self):
        while not self._closing:
            with self._condition:
                if self._closing:break
                if not self._queue:
                    self._busy=False
                    self._current_job=None;self._active_item=None
                    self._condition.wait(timeout=30)
                    if not self._queue:
                        self.process.close()
                        continue
                if self._closing:break
                rid,force,overwrite,automatic,generation,job_id=self._queue.popleft()
                self._pending.discard((job_id,rid));self._busy=True;self._current_job=job_id
                self._active_item=(job_id,rid);job=self.jobs[job_id]
            if generation!=job['generation']:continue
            if rid in {'__scan__','__failed__'}:
                records=self.storage.index.resources()
                ids=[r['id'] for r in records if rid!='__failed__' or self.storage.index._ocr_state(r)['status']=='failed']
                with self._condition:
                    if generation!=job['generation']:continue
                    job['total']-=1
                    self._record_items(job_id,ids,force,False,False,marker=rid)
                    for key in ids:
                        if (job_id,key) not in self._pending:
                            self._pending.add((job_id,key));self._queue.append((key,force,False,False,generation,job_id))
                            job['total']+=1
                    if not job['total']:job['state']='completed'
                    if self._active_item==(job_id,rid):self._active_item=None
                    self._save_summary()
                self.changed.emit();continue
            outcome='skipped';error='';state=None;stamp=None;checkpoint_committed=False
            try:
                if generation!=job['generation']:continue
                if automatic and not self.config.get('ocr_auto',False):continue
                record=self.storage.index.resource_by_id(rid)
                if not record:continue
                state=self.storage.index._ocr_state(record)
                item=self._items(job_id,rid).get(rid,{})
                if item.get('revision') is not None and (state['revision']!=item['revision'] or record['relative_path']!=item.get('path')):continue
                if state.get('manual') and not overwrite:continue
                stamp=source_stamp(self.storage.index,record)
                if item.get('source') and stamp!=item['source']:continue
                with self.storage.index.connect(search=False) as db:
                    from services.task_recovery import write_checkpoint
                    write_checkpoint(db,(job_id,rid),source=stamp)
                if not force and state['status'] in {'ready','empty'} and state.get('source')==stamp and state.get('version')==OCR_VERSION:
                    continue
                result=self.process.recognize(self.storage.index.absolute_path(record),stamp['thumbnail'])
                if generation!=job['generation']:
                    self.process.close();continue
                current=self.storage.index.resource_by_id(rid)
                if not current or source_stamp(self.storage.index,current)!=stamp:continue
                with self._condition:
                    if generation==job['generation'] and self.storage.index.commit_ocr(
                            rid,result,revision=state['revision'],source=stamp,version=OCR_VERSION,
                            overwrite=overwrite,checkpoint=(job_id,rid)):
                        outcome='done';checkpoint_committed=True;self.text_changed.emit(rid)
            except FileNotFoundError:
                self._cancel('waiting_source',job_id=job_id,expected_generation=generation,error='来源不可用，请重连原设备后继续')
            except Exception as exc:
                if generation!=job['generation'] or self._closing:
                    self.process.close();continue
                outcome='failed';error=str(exc)
                with self._condition:
                    if generation==job['generation'] and state is not None:
                        checkpoint_committed=self.storage.index.commit_ocr(rid,{},revision=state['revision'],source=stamp,
                            version=OCR_VERSION,overwrite=overwrite,error=error,checkpoint=(job_id,rid))
                self.process.close()
            finally:
                with self._condition:
                    if self._active_item==(job_id,rid):self._active_item=None
                    if generation==job['generation']:
                        updated=dict(job)
                        updated[outcome]=updated.get(outcome,0)+1
                        if error:updated['error']=error
                        if sum(updated[k] for k in ('done','failed','skipped'))>=updated['total']:
                            updated['state']='completed'
                        # commit_ocr already records a successful result and its
                        # unit receipt together. Settle skip/summary/retirement
                        # in ONE transaction rather than rewriting it 2-3 times.
                        with self.storage.index.connect(search=False) as db:
                            if not checkpoint_committed:
                                from services.task_recovery import write_checkpoint
                                write_checkpoint(db,(job_id,rid),state='done',outcome=outcome)
                            self._write_summary(db,updates={job_id:updated})
                            if updated['state']=='completed':
                                db.execute("DELETE FROM task_checkpoints WHERE task_id=? AND kind='ocr'",(job_id,))
                        job.update(updated)
                self.changed.emit()
        self.process.close()
        self._busy=False;self._current_job=None;self._active_item=None

    def edit(self,rid,text):
        return self._dispatch(self._edit,rid,text)

    def _edit(self,rid,text):
        self.storage.index.edit_ocr_text(rid,text)
        self.text_changed.emit(rid);self.changed.emit()

    def cancel(self,state='cancelled',*,job_id=None):
        return self._dispatch(self._cancel,state,job_id=job_id)

    def cancel_import(self,job_id,*,recovery_only=False):
        if recovery_only:
            # Abandon a suspended import only. A legacy same-ID OCR checkpoint
            # can still represent independent outstanding recognition.
            from services.task_recovery import ImportCheckpoint
            return self._dispatch(ImportCheckpoint(self.storage,job_id).forget)
        return self._dispatch(self._cancel,job_id=job_id,retire_import=True)

    def _cancel(self,state='cancelled',*,job_id=None,error=None,expected_generation=None,retire_import=False):
        with self._condition:
            selected=({job_id} & self.jobs.keys() if job_id else
                      {key for key,j in self.jobs.items() if j['state']=='running'})
            if retire_import:
                selected={key for key in selected if self.jobs[key]['state'] in {'running','interrupted','waiting_source'}}
            if not selected and not retire_import:return
            if expected_generation is not None and self.jobs[job_id]['generation']!=expected_generation:return
            updates={}
            for key in selected:
                job=dict(self.jobs[key])
                if job.get('force') and job.get('origin')=='library' and job['state']=='running':
                    remaining=[row[0] for row in self._queue if row[-1]==key]
                    if self._active_item and self._active_item[0]==key:remaining.insert(0,self._active_item[1])
                    job['resume_ids']=list(dict.fromkeys(remaining))
                job['generation']+=1;job['state']=state
                if error:job['error']=error
                updates[key]=job
            with self.storage.index.connect(search=False) as db:
                if retire_import:
                    from services.task_recovery import ImportCheckpoint
                    ImportCheckpoint(self.storage,job_id).forget_in(db)
                if state=='cancelled':
                    db.executemany("DELETE FROM task_checkpoints WHERE task_id=? AND kind='ocr'",
                                   [(key,) for key in selected])
                if updates:self._write_summary(db,updates=updates)
            for key,job in updates.items():self.jobs[key].update(job)
            self._queue=deque(row for row in self._queue if row[-1] not in selected)
            self._pending={pair for pair in self._pending if pair[0] not in selected}
            if self._active_item and self._active_item[0] in selected and self._busy:
                getattr(self.process,'interrupt',self.process.close)()
            self._condition.notify_all()
        self.changed.emit()

    def install(self,source=None):
        if self.installing:return
        cancelled=self.cancel()
        self._install_cancel.clear();self.install_error='';self.install_state='installing';self._install_busy=True
        def progress(state,done,total):
            self.install_state=state;self.download=(done,total);self.changed.emit()
        def run():
            try:
                cancelled.result()
                self.component.install(source,progress,self._install_cancel)
                self.install_state='installed';self._install_busy=False;self.component_finished.emit(True,'')
            except InterruptedError:
                self.install_state='cancelled';self.install_error='';self._install_busy=False
                self.component_finished.emit(False,'')
            except Exception as exc:
                self.install_state='failed';self.install_error=str(exc);self._install_busy=False
                self.component_finished.emit(False,str(exc))
        self._install_thread=threading.Thread(target=run,name='NekoriOCRInstall',daemon=True)
        self._install_thread.start();self.changed.emit()

    def _on_component_finished(self,ok,error):
        if ok:self.config.set('ocr_auto',True)
        self.changed.emit()

    def uninstall(self):
        def remove():
            self._cancel()
            self.process.close()
            self.component.uninstall()
            self.component_removed.emit()
        return self._dispatch(remove)

    def _on_removed(self):
        self.config.set('ocr_auto',False)
        self.install_state='';self.changed.emit()

    def close(self):
        if self._closing:
            return
        # Seal admission before the FIFO tail: all accepted durable handoffs
        # finish against the old library, never against the new one. Normal
        # library switching is gated on busy; application exit also drains.
        with self._admission:
            self._closing=self._sealed=True
            self._install_cancel.set()
            if self._import_callback is not None and self._import_callback in self.storage.import_listeners:
                self.storage.import_listeners.remove(self._import_callback)
            def retire():
                self._cancel('interrupted')
                with self._condition:self._condition.notify_all()
                if self._thread:self._thread.join()
            tail=(self._controls.submit(retire) if self._thread or self._control_count or self._busy else None)
        try:
            if tail is not None and not tail.done():
                # Teardown is a necessary durability barrier, but even a slow
                # outstanding writer must not stop Qt painting/timers.
                from PySide6.QtCore import QCoreApplication,QEventLoop,QThread,QTimer
                app=QCoreApplication.instance()
                if app and QThread.currentThread()==app.thread() and not app.closingDown():
                    loop=QEventLoop();timer=QTimer(loop);timer.setInterval(15)
                    timer.timeout.connect(lambda:loop.quit() if tail.done() else None)
                    timer.start();loop.exec(QEventLoop.ExcludeUserInputEvents);timer.stop()
            if tail is not None:tail.result()
        finally:
            self._controls.shutdown(wait=True)
            if self._install_thread:self._install_thread.join(timeout=2)


def ocr_service(storage, *, start=True):
    service=getattr(storage,'ocr',None)
    if service is None:
        from PySide6.QtCore import QCoreApplication
        app=QCoreApplication.instance()
        storage.ocr=service=OcrService(storage,app,start=start)
        if app:app.aboutToQuit.connect(service.close)
    return service
