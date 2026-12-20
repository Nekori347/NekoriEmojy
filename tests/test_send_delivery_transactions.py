"""Send transactions through the actual clipboard service, with no desktop effects."""

import os
import time
from pathlib import Path
from types import SimpleNamespace
from threading import Event

from PySide6.QtCore import QObject, QMimeData, Signal, QTimer, QEventLoop
from PySide6.QtGui import QColor, QImage, QGuiApplication
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication
import pytest

from services.clipboard import ClipboardHandoffPolicy, ClipboardService
from services.library_index import LibraryIndex
from services.resource_availability import ResourceAvailability
from services.send_target import SendResult, SendTargetService


class _ClipboardPort(QObject):
    """Like QClipboard.setMimeData: refusal returns void and retains old data."""
    dataChanged = Signal()

    def __init__(self):
        super().__init__()
        self.data = QMimeData()
        self.owner = False
        self.reject_next = False

    def setMimeData(self, mime):
        if self.reject_next:
            self.reject_next = False
            return
        self.data, self.owner = mime, True
        self.dataChanged.emit()

    def mimeData(self):
        return self.data

    def ownsClipboard(self):
        return self.owner


class _TargetPort:
    def foreground(self):
        return 101

    def is_window(self, hwnd):
        return hwnd == 101

    def process_id(self, hwnd):
        return os.getpid() + 1

    def class_name(self, hwnd):
        return 'IsolatedReceiver'

    def input_focus(self, hwnd):
        return (17, self.process_id(hwnd))

    def modifiers_pressed(self):
        return False


class _Availability:
    def exists(self, path, *, revalidate):
        return revalidate


@pytest.fixture
def transaction(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    assert QGuiApplication.platformName() == 'offscreen'
    monkeypatch.setenv('NEKORI_APP_DATA', str(tmp_path / 'app'))
    monkeypatch.setattr('services.crash_evidence.record_operation', lambda *args, **kwargs: None)
    cfg = SimpleNamespace(get=lambda key, default=None: False if key == 'convert_static_to_gif' else default)
    clipboard = ClipboardService(cfg)
    port = _ClipboardPort()
    port.dataChanged.connect(clipboard._clipboard_changed)
    clipboard.clipboard = port
    seen, kept, outcomes = [], [], []
    storage = SimpleNamespace(config=None, availability=_Availability(),
                              add_recent_image=lambda path, limit, **kwargs: kept.append(path))

    def paste():
        urls = port.mimeData().urls()
        seen.append(urls[0].toLocalFile() if urls else port.mimeData().text())
        return True

    service = SendTargetService(api=_TargetPort(), injector=SimpleNamespace(paste=paste))

    def path(name):
        p = tmp_path / (name + '.png')
        q = QImage(16, 16, QImage.Format.Format_RGBA8888)
        q.fill(QColor('#21a6b8' if name == 'a' else '#e133df'))
        assert q.save(str(p), 'PNG')
        return str(p)

    def send(p):
        service.send(p, clipboard, storage,
                     lambda result: outcomes.append((result, service.last_outcome.reason)))

    def until(expectation):
        end = time.monotonic() + 5
        if expectation():
            return
        # Let Qt own an actual event loop, as in the application. Repeated
        # short qWait calls can starve Python QRunnables on Windows and turn
        # a nominal 100ms click into a post-window action.
        loop = QEventLoop()
        poll = QTimer()
        poll.setInterval(2)
        poll.timeout.connect(lambda: loop.quit() if expectation() or time.monotonic() >= end else None)
        poll.start()
        loop.exec()
        poll.stop()
        assert expectation()

    yield SimpleNamespace(app=app, clipboard=clipboard, port=port, service=service,
                          path=path, send=send, until=until, seen=seen, kept=kept,
                          outcomes=outcomes, storage=storage)
    service.cancel_requests()
    clipboard._prepare_pool.waitForDone()


def assert_payloads(paths, sources):
    assert len(paths) == len(sources)
    for path, source in zip(map(Path, paths), map(Path, sources)):
        assert path != source and path.name == source.name
        assert path.read_bytes() == source.read_bytes()


def test_void_publication_refusal_cannot_inject_stale_payload_or_record_recent(transaction):
    t = transaction
    a, b = t.path('a'), t.path('b')
    assert t.clipboard.publish_prepared(t.clipboard.prepare_image(a, False))
    t.port.reject_next = True
    t.send(b)
    t.until(lambda: len(t.outcomes) == 1 and not t.service.busy)

    assert t.outcomes == [(SendResult.COPY_FAILED, 'clipboard_failed')]
    assert_payloads([t.port.mimeData().urls()[0].toLocalFile()], [a])
    assert t.seen == []
    assert t.kept == []



def test_owned_delayed_render_does_not_cancel_third_same_image(transaction):
    t = transaction
    a = t.path('a')
    original = t.service.injector.paste

    def paste():
        result = original()
        if len(t.seen) == 1:
            # Windows renders a format: same owned MIME, different sequence.
            t.port.dataChanged.emit()
            t.send(a)
        return result

    t.service.injector.paste = paste
    t.send(a)
    t.send(a)
    t.until(lambda: len(t.outcomes) == 3 and not t.service.busy)

    assert t.outcomes == [(SendResult.SENT, 'input_submitted')] * 3
    assert_payloads(t.seen, [a] * 3)
    assert t.kept == [a] * 3


def test_slow_receiving_client_reads_its_image_before_successor_replaces_it(transaction):
    t = transaction
    t.clipboard.handoff_policy = ClipboardHandoffPolicy()
    a, b = (t.path(name) for name in ('a', 'b'))
    received = []

    def read():
        mime = t.port.mimeData()
        file = Path(mime.urls()[0].toLocalFile())
        bitmap = mime.imageData()
        decoded_file = QImage(str(file))
        received.append((file, bitmap.pixelColor(0, 0).name(),
                         decoded_file.pixelColor(0, 0).name()))

    def delayed_input():
        QTimer.singleShot(120, read)
        return True

    t.service.injector.paste = delayed_input
    t.send(a)
    t.send(b)
    t.until(lambda: len(t.outcomes) == 2 and len(received) == 2 and not t.service.busy)

    assert_payloads([path for path, *_ in received], [a, b])
    assert [colors for _, *colors in received] == [
        ['#21a6b8', '#21a6b8'], ['#e133df', '#e133df'],
    ]
    assert t.outcomes == [(SendResult.SENT, 'input_submitted')] * 2


def test_early_other_reader_is_not_ack_and_late_recipient_keeps_first_image(transaction):
    t = transaction
    t.clipboard.handoff_policy = ClipboardHandoffPolicy()
    a, b = (t.path(name) for name in ('a', 'b'))
    received, hints = [], []

    def actual_read():
        received.append(Path(t.port.mimeData().urls()[0].toLocalFile()))

    def delayed_input():
        # Incidental request e.g. a clipboard history monitor. There is no
        # evidence the intended receiver requested anything before timeout.
        hints.append(Path(t.port.mimeData().urls()[0].toLocalFile()))
        # We also inspect our own import input late; that must not count as
        # a receive-side observation despite being past the noise window.
        QTimer.singleShot(100, t.clipboard.get_data_from_clipboard)
        QTimer.singleShot(320, actual_read)
        return True

    t.service.injector.paste = delayed_input
    t.send(a)
    t.send(b)
    t.until(lambda: len(t.outcomes) == 2 and received and not t.service.busy)

    assert hints == received
    assert_payloads(received, [a])
    assert t.outcomes == [(SendResult.SENT, 'input_submitted'),
                          (SendResult.CANCELLED, 'previous_paste_unconfirmed')]
    assert t.kept == [a]
    # A deliberate new action after the overlap interval is not lost.
    t.send(b)
    t.until(lambda: len(t.outcomes) == 3 and not t.service.busy)
    assert t.outcomes[-1] == (SendResult.SENT, 'input_submitted')


def test_external_copy_is_never_replaced_by_an_already_queued_send(transaction):
    t = transaction
    a, b = (t.path(name) for name in ('a', 'b'))
    original = t.service.injector.paste

    def paste():
        result = original()
        if len(t.seen) == 1:
            foreign = QMimeData()
            foreign.setText('independent-copy')
            t.port.data, t.port.owner = foreign, False
            t.port.dataChanged.emit()
        return result

    t.service.injector.paste = paste
    t.send(a)
    t.send(b)
    t.until(lambda: len(t.outcomes) == 2 and not t.service.busy)

    assert t.port.mimeData().text() == 'independent-copy'
    assert_payloads(t.seen, [a])
    assert t.outcomes[-1] == (SendResult.CANCELLED, 'clipboard_changed')
    assert t.kept == [a]


def test_ordinary_paced_different_images_do_not_require_an_ack(transaction):
    t = transaction
    a, b = (t.path(name) for name in ('a', 'b'))
    t.send(a)
    t.until(lambda: len(t.outcomes) == 1 and not t.service.busy)
    QTest.qWait(310)
    t.send(b)
    t.until(lambda: len(t.outcomes) == 2 and not t.service.busy)

    assert_payloads(t.seen, [a, b])
    assert t.outcomes == [(SendResult.SENT, 'input_submitted')] * 2


def test_completion_callback_does_not_hold_the_active_queue_slot(transaction):
    t = transaction
    a = t.path('a')
    nested = QEventLoop()
    inside = []

    def got_first(result):
        assert result == SendResult.SENT

        def got_second(result):
            inside.append(result)
            nested.quit()

        t.service.send(a, t.clipboard, t.storage, got_second)
        QTimer.singleShot(500, nested, nested.quit)
        nested.exec()
        t.outcomes.append(tuple(inside))

    t.service.send(a, t.clipboard, t.storage, got_first)
    t.until(lambda: bool(t.outcomes) and not t.service.busy)

    assert t.outcomes == [(SendResult.SENT,)]
    assert_payloads(t.seen, [a, a])


def test_captured_resource_id_does_not_accept_its_replacement(transaction):
    t = transaction
    a = t.path('a')

    class Availability:
        def available_resource_id(self, path, *, revalidate):
            assert revalidate
            return 'replacement'

    t.storage.availability = Availability()
    t.storage.index = object()
    t.service.send(a, t.clipboard, t.storage,
                   lambda result: t.outcomes.append((result, t.service.last_outcome.reason)),
                   expected_resource_id='original', expected_library=t.storage.index)
    t.until(lambda: bool(t.outcomes) and not t.service.busy)
    assert t.outcomes == [(SendResult.CANCELLED, 'resource_changed')]
    assert not t.seen and not t.kept


def test_library_switch_while_worker_prepares_never_publishes(transaction, monkeypatch):
    t = transaction
    a = t.path('a')
    entered, release = Event(), Event()
    original = t.clipboard.prepare_image

    def prepare(path, convert):
        entered.set()
        assert release.wait(4)
        return original(path, convert)

    monkeypatch.setattr(t.clipboard, 'prepare_image', prepare)
    t.storage.index = object()
    t.service.send(a, t.clipboard, t.storage,
                   lambda result: t.outcomes.append((result, t.service.last_outcome.reason)),
                   expected_library=t.storage.index)
    try:
        t.until(entered.is_set)
        t.storage.index = object()
    finally:
        release.set()
    t.until(lambda: bool(t.outcomes) and not t.service.busy)
    assert t.outcomes == [(SendResult.CANCELLED, 'library_changed')]
    assert not t.seen and not t.kept



def test_windows_shape_no_owner_refuses_even_when_local_data_object_is_present(transaction, monkeypatch):
    t = transaction
    a = t.path('a')
    # Keep the real Windows system clipboard out of this ownership check.
    monkeypatch.setattr(QGuiApplication, 'platformName', lambda: 'windows')
    monkeypatch.setattr(t.clipboard, '_sequence', lambda: 42)
    real = t.port.setMimeData

    def displaced(mime):
        real(mime)
        t.port.owner = False

    monkeypatch.setattr(t.port, 'setMimeData', displaced)
    t.send(a)
    t.until(lambda: bool(t.outcomes) and not t.service.busy)

    assert t.outcomes == [(SendResult.COPY_FAILED, 'clipboard_failed')]
    assert not t.kept and not t.seen


def install_real_catalog(t, path):
    index = LibraryIndex(Path(path).parent)
    index.register(path)
    resource = index.resource(path)
    assert resource
    t.storage.index = index
    t.storage.availability = ResourceAvailability(index)
    return index, resource['id']


def test_same_catalog_id_missing_file_keeps_rebind_reason(transaction):
    t = transaction
    path = t.path('a')
    index, identity = install_real_catalog(t, path)
    Path(path).unlink()
    t.service.send(path, t.clipboard, t.storage,
                   lambda result: t.outcomes.append((result, t.service.last_outcome.reason)),
                   expected_resource_id=identity, expected_library=index)
    t.until(lambda: bool(t.outcomes) and not t.service.busy)

    assert t.outcomes == [(SendResult.COPY_FAILED, 'resource_missing')]
    assert index.resource_by_id(identity)['status'] == 'missing'
    assert not t.seen and not t.kept


def test_path_rebound_to_new_id_during_image_preparation_is_never_published(transaction, monkeypatch):
    t = transaction
    path = t.path('a')
    index, identity = install_real_catalog(t, path)
    encoded, resume = Event(), Event()
    original = t.clipboard.prepare_image

    def prepare(path, convert):
        data = original(path, convert)
        encoded.set()
        assert resume.wait(4)
        return data

    monkeypatch.setattr(t.clipboard, 'prepare_image', prepare)
    t.service.send(path, t.clipboard, t.storage,
                   lambda result: t.outcomes.append((result, t.service.last_outcome.reason)),
                   expected_resource_id=identity, expected_library=index)
    try:
        t.until(encoded.is_set)
        assert index.forget_resource(identity)
        replacement = QImage(16, 16, QImage.Format.Format_RGBA8888)
        replacement.fill(QColor('#350431'))
        assert replacement.save(path, 'PNG')
        index.register(path)
        assert index.resource(path)['id'] != identity
    finally:
        resume.set()
    t.until(lambda: bool(t.outcomes) and not t.service.busy)

    assert t.outcomes == [(SendResult.CANCELLED, 'resource_changed')]
    assert not t.seen and not t.kept


def test_path_rebound_during_handoff_is_rechecked_before_the_next_publish(transaction):
    t = transaction
    t.clipboard.handoff_policy = ClipboardHandoffPolicy()
    a, b = (t.path(name) for name in ('a', 'b'))
    index, first = install_real_catalog(t, a)
    index.register(b)
    second = index.resource(b)['id']
    payloads, mutated = [], []
    def late_read():
        mime = t.port.mimeData()
        payloads.append(Path(mime.urls()[0].toLocalFile()))
    def replace_resource():
        assert index.forget_resource(second)
        index.register(b)
        mutated.append(index.resource(b)['id'])
    def paste():
        QTimer.singleShot(120, late_read)
        QTimer.singleShot(90, replace_resource)
        return True
    t.service.injector.paste = paste
    for path, rid in ((a, first), (b, second)):
        t.service.send(path, t.clipboard, t.storage,
                       lambda result: t.outcomes.append((result, t.service.last_outcome.reason)),
                       expected_resource_id=rid, expected_library=index)
    t.until(lambda: len(t.outcomes) == 2 and mutated and payloads and not t.service.busy)

    assert mutated != [second]
    assert_payloads(payloads, [a])
    assert t.outcomes == [(SendResult.SENT, 'input_submitted'),
                          (SendResult.CANCELLED, 'resource_changed')]
    assert t.kept == [a]


def test_default_known_safety_keeps_normal_early_mixed_receiving(transaction):
    t = transaction
    assert t.clipboard.handoff_policy is None
    a, b = (t.path(name) for name in ('a', 'b'))
    received, hits = [], []

    def read():
        mime = t.port.mimeData()
        path = Path(mime.urls()[0].toLocalFile())
        received.append((path, mime.imageData().pixelColor(0, 0).name(),
                         QImage(str(path)).pixelColor(0, 0).name()))

    def paste():
        hits.append(True)
        QTimer.singleShot(10, read)
        if len(hits) == 1:
            QTimer.singleShot(50, lambda: t.send(b))
        return True

    t.service.injector.paste = paste
    t.send(a)
    t.until(lambda: len(received) == len(t.outcomes) == 2 and not t.service.busy)

    assert_payloads([path for path, *_ in received], [a, b])
    assert [colors for _, *colors in received] == [
        ['#21a6b8', '#21a6b8'], ['#e133df', '#e133df'],
    ]
    assert t.outcomes == [(SendResult.SENT, 'input_submitted')] * 2


def test_external_replacement_after_verified_publication_never_relabels_foreign_data(transaction, monkeypatch):
    t = transaction
    a = t.path('a')
    real = t.clipboard.publish_prepared

    def publish_then_displace(data):
        accepted = real(data)
        assert accepted
        foreign = QMimeData()
        foreign.setText('external-after-publish')
        t.port.data, t.port.owner = foreign, False
        t.port.dataChanged.emit()
        return accepted

    monkeypatch.setattr(t.clipboard, 'publish_prepared', publish_then_displace)
    t.send(a)
    t.until(lambda: bool(t.outcomes) and not t.service.busy)

    assert t.outcomes == [(SendResult.COPIED_ONLY, 'clipboard_changed')]
    assert not t.seen
    assert t.kept == [a]
    assert t.port.mimeData().text() == 'external-after-publish'


@pytest.mark.parametrize('ending', ['sent', 'copy_refused', 'close'])
def test_send_binding_watcher_leaves_no_catalog_state_after_request(transaction, monkeypatch, ending):
    t = transaction
    path = t.path('a')
    index, rid = install_real_catalog(t, path)
    pending = []
    # Keep the request's callback alive after completion to model a retained Qt callback.
    original = t.clipboard._queue_preparation

    def capture(prepare, complete):
        pending.append(complete)
        if ending != 'close':
            original(prepare, complete)

    monkeypatch.setattr(t.clipboard, '_queue_preparation', capture)
    t.port.reject_next = ending == 'copy_refused'
    t.service.send(path, t.clipboard, t.storage,
                   lambda result: t.outcomes.append((result, t.service.last_outcome.reason)),
                   expected_resource_id=rid, expected_library=index)
    assert list(index._bindings) == [rid]
    if ending == 'close':
        t.service.cancel_requests()
        pending[0](None, '')  # late callback cannot revive a closed request
        assert not t.outcomes and not t.seen
    else:
        t.until(lambda: bool(t.outcomes) and not t.service.busy)
        assert t.outcomes[0][0] == (SendResult.SENT if ending == 'sent' else SendResult.COPY_FAILED)
    assert pending and not index._bindings
