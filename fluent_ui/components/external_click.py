"""Observe actual outside mouse presses only while the temporary panel is open."""
import logging
from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import QApplication


def outside_panel_at(x, y, panel_hwnd, internal_windows):
    """Unknown hits are not evidence. Resolve the native root and owner chain."""
    try:
        import win32gui, win32con, pywintypes
    except ImportError:
        return False
    try:
        hwnd = win32gui.WindowFromPoint((int(x), int(y)))
        if not hwnd:
            return False
        root = win32gui.GetAncestor(hwnd, win32con.GA_ROOT)
        if not root:
            return False
        inside = internal_windows | {panel_hwnd}
        visited = set()
        while root and root not in visited:
            if root in inside:
                return False
            visited.add(root)
            root = win32gui.GetWindow(root, win32con.GW_OWNER)
        # Includes an unrelated top-level window in our own process (main
        # gallery). Internal child/menu/modal windows match the owner chain.
        return True
    except (OSError, RuntimeError, pywintypes.error):
        return False


class ExternalClickWatcher(QObject):
    clicked = Signal(int)

    def __init__(self, parent=None, *, classify=outside_panel_at, factory=None):
        super().__init__(parent)
        self._classify = classify
        self._factory = factory
        self._listener = None
        self._panel_hwnd = None
        self._internal_windows = frozenset()
        self.generation = 0

    def include(self, hwnd):
        self._internal_windows = self._internal_windows | {hwnd}

    def exclude(self, hwnd):
        self._internal_windows = self._internal_windows - {hwnd}

    def start(self, panel_hwnd):
        if self._listener is not None:
            if panel_hwnd == self._panel_hwnd:
                return
            self.stop()
        if self._factory is None and QApplication.platformName() != 'windows':
            return
        self.generation += 1
        generation = self.generation
        self._panel_hwnd = panel_hwnd

        def pressed(x, y, _button, down):
            # Coordinates are only used for immediate classification, never
            # recorded. No mouse event is suppressed or replayed.
            if (down and generation == self.generation
                    and self._classify(x, y, panel_hwnd, self._internal_windows)):
                try:
                    self.clicked.emit(generation)
                except RuntimeError:
                    pass
        try:
            factory = self._factory
            if factory is None:
                from pynput.mouse import Listener
                factory = Listener
            self._listener = factory(on_click=pressed)
            self._listener.start()
        except (OSError, RuntimeError, ImportError):
            logging.getLogger('nekori.quick').exception('Outside-click observer unavailable')
            self.stop()

    def stop(self):
        self.generation += 1
        listener, self._listener = self._listener, None
        self._panel_hwnd = None
        self._internal_windows = frozenset()
        if listener is not None:
            listener.stop()
