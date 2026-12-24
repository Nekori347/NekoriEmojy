"""Actual send ingress + worker timing with isolated resources and mock OS ports."""
import json
import time
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QMimeData, Qt
from PySide6.QtTest import QTest
from services import crash_evidence
from services.clipboard import ClipboardService
from services.drag_activity import drag_activity
from services.send_intent import SendIntent
from services.send_target import SendResult, SendTargetService
from services.send_trace import SendTrace, claim, handoff
from fluent_ui.views.gallery_view import GalleryInterface
from fluent_ui.components.quick_panel import QuickPanel

from test_send_delivery_transactions import transaction, _ClipboardPort, _TargetPort
from test_publish_hold_400 import make_lab
from test_send_ingress_gestures import session, wait, viewport_card, qt_click
from test_send_intent import context, app


@pytest.fixture
def timeline(monkeypatch):
    records = []
    monkeypatch.setattr(crash_evidence, '_record_send_timeline', records.append)
    return records


def stages(record):
    return [mark[0] for mark in record['marks']]


def test_handoff_is_single_use_across_synchronous_nested_calls(timeline):
    trace = SendTrace('gallery')
    with handoff(trace):
        assert claim() is trace
        assert claim() is None
        nested = SendTrace('quick_panel')
        with handoff(nested):
            assert claim() is nested
        assert claim() is None
    assert timeline == []
    with handoff(trace):
        pass
    assert timeline[0]['reason'] == 'not_admitted'


def test_gallery_real_click_and_cancel_have_one_continuous_trace(session, timeline):
    s = session
    port = _ClipboardPort()
    clip = ClipboardService(s.config, clipboard_port=port)
    sender = SendTargetService(api=_TargetPort(), injector=SimpleNamespace(paste=lambda: True))
    g = GalleryInterface(s.storage, clip, s.config, send_target_service=sender)
    s.windows.append(g)
    g.resize(610, 430)
    g.show()
    g.set_node(s.node)
    wait(lambda: g._location_future is None and len(g._entries) == len(s.paths))
    try:
        card = viewport_card(g, g.scroll_area, g._all_card_widgets)
        point = g.mapFromGlobal(card.mapToGlobal(card.rect().center()))
        QTest.mousePress(g.windowHandle(), Qt.LeftButton, pos=point)
        # The same gate used by navigation retires the hold before release.
        g._pointer_projection.cancel()
        QTest.mouseRelease(g.windowHandle(), Qt.LeftButton, pos=point)
        assert len(timeline) == 1
        cancelled = timeline[0]
        assert cancelled['source'] == 'gallery' and cancelled['result'] == 'cancelled'
        assert stages(cancelled) == ['press']
        assert cancelled['reason'] == 'gesture_cancelled'
        assert sender.last_outcome is None

        card = viewport_card(g, g.scroll_area, g._all_card_widgets)
        qt_click(g, card)
        wait(lambda: len(timeline) == 2 and not sender.busy)
        complete = timeline[1]
        assert complete['source'] == 'gallery' and complete['result'] == 'sent'
        names = stages(complete)
        assert names[:3] == ['press', 'release', 'admitted']
        for name in ('queued','dequeued','prepare_submit','prepare_start','prepare_done','callback',
                     'publish','publication_ticket','focus_check','paste_submit','paste_done'):
            assert name in names
        assert complete['reason'] == 'input_submitted'
        assert complete['operation'] != cancelled['operation']
        assert card.image_path not in json.dumps(complete)
    finally:
        sender.cancel_requests()
        clip._prepare_pool.waitForDone()
        clip._payload_maintenance.stop()


def test_quick_real_click_source_and_copy_only_avoid_target(session, timeline):
    s = session
    s.config.config['delivery_mode'] = 'copy_only'
    s.storage.add_recent_image(s.paths[0], 30)
    port = _ClipboardPort()
    clip = ClipboardService(s.config, clipboard_port=port)
    # A copy-only action must not touch the target or injector.
    from unittest.mock import Mock
    sender = SendTargetService(api=Mock(spec_set=[]), injector=Mock(spec_set=[]))
    panel = QuickPanel(s.storage, clip, s.config, send_target_service=sender)
    s.windows.append(panel)
    panel.show()
    panel._perform_search()
    wait(lambda: bool(panel._all_card_widgets))
    try:
        card = viewport_card(panel, panel.scroll_area, panel._all_card_widgets)
        qt_click(panel, card)
        wait(lambda: len(timeline) == 1 and not sender.busy)
        record = timeline[0]
        assert record['source'] == 'quick_panel'
        assert stages(record)[:3] == ['press', 'release', 'admitted']
        assert record['result'] == 'copied_only' and record['reason'] == 'copy_only'
        assert 'focus_check' not in stages(record) and 'paste_submit' not in stages(record)
        assert sender.api.mock_calls == [] and sender.injector.mock_calls == []
    finally:
        sender.cancel_requests()
        clip._prepare_pool.waitForDone()
        clip._payload_maintenance.stop()


def test_same_payload_reuse_and_native_ticket_are_distinguished(transaction, timeline, monkeypatch):
    t = transaction
    paths, send, injector, published, inputs, _, _ = make_lab(t, monkeypatch)
    fake = [100.0]
    monkeypatch.setattr('services.send_target.time', SimpleNamespace(
        monotonic=lambda: fake[0], time_ns=time.time_ns, perf_counter=time.perf_counter))
    injector(0)
    send('a')
    t.until(lambda: len(timeline) == 1 and not t.service.busy)
    fake[0] += .15
    send('a')
    t.until(lambda: len(timeline) == 2 and not t.service.busy)
    assert len(published) == 1 and len(inputs) == 2
    one, two = timeline
    assert 'publish' in stages(one) and 'reuse' not in stages(one)
    assert 'reuse' in stages(two) and 'publish' not in stages(two)
    assert all(mark[2] == 'ticket_verified' for row in timeline for mark in row['marks']
               if mark[0] == 'publication_ticket')
    assert one['operation'] != two['operation']
    assert all(row['result'] == 'sent' for row in timeline)
    assert paths['a'] not in json.dumps(timeline)


def test_external_copy_invalidates_request_without_a_publish_marker(transaction, timeline):
    t = transaction
    t.send(t.path('a'))
    foreign = QMimeData()
    foreign.setText('PRIVATE_CLIPBOARD_TEXT')
    t.port.setMimeData(foreign)
    t.until(lambda: len(timeline) == 1 and not t.service.busy)
    record = timeline[0]
    assert record['result'] == 'cancelled' and record['reason'] == 'clipboard_changed'
    assert 'publish' not in stages(record) and 'paste_submit' not in stages(record)
    assert not t.seen and 'PRIVATE_CLIPBOARD_TEXT' not in json.dumps(record)


def test_queued_drag_wait_and_focus_wait_stages_use_only_safe_codes(transaction, timeline):
    t = transaction
    drag = drag_activity()
    token = object()
    assert drag.begin(token)
    try:
        t.send(t.path('a'))
        assert timeline == []
        assert t.service._active is None
    finally:
        drag.end(token)
    t.until(lambda: len(timeline) == 1 and not t.service.busy)
    record = timeline[0]
    assert stages(record).index('drag_wait') < stages(record).index('dequeued')
    assert record['result'] == 'sent'


def test_edit_focus_wait_records_real_deferral_not_each_poll(context, timeline):
    sender, api, clip, injector, _, pending, results, send = context
    assert sender.begin_edit(201)
    api.current = 201
    api.held = True
    send(SendIntent.QUICK_SEND, source_hwnd=201)
    assert pending and not timeline
    for _ in range(4):
        pending.pop(0)()
    api.held = False
    pending.pop(0)()
    assert results == [SendResult.SENT] and len(timeline) == 1
    record = timeline[0]
    assert stages(record).count('focus_wait') == 1
    assert stages(record).index('focus_wait') < stages(record).index('focus_ready')
    assert 'paste_done' in stages(record)