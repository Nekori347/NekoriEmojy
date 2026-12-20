"""Post-commit category covers. Owned by the existing import worker, not a new pool."""
import logging
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory

from services.exchange_icons import IMAGE_SUFFIXES
from services.library_index import ROOT


def file_version(path):
    s = path.stat()
    return s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns


class CoverIntent:
    pass


class ImportCovers:
    """Only one candidate per category per job. Source/target are catalog IDs,
    not display names. No image decode or storage lock before resources publish.
    """
    def __init__(self, storage):
        self.storage = storage
        self.index = storage.index
        self.pending = {}
        self.library_id = None

    def offer(self, node, resource, saved):
        if node == ROOT or node in self.pending or not self.storage.config.get('auto_category_icons', False):
            return
        path = Path(saved)
        if path.suffix.lower() not in IMAGE_SUFFIXES:
            return
        try:
            version = file_version(path)
            if self.library_id is None:
                with self.index.connect(search=False) as db:
                    identity = db.execute("SELECT value FROM library_meta WHERE key='library_id'").fetchone()
                    if identity is None:
                        return
                    self.library_id = identity[0]
            with self.storage.lock:
                intent = self.storage._cover_intents.setdefault(node, CoverIntent())
            self.pending[node] = (resource, path, version, intent)
        except (OSError, sqlite3.Error):
            pass  # Existing resources stay available even if enrichment is impossible.

    def finish(self, cancelled, changed):
        for node, candidate in self.pending.items():
            if cancelled():
                break
            try:
                if self._fill(node, *candidate, cancelled):
                    changed(node)
            except Exception:
                logging.getLogger('nekori.crash_evidence').warning('automatic_category_icon_failed', exc_info=True)
        self.pending.clear()

    def _active(self, cancelled):
        return (not cancelled() and self.storage.index is self.index
                and not getattr(self.storage, '_library_switching', False)
                and self.storage.config.get('auto_category_icons', False))

    def _fill(self, node, rid, path, version, intent, cancelled):
        if not self._active(cancelled) or file_version(path) != version:
            return False
        relative = self.index.relative_path(path)
        # Member and source identity, current category icon, and library ID
        # are rechecked in the transaction that publishes the rendered file.
        query = """SELECT r.*, m.value AS library_id FROM resources r
                   JOIN content c ON c.resource_id=r.id JOIN nodes n ON n.id=c.parent_id
                   JOIN library_meta m ON m.key='library_id'
                   WHERE r.id=? AND r.relative_path=? AND r.status='normal'
                     AND n.id=? AND n.icon=''"""
        args = rid, relative, node
        with self.index.connect(search=False) as db:
            row = db.execute(query, args).fetchone()
        if row is None or row['library_id'] != self.library_id:
            return False
        original = dict(row)
        frame, crop = self.index.representative(original)
        icon_dir = self.index.root / 'category_icons'
        icon_dir.mkdir(exist_ok=True)
        # Stage under the library for an atomic same-volume rename. Losing a
        # race never leaves a unique, unreferenced cover in the real directory.
        with TemporaryDirectory(prefix='.import-', dir=icon_dir) as staging:
            value = self.storage._store_node_icon_file(path, frame=frame, crop=crop, directory=staging)
            leaf = Path(value).name
            installed = None
            with self.storage.lock:
                if self.storage._cover_intents.get(node) is not intent:
                    return False  # Manual selection/clear since this work was offered.
                try:
                    with self.index.connect() as db:
                        db.execute('BEGIN IMMEDIATE')
                        current = db.execute(query, args).fetchone()
                        if (not self._active(cancelled) or current is None
                                or current['library_id'] != original['library_id']
                                or self.index.representative(dict(current)) != (frame, crop)
                                or file_version(path) != version):
                            return False
                        dest = icon_dir / leaf
                        if not dest.exists():
                            (Path(staging) / leaf).replace(dest)
                            installed = dest
                        db.execute("UPDATE nodes SET icon=? WHERE id=? AND icon=''", (value, node))
                except Exception:
                    if installed is not None:
                        installed.unlink(missing_ok=True)
                    raise
        return True
