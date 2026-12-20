"""Actual delivery service + synthetic Win32 port; never desktop input or clipboard."""
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QMimeData, QTimer

from services.clipboard import _DeliveryMimeData
from services.send_target import PasteInjector, SendResult
from test_send_delivery_transactions import transaction
from test_publish_hold_400 import make_lab


def write_foreign(t):
    foreign = QMimeData()
    foreign.setText('copy belonging to the user')
    t.port.data, t.port.owner = foreign, False
    t.port.dataChanged.emit()
    return foreign


def test_foreign_copy_during_mime_construction_is_preserved(transaction, monkeypatch):
    t = transaction
    _, send, injector, published, inputs, _, _ = make_lab(t, monkeypatch)
    injector(0)
    real = _DeliveryMimeData.setImageData
    external = []

    def interpose(mime, bitmap):
        real(mime, bitmap)
        external.append(write_foreign(t))

    monkeypatch.setattr(_DeliveryMimeData, 'setImageData', interpose)
    send('a')
    t.until(lambda: len(t.outcomes) == 1 and not t.service.busy)
    assert external and t.port.mimeData() is external[0]
    assert t.outcomes == [(SendResult.CANCELLED, 'clipboard_changed')]
    assert not published and not inputs and not t.kept


@pytest.mark.parametrize('native_count', [0, 1, 2, 3, 4])
def test_only_actual_or_possible_v_down_reserves_the_generation(transaction, monkeypatch, native_count):
    t = transaction
    _, send, _, published, _, _, _ = make_lab(t, monkeypatch)
    reads, inputs, cleanups = [], [], []
    early_b = []

    def observe(intent):
        reads.append((intent, Path(t.port.mimeData().urls()[0].toLocalFile()).stem))

    class Native:
        def SendInput(self, count, batch, size):
            if count != 4:
                cleanups.append(tuple(batch[i].data.ki.wVk for i in range(count)))
                return count
            label = Path(t.port.mimeData().urls()[0].toLocalFile()).stem
            inputs.append((label, time.monotonic()))
            accepted = native_count if label == 'a' else 4
            if accepted >= 2:
                QTimer.singleShot(300, t.service, lambda: observe(label))
            return accepted

    native = PasteInjector(SimpleNamespace(native=Native()))
    t.service.injector = native
    hold = t.service._respect_publish_hold
    def aligned(req, data):
        # Place B at 40 ms of A's real configured window without relying on
        # host thread latency to schedule worker completion. Qt still runs
        # the real wait and payload revalidation once the timer wakes.
        if Path(data[0]).stem == 'b' and not early_b:
            early_b.append(True)
            previous = t.service._held_publication
            if previous is not None:
                t.service._held_publication = replace(previous, until=time.monotonic() + .36)
        return hold(req, data)
    monkeypatch.setattr(t.service, '_respect_publish_hold', aligned)
    send('a')
    send('b')
    expected_reads = [('a', 'a'), ('b', 'b')] if native_count >= 2 else [('b', 'b')]
    t.until(lambda: len(t.outcomes) == len(inputs) == 2 and len(reads) == len(expected_reads) and not t.service.busy)
    assert [entry[0] for entry in published] == ['a', 'b']
    assert reads == expected_reads
    assert t.outcomes[1] == (SendResult.SENT, 'input_submitted')
    if native_count == 4:
        assert t.outcomes[0] == (SendResult.SENT, 'input_submitted')
    elif native_count >= 2:
        assert t.outcomes[0] == (SendResult.COPIED_ONLY, 'input_maybe_submitted')
    else:
        assert t.outcomes[0] == (SendResult.COPIED_ONLY, 'input_failed')
    expected_cleanup = {1: [(0x11,)], 2: [(0x56, 0x11)], 3: [(0x11,)]}
    assert cleanups == expected_cleanup.get(native_count, [])


@pytest.mark.parametrize('previous_offer', [False, True])
def test_focus_change_before_commit_does_not_publish_even_without_hold(transaction, monkeypatch, previous_offer):
    t = transaction
    _, send, injector, published, inputs, _, _ = make_lab(t, monkeypatch)
    injector(0)
    if previous_offer:
        send('a')
        t.until(lambda: len(t.outcomes) == 1 and not t.service.busy)
    old = t.port.mimeData()
    queue = t.clipboard._queue_preparation

    def prepare(prepare_data, complete):
        def done(data, error):
            monkeypatch.setattr(type(t.service.api), 'input_focus', lambda api, wnd: (33, api.process_id(wnd)))
            complete(data, error)
        queue(prepare_data, done)

    monkeypatch.setattr(t.clipboard, '_queue_preparation', prepare)
    send('b')
    t.until(lambda: len(t.outcomes) == (2 if previous_offer else 1) and not t.service.busy)
    assert t.outcomes[-1] == (SendResult.CANCELLED, 'focus_changed')
    assert t.port.mimeData() is old
    assert [entry[0] for entry in published] == (['a'] if previous_offer else [])
    assert len(inputs) == int(previous_offer)


def prepare_real_usage_case(t, tmp_path):
    from services.config import ConfigService
    from services.storage import StorageService
    storage = StorageService(tmp_path / 'usage-gallery', config=ConfigService(tmp_path / 'usage-conf'))
    path = storage.save_file(t.path('a'), strict=True)[0]
    rid = storage.index.resource(path)['id']
    def send():
        t.service.send(path, t.clipboard, storage,
                       lambda r: t.outcomes.append((r, t.service.last_outcome.reason)),
                       expected_resource_id=rid, expected_library=storage.index)
    return storage, path, send


@pytest.mark.parametrize('case', ['native_refusal', 'changed_focus_during_mime'])
def test_usage_is_intent_not_native_success_and_cancels_stale_target(transaction, tmp_path, monkeypatch, case):
    t = transaction
    storage, path, send = prepare_real_usage_case(t, tmp_path)
    if case == 'native_refusal':
        t.port.reject_next = True
    else:
        setter = _DeliveryMimeData.setImageData
        def change_focus(mime, image):
            setter(mime, image)
            monkeypatch.setattr(type(t.service.api), 'input_focus', lambda api, hwnd: (42, api.process_id(hwnd)))
        monkeypatch.setattr(_DeliveryMimeData, 'setImageData', change_focus)
    send()
    t.until(lambda: t.outcomes and not t.service.busy)
    assert not t.seen
    if case == 'native_refusal':
        assert t.outcomes == [(SendResult.COPY_FAILED, 'clipboard_failed')]
        assert storage.get_recent_images() == [path]
    else:
        assert t.outcomes == [(SendResult.CANCELLED, 'focus_changed')]
        assert not storage.get_recent_images()
    storage.availability.stop()


# Existing upstream Qt fixture creates real widgets, not OS input.
from test_send_ingress_gestures import make_gallery, qt_click, session, viewport_card, wait
from test_send_focus_boundary import Inputs
from fluent_ui.components.quick_panel import QuickPanel
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest


@pytest.mark.parametrize('surface', ['gallery', 'quick'])
@pytest.mark.parametrize('nonactivating', [False, True])
def test_pointer_keeps_press_target_for_both_nonactivating_surfaces(
        session, transaction, surface, nonactivating):
    s, t = session, transaction
    s.sender = t.service
    api = t.service.api = Inputs()
    api.current = 101
    if surface == 'gallery':
        window = make_gallery(s)
        window.clipboard = t.clipboard
    else:
        for path in s.paths:
            s.storage.add_recent_image(path, 60)
        window = QuickPanel(s.storage, t.clipboard, s.config, send_target_service=t.service)
        s.windows.append(window)
        window.show()
        window._perform_search()
        wait(lambda: bool(window._all_card_widgets) and window._search_future is None)
    window._mouse_browsing = nonactivating
    card = viewport_card(window, window.scroll_area, window._all_card_widgets)
    point = window.mapFromGlobal(card.mapToGlobal(card.rect().center()))
    outcomes = []
    window.send_finished.connect(outcomes.append)
    previous = t.port.mimeData()
    QTest.mousePress(window.windowHandle(), Qt.LeftButton, pos=point)
    api.current = 102
    QTest.mouseRelease(window.windowHandle(), Qt.LeftButton, pos=point)
    t.until(lambda: outcomes and not t.service.busy)
    outcome = t.service.last_outcome
    if nonactivating:
        assert outcomes == [SendResult.CANCELLED]
        assert (outcome.reason, outcome.hwnd) == ('foreground_changed', 101)
        assert t.port.mimeData() is previous and not t.seen
    else:
        assert outcomes == [SendResult.SENT]
        assert outcome.hwnd == 102 and len(t.seen) == 1
    assert not api.restored


@pytest.mark.parametrize('surface', ['gallery', 'quick'])
def test_click_records_one_local_use_when_receiver_vanishes_after_publication(
        session, transaction, surface, monkeypatch):
    s, t = session, transaction
    s.sender = t.service
    if surface == 'gallery':
        window = make_gallery(s)
        window.clipboard = t.clipboard
    else:
        for path in s.paths:
            s.storage.add_recent_image(path, 60)
        window = QuickPanel(s.storage, t.clipboard, s.config, send_target_service=t.service)
        s.windows.append(window)
        window.show()
        window._perform_search()
        wait(lambda: bool(window._all_card_widgets) and window._search_future is None)
    window._mouse_browsing = True
    card = viewport_card(window, window.scroll_area, window._all_card_widgets)
    path = str(card.image_path)
    rid = s.storage.index.resource(path)['id']
    def use_count():
        with s.storage.index.connect() as db:
            row = db.execute('SELECT use_count FROM resource_usage WHERE resource_id=?', (rid,)).fetchone()
            return row[0] if row else 0
    before = use_count()
    publish = t.port.setMimeData
    def publish_then_lose_window(mime):
        publish(mime)
        monkeypatch.setattr(t.service.api, 'is_window', lambda _wnd: False)
    monkeypatch.setattr(t.port, 'setMimeData', publish_then_lose_window)
    outcomes = []
    window.send_finished.connect(outcomes.append)
    qt_click(window, card)
    t.until(lambda: outcomes and not t.service.busy)
    assert outcomes == [SendResult.COPIED_ONLY]
    assert t.service.last_outcome.reason == 'target_changed'
    assert t.port.mimeData().hasImage() and not t.seen
    assert use_count() == before + 1
    assert s.storage.get_recent_images()[0] == path
