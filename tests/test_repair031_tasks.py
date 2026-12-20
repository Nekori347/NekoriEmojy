"""Cross-stage regressions: real import/QQ workers and durable SQLite receipts."""
from pathlib import Path
from threading import Event,Thread
from time import monotonic,sleep
from types import SimpleNamespace,MethodType

import pytest
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QWidget,QPushButton,QApplication

from test_import_availability_031 import sources
from test_ocr_queue import app,context,wait
from services.task_recovery import ImportCheckpoint
from services.resource_import import ImportTarget
from fluent_ui.components.import_queue import ImportQueue
from fluent_ui.views.gallery_view import GalleryInterface


@pytest.fixture
def lab(context,app,monkeypatch):
    st,engine,svc=context
    st.ocr=svc;st.config.config['ocr_auto']=True
    queue=st.desktop_imports=ImportQueue(st,app)
    monkeypatch.setattr('services.crash_evidence.record_import',lambda *_a,**_kw:None)
    monkeypatch.setattr('services.send_sound.completed_sound',lambda *_:None)
    yield st,queue,svc,engine
    queue.shutdown()
    queue.deleteLater()


def checkpoint_rows(st,job):
    with st.index.connect(search=False) as db:
        return list(db.execute('SELECT kind,unit_id FROM task_checkpoints WHERE task_id=?',(job,)))


def test_stop_preceding_handoff_does_not_invent_an_interruption(lab,tmp_path,app,monkeypatch):
    st,queue,svc,_=lab
    entered,release=Event(),Event()
    original=svc.enqueue
    def held(*a,**kw):
        if kw.get('finish_import'):
            entered.set()
            assert release.wait(8)
        return original(*a,**kw)
    monkeypatch.setattr(svc,'enqueue',held)
    seen=[];faults=[]
    svc.control_failed.connect(faults.append)
    queue.changed.connect(lambda k:seen.append(queue.requests[k].state) if k in queue.requests else None)
    job=queue.submit(sources(tmp_path,1),ImportTarget(),QWidget())
    try:
        wait(app,entered.is_set)
        queue.cancel(job)
        wait(app,lambda:not checkpoint_rows(st,job))
    finally:release.set()
    wait(app,lambda:queue.worker is None and not svc.busy)
    req=queue.requests[job]
    assert req.state=='cancelled' and req.saved==1 and not req.errors
    assert 'interrupted' not in seen and not faults
    assert not checkpoint_rows(st,job) and job not in svc.jobs and len(st.index.resources())==1


def test_gui_stop_after_handoff_does_not_wait_on_sqlite(lab,tmp_path,app,monkeypatch):
    st,queue,svc,engine=lab
    inside,release=Event(),Event()
    real=engine.recognize
    def gated(*a,**kw):
        inside.set()
        assert release.wait(8)
        return real(*a,**kw)
    monkeypatch.setattr(engine,'recognize',gated)
    job=queue.submit(sources(tmp_path,1),ImportTarget(),QWidget())
    wait(app,lambda:queue.worker is None and queue.requests[job].state=='recognizing' and inside.is_set())
    locked=Event()
    def writer():
        with st.index.connect(search=False) as db:
            db.execute('BEGIN IMMEDIATE');locked.set();sleep(.65)
    thread=Thread(target=writer);thread.start()
    ticks=[]
    timer=QTimer();timer.setInterval(15);timer.timeout.connect(lambda:ticks.append(monotonic()))
    try:
        assert locked.wait(2)
        timer.start()
        begin=monotonic();queue.cancel(job);elapsed=monotonic()-begin
        wait(app,lambda:queue.requests[job].state=='cancelled')
        assert elapsed < .22 and any(now-begin < .25 for now in ticks),(elapsed,len(ticks))
        assert svc.jobs[job]['state']=='cancelled' and not checkpoint_rows(st,job)
    finally:
        timer.stop();release.set();thread.join()
    wait(app,lambda:not svc.busy)


@pytest.mark.parametrize('action',['resume','abandon'])
def test_partial_qq_import_and_ocr_have_independent_actions(lab,tmp_path,app,monkeypatch,action):
    from fluent_ui.views.qq_scan_view import QQScanInterface
    from fluent_ui.components.dialogs import NekoriDialog
    st,queue,svc,engine=lab
    image_paths=sources(tmp_path,3)
    dest=st.index.create_node('QQ_123_album')
    panel=SimpleNamespace(_current_worker=None,window=lambda:SimpleNamespace(storage=st),
                get_selected_qq=lambda:'123',getSelectedFolder=lambda:'album',_is_marketface=lambda:False)
    gate,release=Event(),Event()
    actual_save=st.save_file
    def pause(src,*args,**kwargs):
        result=actual_save(src,*args,**kwargs)
        if src==image_paths[1]:
            gate.set();assert release.wait(8)
        return result
    monkeypatch.setattr(st,'save_file',pause)
    def missing(*a,**kw):raise FileNotFoundError('unplugged source fixture')
    real=engine.recognize
    monkeypatch.setattr(engine,'recognize',missing)
    job=QQScanInterface.import_files_with_progress(panel,image_paths)
    try:
        wait(app,gate.is_set);st.delete_node(dest)
    finally:release.set()
    wait(app,lambda:queue.worker is None and not svc.busy)
    assert queue.requests[job].state=='failed' and queue.requests[job].saved==2
    assert svc.jobs[job]['state']=='waiting_source'
    assert {r[0] for r in checkpoint_rows(st,job)}=={'ocr'}
    view=QWidget()
    class Host:
        def __init__(self):self.named_tasks={}
        def upsert_task(self,k,title,**kw):self.named_tasks[k]=kw
        def remove_task(self,k):self.named_tasks.pop(k,None)
    host=view.feedback_host=Host()
    view.imports=queue;view.ocr=svc;view._dismissed_recovery_notices=set()
    for name in ('_sync_background_tasks','_recovery_options','_confirm_abandon_recovery','_forget_abandoned_notice'):
        setattr(view,name,MethodType(getattr(GalleryInterface,name),view))
    view._sync_background_tasks()
    ocr_key=next((key for key,v in host.named_tasks.items() if v['kind']=='ocr'),None)
    assert ocr_key and ocr_key!=job and host.named_tasks[job]['state']=='error'
    assert host.named_tasks[ocr_key]['state']=='interrupted'
    if action=='resume':
        monkeypatch.setattr(engine,'recognize',real)
        host.named_tasks[ocr_key]['resume']()
        active=view._recovery_dialog
        from services.i18n import t
        button=next(b for b in active.findChildren(QPushButton) if b.text()==t('继续任务'))
        button.click()
        wait(app,lambda:svc.jobs[job]['state']=='completed' and not svc.busy)
        view._sync_background_tasks()
        assert host.named_tasks[ocr_key]['state']=='success'
    else:
        QTimer.singleShot(0,lambda:QApplication.activeModalWidget().accept())
        host.named_tasks[ocr_key]['abandon']()
        wait(app,lambda:ocr_key not in host.named_tasks)
        assert svc.jobs[job]['state']=='cancelled'
    assert not checkpoint_rows(st,job) and host.named_tasks[job]['state']=='error'
    assert len(st.index.resources())==2 and all(Path(p).is_file() for p in image_paths)
    view.deleteLater()

def test_rejected_stop_releases_open_duplicate_decision_and_can_retry(lab,tmp_path,app,monkeypatch):
    st,queue,svc,_=lab
    st.config.config['ocr_auto']=False
    image=sources(tmp_path,1)[0]
    st.save_file(image)
    owner=QWidget()
    job=queue.submit([image],ImportTarget(),owner)
    wait(app,lambda:bool(queue._dialogs))
    real=svc.cancel_import
    def sealed(*a,**kw):raise RuntimeError('test control unavailable')
    monkeypatch.setattr(svc,'cancel_import',sealed)
    queue.cancel(job)
    wait(app,lambda:queue.worker is None)
    req=queue.requests[job]
    assert req.state=='stop_failed' and not queue._decisions and not queue._dialogs
    assert checkpoint_rows(st,job)
    monkeypatch.setattr(svc,'cancel_import',real)
    queue.cancel(job)
    wait(app,lambda:req.state=='cancelled')
    assert not checkpoint_rows(st,job) and Path(image).is_file()


def test_cancel_during_manifest_enumeration_leaves_no_orphan_units(lab,tmp_path,app,monkeypatch):
    from services import task_recovery
    st,queue,svc,_=lab
    entered,release=Event(),Event()
    identity=task_recovery.source_identity
    def held(path):
        entered.set()
        assert release.wait(8)
        return identity(path)
    monkeypatch.setattr(task_recovery,'source_identity',held)
    job=queue.submit(sources(tmp_path,2),ImportTarget(),QWidget())
    try:
        wait(app,entered.is_set)
        queue.cancel(job)
        wait(app,lambda:not checkpoint_rows(st,job))
    finally:release.set()
    wait(app,lambda:queue.worker is None)
    assert queue.requests[job].state=='cancelled' and not checkpoint_rows(st,job)
    assert not st.index.resources() and job not in svc.jobs


def test_durable_stop_rollback_and_retry(lab,tmp_path,app):
    st,queue,_,_=lab
    sources_=sources(tmp_path,1);key='retirement-rollback'
    ImportCheckpoint(st,key).create(sources_,ImportTarget(),None,False)
    queue.restore(QWidget())
    with st.index.connect(search=False) as db:
        db.execute("CREATE TRIGGER reject_retirement BEFORE DELETE ON task_checkpoints WHEN OLD.kind='import' BEGIN SELECT RAISE(ABORT,'fixture refused retirement'); END")
    queue.abandon(key)
    wait(app,lambda:queue.requests[key].state=='stop_failed')
    assert [k for k,_ in ImportCheckpoint.discover(st.index)]==[key]
    assert 'fixture refused retirement' in queue.requests[key].errors[-1]
    with st.index.connect(search=False) as db:db.execute('DROP TRIGGER reject_retirement')
    queue.cancel(key)
    wait(app,lambda:queue.requests[key].state=='cancelled')
    assert not checkpoint_rows(st,key) and Path(sources_[0]).is_file()
