"""Coordinate a view's automatic projection with a card's in-flight gesture.

Only callers with same-scope background refreshes use defer(). Structural
changes and explicit navigation still cancel gestures via the existing card
identity checks. A release always runs its synchronous send/selection handler
before pending projections can change card identity or geometry.
"""
from PySide6.QtCore import QObject, QTimer


class PointerProjectionGate(QObject):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.active = None
        self._pending = {}
        self._drain = QTimer(self)
        self._drain.setSingleShot(True)
        self._drain.timeout.connect(self._flush)

    def watch(self, card):
        card.pointer_held_changed.connect(
            lambda held, card=card: self._held(card, held))

    def _held(self, card, held):
        if held:
            if self.active is not None and self.active is not card:
                self.active.cancel_pointer_press()
            self.active = card
            self._drain.stop()
        elif self.active is card:
            self.active = None
            if self._pending:
                self._drain.start(0)

    def defer(self, key, callback):
        if self.active is None:
            # A new, more recent refresh supersedes an undrained callback.
            self._pending.pop(key, None)
            return False
        self._pending[key] = callback
        return True

    def cancel(self):
        if self.active is not None:
            self.active.cancel_pointer_press()

    def clear(self):
        self._pending.clear()
        self._drain.stop()
        self.cancel()

    def _flush(self):
        if self.active is not None:
            return
        pending, self._pending = self._pending, {}
        for callback in pending.values():
            callback()
