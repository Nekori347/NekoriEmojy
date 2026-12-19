"""Intrinsic animation enrichment: bounded probes, no thumbnail metadata."""
import os
import sqlite3
from threading import Event
from time import monotonic
from itertools import islice
from contextlib import nullcontext
from PIL import Image
from PySide6.QtCore import QObject, Signal, QTimer, QRunnable, QCoreApplication, Slot


def probe_animation(path):
    """Two actual animation frames; APNG's optional poster is not animation."""
    try:
        with Image.open(path) as image:
            second = 2 if image.format == 'PNG' and image.info.get('default_image') else 1
            try:
                image.seek(second)
                return True
            except EOFError:
                return False
    except (OSError, ValueError):
        return None


def store_import_animation(storage, path, animated=None, *, expected_id=None, changed=None):
    """Persist an operation-local decode; return missing identity, never probe."""
    record = storage.index.resource(path)
    if not record or (expected_id and record['id'] != expected_id) or storage.index.animation_attribute(record) is not None:
        return None
    if type(animated) is bool and storage.index.set_animation_attribute(record, animated):
        if changed is not None:
            changed[record['id']] = animated
        return None
    return record['id']


class _Signals(QObject):
    completed = Signal(object, str, bool)


class _Batch(QRunnable):
    def __init__(self, index, cursor, cancelled, lock=None, targets=None):
        super().__init__()
        self.index, self.cursor, self.cancelled = index, cursor, cancelled
        self.lock = lock
        self.targets = targets
        self.signals = _Signals()

    def run(self):
        changed = {}; cursor = self.cursor; more = False
        try:
            if self.targets is None:
                with self.index.connect() as db:
                    rows = [dict(row) for row in db.execute(
                        "SELECT id,relative_path,metadata_json,status FROM resources WHERE id>? ORDER BY id LIMIT 16", (cursor,))]
                more = len(rows) == 16
            else:
                rows = [record for value in self.targets if (record := self.index.resource(value))]
            updates = []
            for record in rows:
                if self.cancelled.is_set():
                    more = False
                    break
                cursor = record['id']
                if record['status'] == 'missing' or self.index.animation_attribute(record) is not None:
                    continue
                try:
                    path = self.index.absolute_path(record)
                    before = os.stat(path)
                    animated = probe_animation(path)
                    after = os.stat(path)
                    if (animated is not None and not self.cancelled.is_set()
                            and (before.st_mtime_ns, before.st_size) == (after.st_mtime_ns, after.st_size)):
                        updates.append((record, animated, path, after.st_mtime_ns, after.st_size))
                except (OSError, ValueError, sqlite3.Error):
                    continue  # Missing/corrupt/busy resources remain unknown, retry next startup.
            # Replacements use Storage.lock. Verify source stamps again inside
            # that boundary; never publish the old file's probe onto new bytes.
            with self.lock if self.lock is not None else nullcontext():
                valid = []
                for record, animated, path, mtime, size in updates:
                    if self.cancelled.is_set():
                        break
                    try:
                        current = os.stat(path)
                        if (current.st_mtime_ns, current.st_size) == (mtime, size):
                            valid.append((record, animated))
                    except OSError:
                        continue
                if valid and not self.cancelled.is_set():
                    changed = self.index.set_animation_attributes(valid)
        except sqlite3.Error:
            pass  # Catalog unavailable; no UI/launch failure or retry loop.
        try:
            self.signals.completed.emit(changed, cursor, more)
        except RuntimeError:
            pass  # Gallery was retired; no retained Qt receiver.


class AnimationBackfill(QObject):
    """One finite, low-priority catalog pass belonging to the current gallery."""
    changed = Signal(object)
    requested = Signal(str)
    progress = Signal(int, int)

    def __init__(self, storage, parent, *, start=True):
        super().__init__(parent)
        self.storage = storage
        self.cancelled = Event()
        self.scan_more = True
        self.enabled = False
        self.active = False
        self.paused = False
        self.pending = set()
        self.todo = {}
        self.total = 0
        self._foreground_until = 0
        self._last_report = 0
        self.task = None
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self._next)
        self.requested.connect(self._request)
        cancelled = self.cancelled
        self.destroyed.connect(lambda *_: cancelled.set())
        app = QCoreApplication.instance()
        if app:
            app.aboutToQuit.connect(self.stop)
        if start:
            self.start()

    def start(self):
        self.active = True
        self.update_preference(delay=1500)

    def update_preference(self, *, delay=100):
        enabled = bool(self.storage.config.config.get('show_animation_badges', True))
        if not self.active or self.cancelled.is_set() or enabled == self.enabled:
            return
        self.enabled = enabled
        if enabled:
            self._schedule(delay)
            if self.total:
                self._report(force=True)
        else:
            self.timer.stop()
            self.progress.emit(0, 0)

    def yield_to_foreground(self, milliseconds=250):
        self._foreground_until = max(self._foreground_until, monotonic() + milliseconds / 1000)

    def pause_admission(self):
        self.paused = True
        self.timer.stop()

    def resume_admission(self):
        self.paused = False
        self._schedule()

    def stop(self):
        self.cancelled.set()
        self.timer.stop()
        self.pending.clear()
        self.todo.clear()

    @Slot(str)
    def _request(self, identity):
        if self.cancelled.is_set():
            return
        self.pending.add(identity)
        self._schedule()

    def _schedule(self, delay=100):
        if (self.enabled and not self.paused and not self.cancelled.is_set() and self.task is None
                and not self.timer.isActive() and (self.pending or self.scan_more or self.todo)):
            self.timer.start(delay)

    def _report(self, *, force=False):
        now = monotonic()
        if self.enabled and self.total and (force or now - self._last_report >= .25):
            self.progress.emit(self.total - len(self.todo), self.total)
            self._last_report = now

    def _next(self):
        if self.paused or not self.enabled or self.cancelled.is_set() or self.task is not None:
            return
        if not self.pending and not self.scan_more and not self.todo:
            return
        from fluent_ui.components.emoji_card import _thumbnail_pool
        imports = getattr(self.storage, 'desktop_imports', None)
        loader = self.parent()
        gallery = loader.parent() if loader is not None else None
        quick_panel = getattr(gallery.window(), 'quick_panel', None) if gallery is not None else None
        previews = (getattr(gallery, 'preview_controller', None), getattr(quick_panel, 'preview_controller', None))
        if (monotonic() < self._foreground_until or _thumbnail_pool.activeThreadCount()
                or any(preview and preview.popup.isVisible() for preview in previews)
                or getattr(loader, 'wanted', None) or getattr(loader, 'running', None)
                or getattr(imports, 'worker', None) is not None
                or getattr(gallery, '_delete_worker', None) is not None):
            self._schedule(125)
            return
        if self.scan_more:
            self.scan_more = False
            try:
                self.todo = dict.fromkeys(self.storage.index.pending_animation_ids())
            except sqlite3.Error:
                self.todo = {}
            self.total = len(self.todo)
            self._report(force=True)
        targets = tuple(islice(self.pending, 2))
        if not targets:
            targets = tuple(islice(self.todo, 2))
        if not targets:
            return
        self.pending.difference_update(targets)
        self.task = _Batch(self.storage.index, '', self.cancelled, self.storage.lock, targets)
        self.task.signals.completed.connect(self._completed)
        _thumbnail_pool.start(self.task, -1)

    def _completed(self, changed, _cursor, _more):
        targets = self.task.targets
        self.task = None
        if self.cancelled.is_set():
            return
        for identity in targets:
            self.todo.pop(identity, None)
        # A rebind may invalidate an observed result after commit but before
        # this queued callback runs. Its target is already waiting in pending.
        for identity in changed.keys() & self.pending:
            record = self.storage.index.resource_by_id(identity)
            if not record or self.storage.index.animation_attribute(record) is not changed[identity]:
                del changed[identity]
        if changed:
            self.changed.emit(changed)
        self._report(force=not self.todo)
        if not self.todo:
            self.total = 0
        self._schedule()
