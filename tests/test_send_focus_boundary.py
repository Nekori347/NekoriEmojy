"""No desktop clipboard or real app input. Simulate the native identity boundary."""
from unittest.mock import Mock

import pytest
from PySide6.QtTest import QTest

from services.send_target import SendResult, SendTargetService
from services import crash_evidence
from test_phase1_logic import TargetAPI, app


class Inputs(TargetAPI):
    focus = 17
    held = False

    def __init__(self):
        super().__init__()
        self.restored = []

    def input_focus(self, hwnd):
        if self.focus and self.current == hwnd:
            return self.focus, self.process_id(hwnd)

    def modifiers_pressed(self):
        return self.held

    def acquire_foreground(self, hwnd):
        self.restored.append(hwnd)
        super().acquire_foreground(hwnd)


class Clipboard:
    revision = 0

    def __init__(self):
        self.payloads = []

    def delivery_revision(self):
        return self.revision

    def prepare_image_async(self, path, callback, *, availability):
        self.callback = callback

    def publish_prepared(self, data):
        self.payloads.append(data)
        self.revision += 1
        return True


@pytest.fixture
def boundary(app):
    api, clip, storage, injector = Inputs(), Clipboard(), Mock(), Mock()
    pending, results = [], []
    storage.config = None
    service = SendTargetService(api=api, injector=injector, schedule=pending.append)
    api.current = 101
    assert service.capture_foreground()

    def send():
        service.send('synthetic.gif', clip, storage, results.append)

    yield service, api, clip, storage, injector, pending, results, send
    service.cancel_requests()


@pytest.mark.parametrize('current', [0, 301, 999])
def test_unknown_or_shell_never_uses_previous_chat(boundary, current):
    service, api, clip, _, inject, _, results, send = boundary
    api.current = current
    send()
    clip.callback('image', '')
    assert results == [SendResult.COPIED_ONLY] and clip.payloads == ['image']
    assert not api.restored and service.last_external_hwnd is None
    inject.paste.assert_not_called()


@pytest.mark.parametrize('action,expected', [
    ('already_focused', []), ('ordinary', [101]), ('edit', [102])])
def test_current_focus_or_explicit_recovery(boundary, action, expected):
    service, api, clip, _, inject, _, results, send = boundary
    if action == 'edit':
        api.current = 102
        assert service.capture_before_edit()
    api.current = 102 if action == 'already_focused' else 201
    send()
    clip.callback('image', '')
    assert api.restored == expected
    assert service.last_outcome.hwnd == (101 if action == 'ordinary' else 102)
    assert results == [SendResult.SENT]
    inject.paste.assert_called_once()


@pytest.mark.parametrize('source', [201, 301, 0, 102])
def test_edit_with_no_input_does_not_use_old_history(boundary, source):
    service, api, clip, _, inject, _, results, send = boundary
    api.current, api.focus = source, None
    assert not service.capture_before_edit()
    api.current, api.focus = 201, 19
    send()
    clip.callback('image', '')
    assert results == [SendResult.COPIED_ONLY] and not api.restored
    inject.paste.assert_not_called()


@pytest.mark.parametrize('change', ['other_app', 'same_window', 'our_window', 'other_pid'])
@pytest.mark.parametrize('phase', ['preparing', 'modifiers'])
def test_input_identity_never_follows_a_later_target(boundary, change, phase):
    service, api, clip, _, inject, pending, results, send = boundary
    send()
    if phase == 'modifiers':
        api.held = True
        clip.callback('image', '')
        assert pending
    if change == 'other_app':
        api.current = 102
    elif change == 'same_window':
        api.focus = 19
    elif change == 'our_window':
        api.current = 201
    else:
        api.windows[101] = api.windows[102]
    if phase == 'preparing':
        clip.callback('image', '')
    api.held = False
    while pending:
        pending.pop(0)()
    expected = SendResult.CANCELLED if phase == 'preparing' else SendResult.COPIED_ONLY
    assert results == [expected] and not api.restored
    assert clip.payloads == ([] if phase == 'preparing' else ['image'])
    inject.paste.assert_not_called()


def test_while_waiting_to_restore_user_changed_app(boundary):
    service, api, clip, _, inject, pending, results, send = boundary
    api.current, api.held = 201, True
    send()
    clip.callback('image', '')
    api.current, api.held = 102, False
    pending.pop(0)()
    assert not api.restored and results == [SendResult.COPIED_ONLY]
    inject.paste.assert_not_called()


def test_queued_actions_cannot_erase_external_copy(boundary):
    service, api, clip, storage, inject, _, results, send = boundary
    send()
    send()
    clip.revision += 1
    clip.callback('a', '')
    QTest.qWait(10)
    clip.callback('b', '')
    assert results == [SendResult.CANCELLED] * 2
    assert not clip.payloads and not api.restored
    storage.add_recent_image.assert_not_called()
    inject.paste.assert_not_called()


def test_queued_publications_still_succeed_and_log_only_codes(boundary):
    service, api, clip, storage, inject, _, results, send = boundary
    send()
    send()
    clip.callback('a', '')
    QTest.qWait(10)
    clip.callback('b', '')
    assert results == [SendResult.SENT] * 2
    assert clip.payloads == ['a', 'b']
    service._history_tail.result(timeout=2)
    assert storage.add_recent_image.call_count == 2
    row = [r for r in crash_evidence.context_snapshot()['recent'] if r['event'] == 'send_result'][-1]
    assert row['kind'] == 'direct' and row['phase'] == 'input_submitted'
    assert set(row) == {'event','time','state','kind','phase','duration_ms'}


def test_clipboard_changed_after_publish_never_claims_manual_paste(boundary):
    from fluent_ui.components.send_feedback import show_send_feedback
    service, api, clip, storage, inject, pending, results, send = boundary
    api.held = True
    send()
    clip.callback('image', '')
    clip.revision += 1
    api.held = False
    pending.pop(0)()
    assert service.last_outcome.reason == 'clipboard_changed'
    host = Mock()
    show_send_feedback(host, results[0], service.last_outcome)
    from services.i18n import t
    assert host.notice.call_args.args[0] == t('发送已停止')
    service._history_tail.result(timeout=2)
    storage.add_recent_image.assert_called_once()
    inject.paste.assert_not_called()


def test_failing_consumer_releases_queue(boundary):
    service, api, clip, storage, inject, _, results, send = boundary
    service.send('synthetic.gif',clip,storage,Mock(side_effect=RuntimeError('receiver gone')))
    clip.callback('image', '')
    assert service._active is None
    send()
    clip.callback('image', '')
    assert results == [SendResult.SENT]


@pytest.mark.parametrize('mode', ['external', 'edit', 'switch', 'demo'])
def test_isolated_qt_image_receivers(app, tmp_path, monkeypatch, mode):
    """Real QMimeData + widgets; only Qt offscreen, never the Windows input stream."""
    if app.platformName() != 'offscreen':
        pytest.skip('isolated clipboard required')
    from PySide6.QtWidgets import QWidget, QVBoxLayout, QTextEdit
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QImage
    from services.clipboard import ClipboardService

    monkeypatch.setenv('NEKORI_APP_DATA', str(tmp_path / 'app'))
    app.clipboard().clear()
    window = QWidget()
    layout = QVBoxLayout(window)
    received = []
    class Receiver(QTextEdit):
        def insertFromMimeData(self, mime):
            assert mime.hasImage()
            received.append((self, mime.imageData().pixelColor(0, 0).name()))
    first, second = Receiver(), Receiver()
    layout.addWidget(first)
    layout.addWidget(second)
    window.show()
    window.activateWindow()
    first.setFocus()
    app.processEvents()
    assert app.focusWidget() is first
    image = QImage(8, 8, QImage.Format_ARGB32)
    image.fill(Qt.red)
    path = str(tmp_path / 'red.png')
    assert image.save(path)
    clip = ClipboardService(Mock(get=Mock(return_value=False)))
    storage = Mock()
    storage.config = None
    results = []
    class WidgetAPI(Inputs):
        def input_focus(self, hwnd):
            return id(app.focusWidget()), self.process_id(hwnd)
    api = WidgetAPI()
    api.current = 101
    injector = Mock()
    def paste():
        receiver = app.focusWidget()
        assert receiver in (first, second)
        QTest.keyClick(receiver, Qt.Key_V, Qt.ControlModifier)
        return True
    injector.paste.side_effect = paste
    service = SendTargetService(api=api, injector=injector)
    if mode == 'edit':
        assert service.capture_before_edit()
        api.current = 201
    if mode == 'demo':
        monkeypatch.setattr(service, 'valid', lambda *a, **kw: False)
    try:
        service.send(path, clip, storage, results.append)
        if mode == 'switch':
            second.setFocus()
        for _ in range(300):
            QTest.qWait(5)
            if results:
                break
        if mode in ('external', 'edit'):
            assert results == [SendResult.SENT] and received == [(first, '#ff0000')]
        elif mode == 'switch':
            assert results == [SendResult.CANCELLED] and received == []
        else:
            assert results == [SendResult.COPIED_ONLY] and received == []
        assert api.restored == ([101] if mode == 'edit' else [])
        mime = app.clipboard().mimeData()
        assert bool(mime is not None and mime.hasImage()) == (mode != 'switch')
    finally:
        service.cancel_requests()
        clip._prepare_pool.waitForDone()
        app.clipboard().clear()
        window.close()
        window.deleteLater()


def test_ordinary_window_activation_does_not_bind_history(boundary):
    import ctypes
    from types import SimpleNamespace
    from fluent_ui.components import browse_focus
    from services.send_intent import SendIntent
    service, api, clip, _, inject, _, results, _send = boundary
    msg = browse_focus.wintypes.MSG()
    msg.message = 0x21
    window = SimpleNamespace(send_target_service=service, _mouse_browsing=False)
    api.current, api.focus = 102, 27
    assert browse_focus.native_input(window, ctypes.addressof(msg)) is None
    # The prior external history remains legacy data, not explicit authority.
    assert service.last_external_hwnd == 101
    api.current = 201
    storage=Mock();storage.config=None
    service.send('synthetic.gif',clip,storage,results.append,
                 intent=SendIntent.QUICK_SEND,source_hwnd=201)
    clip.callback('image', '')
    assert not api.restored and results == [SendResult.COPIED_ONLY]
    inject.paste.assert_not_called()


@pytest.mark.parametrize('current', [0, 301, 999])
def test_invalid_activation_cannot_revive_previous_chat(boundary, current):
    service, api, clip, _, inject, _, results, send = boundary
    api.current = current
    service.capture_before_activation()
    api.current = 201
    send()
    clip.callback('image', '')
    assert not api.restored and results == [SendResult.COPIED_ONLY]
    inject.paste.assert_not_called()


@pytest.mark.parametrize('initial,final,reason', [
    (101, 17, 'input_submitted'), (101, 22, 'focus_changed'),
    (102, 22, 'input_submitted'), (102, None, 'focus_unavailable')])
def test_delayed_input_is_scoped_to_bound_window_and_known_child(boundary, initial, final, reason):
    service, api, clip, _, inject, pending, results, send = boundary
    api.current, api.focus = initial, None
    service.capture_foreground()
    send()
    clip.callback('image', '')
    assert pending and not results
    api.focus = final
    while pending:
        pending.pop(0)()
    assert service.last_outcome.reason == reason and not api.restored
    assert inject.paste.call_count == int(reason == 'input_submitted')


@pytest.mark.parametrize('after,expected', [(101, 'input_submitted'), (102, 'foreground_changed')])
def test_transient_blank_during_own_activation(boundary, after, expected):
    service, api, clip, _, inject, pending, results, send = boundary
    api.current = 201
    api.acquire_foreground = lambda _: setattr(api, 'current', 0)
    send()
    clip.callback('image', '')
    assert pending and not results
    pending.pop(0)()
    api.current = after
    pending.pop(0)()
    assert service.last_outcome.reason == expected
    assert inject.paste.call_count == int(after == 101)
