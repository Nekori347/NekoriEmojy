"""Exercise the Windows thread cleanup boundary without real network or updates."""
from unittest.mock import Mock
from PySide6.QtCore import QThread, QObject, QCoreApplication, QEvent
from PySide6.QtTest import QTest
from fluent_ui.components.update_dialog import UpdateWorker
from fluent_ui.components.update_center import UpdateCenter
from test_phase1_logic import app


def test_finished_before_native_cleanup_is_not_a_result(app):
    owner = QObject()
    worker = UpdateWorker.create(lambda progress: 42, owner, kind='discover')
    worker.wait = Mock(side_effect=[False, True])
    settled = []
    worker.settled.connect(lambda: settled.append(QThread.currentThread() == app.thread()))
    worker.finished.emit()
    app.processEvents()
    assert not settled and worker.wait.call_args.args == (0,)
    for _ in range(30):
        QTest.qWait(5)
        if settled:
            break
    assert settled == [True]
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)


def test_quit_cannot_ignore_finished_worker_pending_gui_handoff(app):
    center = UpdateCenter(app)
    worker = UpdateWorker.create(lambda progress: 3, center, kind='discover')
    service = Mock()
    center.auto_worker, center.auto_service = worker, service
    assert not worker.isRunning()
    assert center.cancel_running_workers()
    service.cancel.set.assert_called_once()
    center.auto_worker = center.auto_service = None
    center.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)


def test_real_workers_join_before_reentrant_followup(app):
    owner = QObject()
    seen = []
    def start():
        worker = UpdateWorker.create(lambda progress: 42, owner, kind='discover')
        def ready():
            seen.append((worker.wait(0), worker.result, QThread.currentThread() == app.thread()))
            if len(seen) < 12:
                start()
        worker.settled.connect(ready)
        worker.start()
    start()
    for _ in range(300):
        QTest.qWait(5)
        if len(seen) == 12:
            break
    assert seen == [(True, 42, True)] * 12
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    assert not owner.findChildren(UpdateWorker)


def test_real_native_tail_keeps_gui_and_prevents_early_result(app):
    import threading
    from PySide6.QtCore import Qt, QTimer
    owner = QObject()
    entered, release = threading.Event(), threading.Event()
    worker = UpdateWorker.create(lambda progress: 42, owner, kind='discover')
    events = []
    def hold_tail():
        entered.set()
        release.wait(4)
    worker.finished.connect(hold_tail, Qt.DirectConnection)
    worker.settled.connect(lambda: events.append('settled'))
    timer = QTimer(owner)
    timer.setInterval(5)
    timer.timeout.connect(lambda: events.append('tick'))
    timer.start()
    worker.start()
    try:
        assert entered.wait(2)
        QTest.qWait(65)
        assert 'tick' in events and 'settled' not in events
    finally:
        release.set()
        timer.stop()
    for _ in range(100):
        QTest.qWait(5)
        if 'settled' in events:
            break
    assert events.count('settled') == 1
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    assert not owner.findChildren(UpdateWorker)
