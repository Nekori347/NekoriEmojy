"""Mouse browsing and deliberate keyboard entry share the same existing window and sender."""
import ctypes
from ctypes import wintypes

from PySide6.QtCore import Qt
from PySide6.QtGui import QCursor
from PySide6.QtWidgets import QApplication, QLineEdit, QTextEdit, QPlainTextEdit, QAbstractSpinBox

KEY = "nonactivating_browse"
_NOACTIVATE = 0x08000000   # WS_EX_NOACTIVATE
_STYLE = -20
# Declare handle-sized arguments on our own DLL object, not another component's ctypes proxy.
_user = ctypes.WinDLL("user32", use_last_error=True)
_user.GetWindowLongW.argtypes = (wintypes.HWND, ctypes.c_int)
_user.GetWindowLongW.restype = wintypes.LONG
_user.SetWindowLongW.argtypes = (wintypes.HWND, ctypes.c_int, wintypes.LONG)
_user.SetWindowLongW.restype = wintypes.LONG
_user.SetWindowPos.argtypes = (wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
                               ctypes.c_int, ctypes.c_int, wintypes.UINT)
_user.SetWindowPos.restype = wintypes.BOOL


def raise_without_activation(window):
    """Bring this HWND to the top of its current band without refocusing."""
    if QApplication.platformName() != "windows" or not window.isVisible():
        return False
    # HWND_TOP preserves both the current topmost band and keyboard focus.
    # NOOWNERZORDER ensures an auxiliary window cannot reorder its owner.
    flags = 0x0010 | 0x0002 | 0x0001 | 0x0200
    return bool(_user.SetWindowPos(int(window.winId()), None, 0, 0, 0, 0, flags))


def set_browsing(window, enabled):
    enabled = bool(enabled)
    if not enabled and not getattr(window, "_mouse_browsing", False):
        return False
    # Qt's own non-activating show and Windows' click activation are separate.
    window.setAttribute(Qt.WA_ShowWithoutActivating, enabled)
    if QApplication.platformName() == "windows":
        hwnd = int(window.winId())
        style = _user.GetWindowLongW(hwnd, _STYLE)
        updated = style | _NOACTIVATE if enabled else style & ~_NOACTIVATE
        if style != updated:
            ctypes.set_last_error(0)
            previous = _user.SetWindowLongW(hwnd, _STYLE, updated)
            if not previous and ctypes.get_last_error():
                window.setAttribute(Qt.WA_ShowWithoutActivating, False)
                window._mouse_browsing = False
                return False
    window._mouse_browsing = enabled
    return enabled


def prepare(window, *, keyboard=False):
    return set_browsing(window, not keyboard and window.config.get(KEY, False))


def resume_after_edit(window):
    # Losing keyboard focus finishes the explicit editing exception, not the panel.
    config = getattr(window, 'config', None)
    if (config is not None and config.get(KEY, False) and window.isVisible()
            and not window.isActiveWindow() and not getattr(window, '_mouse_browsing', False)):
        set_browsing(window, True)


def editing_widget(widget, window):
    while widget is not None and widget is not window:
        if isinstance(widget, (QLineEdit, QTextEdit, QPlainTextEdit, QAbstractSpinBox)) and not widget.isReadOnly():
            return True
        widget = widget.parentWidget()
    return False


def mouse_activation(window, message):
    if not getattr(window, "_mouse_browsing", False) or not message:
        return None
    msg = wintypes.MSG.from_address(int(message))
    if msg.message != 0x21:  # WM_MOUSEACTIVATE
        return None
    target = QApplication.widgetAt(QCursor.pos())
    if target is not None and target.window() is window and editing_widget(target, window):
        set_browsing(window, False)
        return True, 1  # MA_ACTIVATE: process this same click normally.
    raise_without_activation(window)
    return True, 3  # MA_NOACTIVATE (not MA_NOACTIVATEANDEAT).
