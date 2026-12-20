"""Task-owned temp failures and missing business signals in real Qt queues."""
import time
from io import BytesIO
from pathlib import Path
from unittest.mock import patch
from PIL import Image
from PySide6.QtCore import QByteArray, QMimeData
from PySide6.QtTest import QTest
from shiboken6 import isValid
from services.clipboard import ClipboardService
from services.resource_import import ImportTarget
from test_wpa_import_diagnostics import rig,web,execute,events
from test_phase2_interaction import surface


def settle(s,ids):
    deadline=time.monotonic()+15
    while time.monotonic()<deadline:
        QTest.qWait(10)
        if s.g.imports.worker is None and all(s.g.imports.requests[i].state not in {'running','waiting','finalizing'} for i in ids):break
    assert s.g.imports.worker is None
    return [s.g.imports.requests[i] for i in ids]


def test_ole_queue_joins_and_destroys_each_worker_before_next(rig, monkeypatch):
    from fluent_ui.views.gallery_view import ImportThread

    queue = rig.g.imports
    initialize = ImportThread.__init__
    workers = []
    previous_valid = []
    completions = []

    def observe(worker, *args, **kwargs):
        if workers:
            previous_valid.append(isValid(workers[-1]))
        initialize(worker, *args, **kwargs)
        workers.append(worker)

    monkeypatch.setattr(ImportThread, '__init__', observe)
    queue.files_finished.connect(
        lambda request: completions.append((request.id, queue.worker.isRunning()))
    )
    ids = []
    sources = []
    for color in ('red', 'green', 'blue', 'yellow'):
        with BytesIO() as buffer:
            Image.new('RGB', (37, 29), color).save(buffer, 'PNG')
            mime = QMimeData()
            mime.setData('application/x-qt-windows-mime;value="FileContents";index=0',
                         QByteArray(buffer.getvalue()))
        kind, source = ClipboardService.importable_payload(mime, rig.storage.SUPPORTED_FORMATS)
        assert kind == 'image_bytes'
        del mime
        sources.append(source)
        ids.append(rig.g._import_clipboard_payload(rig.parent, kind, source))

    requests = settle(rig, ids)
    assert completions == [(rid, False) for rid in ids]
    assert [(r.source_kind, r.state, r.saved) for r in requests] == [('ole_image', 'completed', 1)] * 4
    assert all(not source.data for source in sources)
    assert previous_valid == [False] * 3 and not isValid(workers[-1])


def test_native_tail_keeps_gui_responsive_and_holds_next(rig,monkeypatch):
    import threading
    from PySide6.QtCore import QTimer,Qt
    from fluent_ui.views.gallery_view import ImportThread
    queue=rig.g.imports;start=ImportThread.start
    entered=threading.Event();release=threading.Event()
    workers=[];next_after_destroy=[];ticks=[]
    def wrapped(worker,*args):
        if not workers:
            def delay_native_return():
                entered.set();release.wait(12)
            # Production queued handler has already been connected. The GUI
            # receives finished while this direct callback holds the OS thread.
            worker.finished.connect(delay_native_return,Qt.DirectConnection)
        else:
            next_after_destroy.append(not isValid(workers[-1]))
        workers.append(worker);return start(worker,*args)
    monkeypatch.setattr(ImportThread,'start',wrapped)
    ids=[]
    for color in ('red','green'):
        path=rig.tmp/(color+'-native-tail.png')
        Image.new('RGB',(43,31),color).save(path)
        ids.append(queue.submit([str(path)],ImportTarget(rig.parent),rig.g))
    try:
        until=time.monotonic()+8
        while not entered.is_set() and time.monotonic()<until:QTest.qWait(5)
        assert entered.is_set()
        QTimer.singleShot(0,lambda:ticks.append(True))
        QTest.qWait(80)
        assert ticks and len(workers)==1 and isValid(workers[0])
        assert not workers[0].wait(0) and queue.worker is workers[0]
        assert queue.requests[ids[1]].state=='waiting'
    finally:
        release.set()
    assert all(r.state=='completed' for r in settle(rig,ids))
    assert next_after_destroy==[True] and not isValid(workers[-1])


def test_import_worker_exposes_the_native_finished_signal():
    from fluent_ui.views.gallery_view import ImportThread

    assert ImportThread.staticMetaObject.indexOfSignal('finished(int,int,int)') == -1


def test_cleanup_permission_partial_then_next_exact_once(rig,web):
    s=rig;q=s.g.imports;results=[];q.files_finished.connect(lambda r:results.append(r.id))
    before=len(s.storage.index.resources());unlink=Path.unlink;owned=[]
    def denied(path,*args,**kwargs):
        if path.suffix=='.tmp':owned.append(str(path));raise PermissionError('private locked path')
        return unlink(path,*args,**kwargs)
    source=s.tmp/'untouched-original.png';Image.new('RGB',(47,37),(71,11,91)).save(source)
    original=source.read_bytes()
    with patch.object(Path,'unlink',denied):
        a=q.submit([web+'/ok.png',web+'/denied'],ImportTarget(s.parent),s.g)
        b=q.submit([str(source)],ImportTarget(s.child),s.g)
        first,second=settle(s,[a,b])
    assert (first.saved,first.failed,first.state)==(1,1,'completed')
    assert (second.saved,second.failed,second.state)==(1,0,'completed')
    assert results.count(a)==results.count(b)==1
    assert source.read_bytes()==original and len(s.storage.index.resources())==before+2
    assert any(e.get('stage')=='cleanup' and e.get('error')=='permission' for e in events(s))
    assert owned
    # Only clean synthetic mkstemp remnants after releasing this test's lock.
    for name in set(owned):Path(name).unlink(missing_ok=True)
    with s.storage.index.connect() as db:
        assert db.execute('PRAGMA integrity_check').fetchone()[0]=='ok'
        assert not db.execute('PRAGMA foreign_key_check').fetchall()


def test_native_finish_without_business_result_releases_queue(rig,monkeypatch):
    from fluent_ui.views.gallery_view import ImportThread
    s=rig;q=s.g.imports;run=ImportThread.run;results=[];q.files_finished.connect(lambda r:results.append(r.id))
    calls=[]
    def silent(worker):
        calls.append(worker)
        if len(calls)==1:return  # actual QThread ends, no business result
        run(worker)
    monkeypatch.setattr(ImportThread,'run',silent)
    path=s.tmp/'native-next.png';Image.new('RGB',(45,35),'orange').save(path)
    a=q.submit([str(path)],ImportTarget(s.parent),s.g)
    b=q.submit([str(path)],ImportTarget(s.parent),s.g)
    first,second=settle(s,[a,b])
    assert first.state=='failed' and first.failed==1
    assert second.saved==1 and second.state=='completed'
    assert results.count(a)==results.count(b)==1
    assert any(e.get('error')=='worker_ended' for e in events(s))
    # A callback without the active native sender cannot emit a second result.
    q._thread_finished()
    assert results.count(a)==1 and q.worker is None


def test_unexpected_after_partial_keeps_counts_context_and_next(rig,monkeypatch):
    from fluent_ui.views.gallery_view import ImportThread
    s=rig;q=s.g.imports;original=ImportThread._run_import;calls=[];cleared=[]
    def broken(worker):
        calls.append(worker)
        if len(calls)>1:return original(worker)
        # Exercise the real importer and wrapper, then fail after one accepted item.
        from services.crash_evidence import ImportTrace
        c=s.storage.import_context;c.job_id=worker.job_id
        worker.trace=ImportTrace(worker.job_id);c.import_trace=worker.trace
        result=s.storage.import_paths(worker.sources,ImportTarget(s.parent))
        worker.result_paths=result.paths;worker.new_resource_count=result.imported
        worker.outcome=(result.imported,result.duplicates,len(result.errors))
        raise RuntimeError('synthetic unexpected end')
    monkeypatch.setattr(ImportThread,'_run_import',broken)
    # Check the worker-local context after outer cleanup, before QThread returns.
    emit=ImportThread._emit_result
    def observed(worker,*counts):
        if len(calls)==1:
            c=s.storage.import_context
            cleared.append(c.job_id=='' and c.import_trace is None and c.committed is None)
        return emit(worker,*counts)
    monkeypatch.setattr(ImportThread,'_emit_result',observed)
    path=s.tmp/'partial.png';Image.new('RGB',(41,43),'pink').save(path)
    result=execute(s,[str(path)])
    assert (result.saved,result.failed,result.state)==(1,1,'completed') and cleared==[True]
    assert execute(s,[str(path)]).duplicates==1


def test_duplicate_cancel_and_business_native_exact_once(rig):
    s=rig;counts=[];s.g.imports.files_finished.connect(lambda r:counts.append(r.id))
    path=s.tmp/'duplicate.png';Image.new('RGB',(51,43),'navy').save(path)
    first=execute(s,[str(path)])
    second=execute(s,[str(path)])
    assert first.saved==1 and second.duplicates==1 and second.saved==0
    q=s.g.imports
    cancelled=q.submit([str(path)],ImportTarget(s.parent),s.g);q.cancel(cancelled)
    from test_phase2_interaction import wait_until
    assert wait_until(lambda:q.requests[cancelled].state=='cancelled' and not q.busy)
    assert counts.count(first.id)==counts.count(second.id)==1 and counts.count(cancelled)==0


def test_result_commit_failure_releases_queue_without_replay(rig,monkeypatch):
    s=rig;q=s.g.imports;original=q._finished;calls=[]
    def failure(*args):
        calls.append(True)
        if len(calls)==1:raise OSError('synthetic result commit failure')
        return original(*args)
    monkeypatch.setattr(q,'_finished',failure)
    path=s.tmp/'commit.png';Image.new('RGB',(49,47),'teal').save(path)
    result=execute(s,[str(path)])
    assert result.state=='interrupted'
    assert execute(s,[str(path)]).duplicates==1
    assert any(e.get('error')=='result_commit' for e in events(s))
