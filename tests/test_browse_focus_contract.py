"""Focused policy tests; native Qt integration is exercised separately."""
import ctypes

import pytest
from PySide6.QtCore import Qt

from fluent_ui.components import browse_focus
from fluent_ui.main_window import MainWindow


class PinContract:
    set_main_topmost = MainWindow.set_main_topmost
    _sync_effective_topmost = MainWindow._sync_effective_topmost

    def __init__(self, mock, mode):
        self.band = False
        self.caption = False
        self.setting = False
        self.saved = False
        self.rejected = []
        self.config = type('Config', (), {})()
        self.config.config = {'always_on_top': False}
        self.setting_interface = type('Settings', (), {})()
        self.setting_interface.show_error = lambda *msg: self.rejected.append(msg)
        self.setting_interface.sync_external_preference = lambda key, value: setattr(self, 'setting', value)
        self.titleBar = type('Title', (), {})()
        self.titleBar.pinButton = type('Pin', (), {})()
        self.titleBar.pinButton.setPinned = lambda value: setattr(self, 'caption', value)

        def native(window, enabled, **kwargs):
            assert self is window
            if mode == 'native' or (mode == 'rollback' and not enabled):
                return False
            self.band = enabled
            return True

        def save(update):
            self.config.config.update(update)
            if mode in ('save', 'rollback'):
                raise OSError('simulated disk refusal')
            self.saved = update['always_on_top']

        self.config.update = save
        mock.setattr(browse_focus, 'topmost_state', lambda window: window.band)
        mock.setattr(browse_focus, 'synchronize_topmost', native)


@pytest.mark.parametrize('mode,native,committed', [
    ('okay', True, True), ('native', False, False),
    ('save', False, False), ('rollback', True, False),
])
def test_pin_commits_only_a_confirmed_native_band(monkeypatch, mode, native, committed):
    window = PinContract(monkeypatch, mode)
    assert window.set_main_topmost(True) is committed
    assert window.band is native and window.caption is native and window.setting is native
    assert window.saved is committed and window.config.config['always_on_top'] is committed
    assert bool(window.rejected) is not committed


def test_mouse_activate_before_qt_dispatch_remains_passive(monkeypatch):
    msg = browse_focus.wintypes.MSG()
    msg.message = 0x21
    records = []
    window = type('Browsing', (), {'_mouse_browsing': True})()
    monkeypatch.setattr(browse_focus, '_present_from_click', records.append)
    assert browse_focus.native_input(window, ctypes.addressof(msg)) == (True, 3)
    assert records == [window]


def test_only_dispatched_writable_left_press_requests_edit_focus(monkeypatch):
    calls = []
    window = type('Browsing', (), {'_mouse_browsing': True})()
    window.isActiveWindow = lambda: False
    window.activateWindow = lambda: calls.append('activate')
    editor = type('Editor', (), {})()
    editor.window = lambda: window
    editor.isEnabled = lambda: True
    editor.isReadOnly = lambda: True
    event = type('Press', (), {})()
    event.button = lambda: Qt.LeftButton

    def prepare(host, enabled):
        host._mouse_browsing = enabled
        calls.append('set')

    monkeypatch.setattr(browse_focus, 'set_browsing', prepare)
    browse_focus.claim_text_input(editor, event)
    editor.isReadOnly = lambda: False
    event.button = lambda: Qt.RightButton
    browse_focus.claim_text_input(editor, event)
    assert calls == []
    event.button = lambda: Qt.LeftButton
    browse_focus.claim_text_input(editor, event)
    assert calls == ['set', 'activate']
