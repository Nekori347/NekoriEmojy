"""Admission keeps the Qt event loop alive without launching unrecorded imports."""
from pathlib import Path
from threading import Event, Thread, get_ident
from time import monotonic, sleep
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QWidget

from services.library_index import ROOT
from services.resource_import import ImportTarget
from services.task_recovery import ImportCheckpoint
from test_import_availability_031 import sources
from test_import_write_batching import queue_lab


def test_contended_admission_durable_before_native_worker(queue_lab, tmp_path, monkeypatch):
    from fluent_ui.views.gallery_view import ImportThread
    from services.library_switch import busy_reason
    app, st, q, wait = queue_lab
    st.desktop_imports = q
    node = st.create_node('Target')
    path = sources(tmp_path, 1)[0]
    locked, allow_release = Event(), Event()
    def writer():
        with st.index.connect(search=False) as db:
            db.execute('BEGIN IMMEDIATE')
            acquired=monotonic()
            locked.set()
            if not allow_release.wait(10):
                return  # Bound teardown even if a setup assertion fails.
            sleep(max(0,.650-(monotonic()-acquired)))
    thread = Thread(target=writer)
    stops = []
    def durable(*args, **kwargs):
        probes = ImportCheckpoint.discover(st.index)
        stops.append((allow_release.is_set(), probes))
        return constructor(*args, **kwargs)
    constructor = ImportThread.__init__
    monkeypatch.setattr(ImportThread, '__init__', durable)
    ticks = []
    heartbeat = QTimer()
    heartbeat.setInterval(10)
    heartbeat.timeout.connect(lambda: ticks.append(monotonic()))
    heartbeat.start()
    thread.start()
    try:
        assert locked.wait(2)
        started = monotonic()
        rid = q.submit([path], ImportTarget(node,0), object())
        assert monotonic() - started < .25
        assert q.busy and q.worker is None
        assert busy_reason(SimpleNamespace(storage=st))
        wait(lambda: len(ticks)>=12)
        assert thread.is_alive() and not allow_release.is_set() and not stops
        assert not ImportCheckpoint.discover(st.index)
        allow_release.set()
        wait(lambda: q.requests[rid].state=='completed' and q.worker is None)
        assert len(stops)==1 and stops[0][0]
        assert list(stops[0][1]) == [(rid, dict(sources=[str(Path(path).absolute())],
                    parent=node, before=None, position=0, delete_after=False, planned=False))]
        assert len(st.index.content(node))==1
        assert not ImportCheckpoint.discover(st.index) and not q.busy
    finally:
        allow_release.set()
        heartbeat.stop()
        thread.join(2)


@pytest.mark.parametrize('fail', [False, True])
def test_stop_while_admission_in_flight_does_not_resurrect_checkpoint(queue_lab,tmp_path,monkeypatch,fail):
    app,st,q,wait=queue_lab
    path=sources(tmp_path,1)[0]
    entered, proceed=Event(),Event()
    real=ImportCheckpoint.create
    def held(self,*args,**kwargs):
        entered.set()
        assert proceed.wait(4)
        if fail:
            raise OSError('simulated SQLite admission failure')
        return real(self,*args,**kwargs)
    monkeypatch.setattr(ImportCheckpoint,'create',held)
    rid=q.submit([path],ImportTarget(ROOT,0),object())
    try:
        wait(entered.is_set)
        q.cancel(rid)
        assert q.requests[rid].state=='stopping'
        assert q.busy and q.worker is None
    finally:
        proceed.set()
    wait(lambda:q.requests[rid].state=='cancelled' and not q.busy)
    assert not ImportCheckpoint.discover(st.index)
    assert not st.index.resources() and Path(path).is_file()


def test_failed_admission_surfaces_and_successor_runs_fifo(queue_lab,tmp_path,monkeypatch):
    _,st,q,wait=queue_lab
    paths=sources(tmp_path,2)
    real=ImportCheckpoint.create
    calls=[]
    def fail_once(self,*args,**kwargs):
        calls.append(self.id)
        if len(calls)==1:
            raise OSError('simulated SQLite admission failure')
        return real(self,*args,**kwargs)
    monkeypatch.setattr(ImportCheckpoint,'create',fail_once)
    first=q.submit(paths[:1],ImportTarget(ROOT,0),object())
    second=q.submit(paths[1:],ImportTarget(ROOT,0),object())
    wait(lambda:q.requests[second].state=='completed' and not q.busy)
    assert calls==[first,second] and q.requests[first].state=='failed'
    assert q.requests[first].errors==['simulated SQLite admission failure']
    assert len(st.index.resources())==1 and not ImportCheckpoint.discover(st.index)


def test_preflight_blocks_switch_and_revalidates_resumed_task_off_gui(queue_lab,tmp_path,monkeypatch):
    from services.library_switch import busy_reason
    from services.task_recovery import write_checkpoint
    from fluent_ui.views.gallery_view import ImportThread
    _,st,q,wait=queue_lab
    st.desktop_imports=q
    gui=get_ident()
    source=sources(tmp_path,1)[0]
    checkpoint=ImportCheckpoint(st,'resume-test')
    checkpoint.create([source],ImportTarget(ROOT,0),None,False)
    checkpoint.prepare()
    owner=QWidget()
    q.restore(owner)
    assert q.recovery_block_reason('resume-test')==''
    with st.index.connect(search=False) as db:
        write_checkpoint(db,('resume-test','0'),state='uncertain')
    entered,release=Event(),Event()
    real=ImportCheckpoint.launch
    def delay(self,*args,**kwargs):
        assert get_ident()!=gui
        entered.set()
        assert release.wait(4)
        return real(self,*args,**kwargs)
    monkeypatch.setattr(ImportCheckpoint,'launch',delay)
    q.resume('resume-test')
    try:
        wait(entered.is_set)
        assert not q.waiting and q.worker is None
        assert q.busy and busy_reason(SimpleNamespace(storage=st))
    finally:
        release.set()
    wait(lambda:q.requests['resume-test'].state=='interrupted' and not q.busy)
    assert q.recovery_block_reason('resume-test')
    assert not q.findChildren(ImportThread)
    assert [rid for rid,_ in ImportCheckpoint.discover(st.index)]==['resume-test']
    assert not st.index.resources()
    owner.deleteLater()


def test_quit_defers_for_admission_without_starting_a_cancelled_worker(queue_lab,tmp_path,monkeypatch):
    app,st,q,wait=queue_lab
    from fluent_ui.views.gallery_view import ImportThread
    path=sources(tmp_path,1)[0]
    entered,release=Event(),Event()
    real=ImportCheckpoint.create
    def pending(self,*a,**kw):
        entered.set()
        assert release.wait(4)
        return real(self,*a,**kw)
    monkeypatch.setattr(ImportCheckpoint,'create',pending)
    quitted=[]
    monkeypatch.setattr(app,'quit',lambda:quitted.append(True))
    rid=q.submit([path],ImportTarget(ROOT,0),object())
    try:
        wait(entered.is_set)
        assert q.defer_quit() and not quitted and not q.findChildren(ImportThread)
    finally:
        release.set()
    wait(lambda:quitted==[True])
    assert not q.findChildren(ImportThread)
    assert [job for job,_ in ImportCheckpoint.discover(st.index)]==[rid]
    assert not st.index.resources() and Path(path).is_file()
