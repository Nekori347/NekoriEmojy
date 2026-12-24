"""Mouse browsing and deliberate keyboard entry share the same existing window and sender."""
import ctypes
from ctypes import wintypes

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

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
_user.IsWindow.argtypes = (wintypes.HWND,)
_user.IsWindow.restype = wintypes.BOOL


# Z order is independent of the window's focus and persistent topmost band.
_TOP, _BOTTOM, _TOPMOST, _NOT_TOPMOST = None, 1, -1, -2
_TOPMOST_STYLE = 0x00000008
_KEEP_SIZE_POSITION_FOCUS = 0x0001 | 0x0002 | 0x0010
_KEEP_OWNER_ORDER = 0x0200
_MOUSE_DOWN = frozenset((0x0201, 0x0204, 0x0207, 0x020B, 0x00A1, 0x00A4, 0x00A7, 0x00AB))


def _place(hwnd, insert_after, *, keep_owner=True):
    flags = _KEEP_SIZE_POSITION_FOCUS | (_KEEP_OWNER_ORDER if keep_owner else 0)
    return bool(_user.SetWindowPos(hwnd, insert_after, 0, 0, 0, 0, flags))


def _is_topmost(hwnd):
    return bool(_user.GetWindowLongW(hwnd, _STYLE) & _TOPMOST_STYLE)


def _raise_ordinary_without_activation(hwnd):
    # With another process in the foreground, HWND_TOP can report success
    # without moving ahead of it. Reinsert into the normal band synchronously.
    # Keep the existing owner/owned order by letting Windows place the group.
    if not _place(hwnd, _TOPMOST, keep_owner=False):
        return False
    restored = _place(hwnd, _NOT_TOPMOST, keep_owner=False)
    if _is_topmost(hwnd):
        # If demotion fails, prefer losing the raise over leaving a pin.
        _place(hwnd, _BOTTOM, keep_owner=False)
        return False
    return restored


def topmost_state(window):
    """The live HWND band, or None if there is no readable native state."""
    if QApplication.platformName() != "windows":
        return None
    hwnd = int(window.winId())
    if not hwnd or not _user.IsWindow(hwnd):
        return None
    ctypes.set_last_error(0)
    style = _user.GetWindowLongW(hwnd, _STYLE)
    if not style and ctypes.get_last_error():
        return None
    return bool(style & _TOPMOST_STYLE)


def synchronize_topmost(window, enabled, *, present=False):
    current = topmost_state(window)
    if current is None:
        return False
    hwnd = int(window.winId())
    if current != enabled:
        if not _place(hwnd, _TOPMOST if enabled else _NOT_TOPMOST):
            return False
        return topmost_state(window) == enabled
    if present and window.isVisible():
        # Raising within a band is not part of committing a pin preference.
        _place(hwnd, _TOP)
        return topmost_state(window) == enabled
    return True


def raise_without_activation(window, *, browse_intent=False):
    """Bring the window forward without changing its persistent band or focus."""
    if QApplication.platformName() != "windows" or not window.isVisible():
        return False
    hwnd = int(window.winId())
    if browse_intent and not _is_topmost(hwnd):
        return _raise_ordinary_without_activation(hwnd)
    return _place(hwnd, _TOP)


def present(window, *, activate):
    raise_without_activation(window, browse_intent=not activate)
    if activate:
        window.activateWindow()


def _write_browsing_style(hwnd, enabled):
    style = _user.GetWindowLongW(hwnd, _STYLE)
    updated = style | _NOACTIVATE if enabled else style & ~_NOACTIVATE
    if style == updated:
        return True
    ctypes.set_last_error(0)
    previous = _user.SetWindowLongW(hwnd, _STYLE, updated)
    return bool(previous) or not ctypes.get_last_error()


def synchronize_browsing_style(window):
    # Qt can restore the extended style or create a new HWND on show/state change;
    # keep this window's current input intent, including a deliberate edit.
    if QApplication.platformName() == "windows" and hasattr(window, "_mouse_browsing"):
        return _write_browsing_style(int(window.winId()), window._mouse_browsing)
    return True


def set_browsing(window, enabled):
    enabled = bool(enabled)
    previous = getattr(window, "_mouse_browsing", False)
    if not enabled and not previous:
        return False
    # Qt's own non-activating show and Windows' click activation are separate.
    window.setAttribute(Qt.WA_ShowWithoutActivating, enabled)
    if QApplication.platformName() == "windows" and not _write_browsing_style(int(window.winId()), enabled):
        window.setAttribute(Qt.WA_ShowWithoutActivating, previous)
        return previous
    window._mouse_browsing = enabled
    return enabled


def is_nonactivating(window):
    from services.send_intent import configured_intent, SendIntent
    config = getattr(window, 'config', None)
    if config is None:
        return False
    intent = configured_intent(config)
    return intent is SendIntent.QUICK_SEND


def uses_explicit_intent(window):
    from services.send_intent import configured_intent
    config = getattr(window, 'config', None)
    return config is not None and configured_intent(config) is not None


def prepare(window, *, keyboard=False):
    return set_browsing(window, not keyboard and is_nonactivating(window))


def resume_after_edit(window):
    # Losing keyboard focus finishes the explicit editing exception, not the panel.
    if getattr(window, '_modal_edit_depth', 0):
        return
    config = getattr(window, 'config', None)
    if (config is not None and is_nonactivating(window) and window.isVisible()
            and not window.isActiveWindow() and not getattr(window, '_mouse_browsing', False)):
        if uses_explicit_intent(window):
            sender = getattr(window, 'send_target_service', None)
            if sender is not None:
                sender.retire_edit(int(window.winId()))
        set_browsing(window, True)


def start_text_edit(window):
    if not is_nonactivating(window) and not getattr(window, '_mouse_browsing', False):
        return
    sender = getattr(window, 'send_target_service', None)
    if sender is not None:
        sender.begin_edit(int(window.winId()))
    set_browsing(window, False)


def end_text_edit(window):
    if not uses_explicit_intent(window) or not is_nonactivating(window):
        return
    if getattr(window, '_mouse_browsing', False):
        return
    set_browsing(window, True)
    sender = getattr(window, 'send_target_service', None)
    if sender is not None:
        sender.finish_edit(int(window.winId()))


def watch_editor_exit(window, editor):
    """Return to browsing once the explicit text editor has finished."""
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QLineEdit, QTextEdit, QPlainTextEdit

    def editing(widget):
        return widget is not None and (widget is editor or editor.isAncestorOf(widget))

    def changed(old, new):
        if (not uses_explicit_intent(window) or not editing(old)
                or editing(new) or not is_nonactivating(window)):
            return
        if isinstance(new, (QLineEdit, QTextEdit, QPlainTextEdit)) and new.window() is window:
            return
        def finish():
            if (not window.isVisible() or not window.isActiveWindow()
                    or getattr(window, '_modal_edit_depth', 0) or editing(QApplication.focusWidget())
                    or QApplication.activePopupWidget() is not None):
                return
            from services.drag_activity import drag_activity
            if drag_activity().operation is not None:
                # An explicit native drag ends the edit session; never steal
                # focus from its nested native loop.
                window.send_target_service.retire_edit(int(window.winId()))
                set_browsing(window, True)
                return
            surface = getattr(window, 'gallery_interface', window)
            gate = getattr(surface, '_pointer_projection', None)
            card = getattr(gate, 'active', None)
            if card is not None:
                # StrongFocus cards can make the editor lose focus at press.
                # A release must run its synchronous admission first so the
                # captured edit lease is not consumed by this idle callback.
                card.pointer_held_changed.connect(
                    lambda held: QTimer.singleShot(0, window, finish) if not held else None,
                    Qt.ConnectionType.SingleShotConnection)
                return
            end_text_edit(window)
        QTimer.singleShot(0, window, finish)
    app = QApplication.instance()
    app.focusChanged.connect(changed)
    def detach(*_):
        try:
            app.focusChanged.disconnect(changed)
        except (RuntimeError, TypeError):
            pass
    window.destroyed.connect(detach)


def modal_edit(window):
    """A deliberate rename/tag edit may activate; restore browsing on exit."""
    from contextlib import contextmanager
    @contextmanager
    def scope():
        explicit = uses_explicit_intent(window) and is_nonactivating(window)
        if explicit:
            if getattr(window, '_mouse_browsing', False):
                start_text_edit(window)
            window._modal_edit_depth = getattr(window, '_modal_edit_depth', 0) + 1
        try:
            yield
        finally:
            if explicit:
                window._modal_edit_depth -= 1
                if not window._modal_edit_depth:
                    end_text_edit(window)
    return scope()


def prepare_pointer_menu(menu, window):
    if uses_explicit_intent(window) and getattr(window, '_mouse_browsing', False):
        set_browsing(menu, True)


def claim_text_input(editor, event):
    """Invoked by the writable editor that already received the Qt press."""
    if event.button() != Qt.LeftButton or editor.isReadOnly() or not editor.isEnabled():
        return
    window = editor.window()
    if not getattr(window, "_mouse_browsing", False):
        return
    start_text_edit(window)
    if not window._mouse_browsing and not window.isActiveWindow():
        window.activateWindow()


def _present_from_click(window):
    # Do not bypass visible Qt popups/modality. An already hidden transient is
    # not a reason to suppress a real click on the underlying native window.
    if not any(widget is not None and widget.isVisible() for widget in (
            QApplication.activeModalWidget(), QApplication.activePopupWidget())):
        raise_without_activation(window, browse_intent=getattr(window, "_mouse_browsing", False))


def native_input(window, message):
    # Shiboken's VoidPtr has a false truth value for a size-zero view even
    # with a valid MSG address. Test the native address, not the wrapper.
    address = 0 if message is None else int(message)
    if not address:
        return None
    msg = wintypes.MSG.from_address(address)
    if msg.message in _MOUSE_DOWN:
        # Mouse activation is not sent again to an already-active window.
        # Observe the press (including a native caption) without consuming it.
        _present_from_click(window)
        return None
    if msg.message != 0x21:  # WM_MOUSEACTIVATE
        return None
    if not getattr(window, "_mouse_browsing", False):
        return None
    # Let Qt choose the actual receiver before text clicks can request focus.
    # Early activation can reveal a tool button and redirect the original press.
    _present_from_click(window)
    return True, 3  # MA_NOACTIVATE (not MA_NOACTIVATEANDEAT).
