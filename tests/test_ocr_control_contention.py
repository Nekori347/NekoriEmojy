"""Real GUI ingress and owner-bound OCR handoff with a held WAL writer."""
import json
import threading
import time
from PySide6.QtCore import QTimer,Qt
from test_ocr_queue import app,context,save,wait


def test_sqlite_writer_does_not_freeze_gui_or_claim_early_success(context,tmp_path,app):
    store,worker,svc=context
    path=save(store,tmp_path,"red.png","red");rid=store.index.resource(path)["id"]
    index=store.index
    held=threading.Event();unlock=threading.Event();finished=threading.Event()
    def other_writer():
        with index.connect(search=False) as db:
            db.execute("BEGIN IMMEDIATE")
            held.set()
            unlock.wait(3)
        finished.set()
    thread=threading.Thread(target=other_writer);thread.start()
    ticks=[];accepted=[]
    clock=QTimer();clock.setTimerType(Qt.PreciseTimer);clock.setInterval(15)
    clock.timeout.connect(lambda:ticks.append(time.monotonic()))
    try:
        assert held.wait(2);clock.start()
        def click():
            start=time.perf_counter();job=svc.enqueue([rid])
            accepted.append((job,time.perf_counter()-start))
        QTimer.singleShot(0,click)
        wait(app,lambda:len(ticks)>=12 and bool(accepted))
        job,elapsed=accepted[0]
        assert not finished.is_set() and svc.busy
        assert elapsed<.2 and job not in svc.jobs and worker.calls[path]==0
        assert not json.loads(index.meta("ocr_task_jobs","[]"))
        print(f"Qt enqueue={elapsed*1000:.1f}ms, heartbeats while writer held={len(ticks)}")
    finally:
        unlock.set();thread.join(3);clock.stop()
    wait(app,lambda:not svc.busy)
    assert svc.jobs[job]["state"]=="completed" and worker.calls[path]==1
    assert index.ocr_info(rid)["status"]=="ready"
    assert json.loads(index.meta("ocr_task_summary","{}"))["id"]==job
    assert not svc.has_checkpoints(job)


def test_import_receipt_waits_for_ocr_checkpoint_not_for_recognition(context,tmp_path,app):
    store,worker,svc=context
    store.config.set("ocr_auto",True)
    # Prevent the auto-import signal for this seed resource.
    store.import_listeners.remove(svc._import_callback)
    path=save(store,tmp_path,"blue.png","blue");rid=store.index.resource(path)["id"]
    worker.block_on=path;worker.release.clear()
    started=threading.Event();accepted=[]
    def finish_import():
        started.set()
        accepted.append(svc.enqueue([rid],job_id="import-held",origin="import",automatic=True,wait_for_commit=True))
    importer=threading.Thread(target=finish_import)
    with store.index.connect(search=False) as db:
        db.execute("BEGIN IMMEDIATE");importer.start();assert started.wait(2)
        wait(app,lambda:svc.busy)
        assert importer.is_alive() and not accepted
    importer.join(3)
    try:
        assert accepted==["import-held"] and worker.started.wait(2)
        assert svc.jobs["import-held"]["state"]=="running" and svc.has_checkpoints("import-held")
        receipt=svc.edit(rid,"manual")
        wait(app,receipt.done)
        assert receipt.exception() is None and store.index.ocr_info(rid)["text"]=="manual"
    finally:worker.release.set()
    wait(app,lambda:not svc.busy)
    assert store.index.ocr_info(rid)["text"]=="manual"

def test_active_recognition_transaction_does_not_own_qt_ingress(context,tmp_path,app,monkeypatch):
    from services import task_recovery
    store,worker,svc=context
    ids=[store.index.resource(save(store,tmp_path,name,colour))["id"]
         for name,colour in [("red.png","red"),("green.png","green")]]
    ready=threading.Event();release=threading.Event()
    write=task_recovery.write_checkpoint
    def held(db,key,**values):
        if key==("held",ids[0]) and values.get("outcome")=="done":
            assert db.in_transaction
            ready.set();release.wait(3)
        return write(db,key,**values)
    monkeypatch.setattr(task_recovery,"write_checkpoint",held)
    svc.enqueue(ids[:1],job_id="held")
    wait(app,ready.is_set)
    try:
        clock=QTimer();clock.setInterval(15);ticks=[]
        clock.timeout.connect(lambda:ticks.append(time.monotonic()));clock.start()
        started=time.monotonic()
        assert svc.enqueue(ids[1:],job_id="next")=="next"
        wait(app,lambda:len(ticks)>=5)
        assert time.monotonic()-started<1 and "next" not in svc.jobs
    finally:
        clock.stop();release.set()
    wait(app,lambda:not svc.busy)
    assert all(svc.jobs[key]["state"]=="completed" for key in ("held","next"))
    assert all(store.index.ocr_info(rid)["status"]=="ready" for rid in ids)


def test_failed_import_handoff_does_not_publish_job_or_release_source(context,tmp_path,app,monkeypatch):
    store,worker,svc=context
    rid=store.index.resource(save(store,tmp_path,"blue.png","blue"))["id"]
    def fail(*args,**kwargs):raise OSError("rejected checkpoint")
    monkeypatch.setattr(svc,"_write_summary",fail)
    result=[]
    def submit():
        try:svc.enqueue([rid],job_id="rejected",origin="import",wait_for_commit=True)
        except Exception as exc:result.append(str(exc))
    thread=threading.Thread(target=submit);thread.start();thread.join(3)
    assert result==["rejected checkpoint"] and "rejected" not in svc.jobs
    assert not svc.has_checkpoints("rejected") and not worker.calls

def test_close_drains_accepted_command_and_keeps_qt_alive(context,tmp_path,app):
    from PySide6.QtCore import QTimer
    store,worker,svc=context
    rid=store.index.resource(save(store,tmp_path,"red.png","red"))["id"]
    held=threading.Event();release=threading.Event()
    def writer():
        with store.index.connect(search=False) as db:
            db.execute("BEGIN IMMEDIATE");held.set();release.wait(3)
    thread=threading.Thread(target=writer);thread.start()
    ticks=[]
    timer=QTimer();timer.setInterval(20)
    def tick():
        ticks.append(True)
        if len(ticks)>=5:release.set()
    timer.timeout.connect(tick)
    try:
        assert held.wait(2)
        svc.enqueue([rid],job_id="draining");timer.start()
        svc.close()
    finally:
        release.set();timer.stop();thread.join(3)
    assert len(ticks)>=5 and svc.jobs["draining"]["state"]=="interrupted"
    assert svc.has_checkpoints("draining") and not svc._thread.is_alive()
    assert not worker.calls
