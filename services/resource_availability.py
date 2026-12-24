"""One persisted availability state; disk checks happen at action boundaries."""
from pathlib import Path
import stat
import sqlite3
import threading
from PySide6.QtCore import QObject, Signal


def resource_file_present(path):
    """Only an absent leaf in a reachable directory is a missing resource."""
    path = Path(path)
    try:
        mode = path.stat().st_mode
    except FileNotFoundError:
        if not stat.S_ISDIR(path.parent.stat().st_mode):
            raise NotADirectoryError(str(path.parent))
        return False
    if not stat.S_ISREG(mode):
        raise OSError(f'Expected a regular resource file: {path}')
    return True


class ResourceAvailability(QObject):
    changed = Signal(object)  # committed tuple of (resource ID, absolute path, status)
    scan_failed = Signal(str)

    def __init__(self, index):
        super().__init__()
        self.index = index
        self._cancel = threading.Event()
        self._thread = None
        self._paused = self._deferred_scan = False

    @property
    def scan_in_flight(self):
        return self._thread is not None and self._thread.is_alive()

    def pause_admission(self):
        self._paused = True

    def resume_admission(self):
        self._paused = False
        if self._deferred_scan:
            self._deferred_scan = False
            self.start_scan()

    def start_scan(self):
        if self._paused:
            self._deferred_scan = True
            return
        if self._cancel.is_set() or (self._thread and self._thread.is_alive()):
            return
        def scan():
            try:
                self.refresh()
            except (OSError, sqlite3.Error) as error:
                if not self._cancel.is_set():
                    self.scan_failed.emit(str(error))
        self._thread = threading.Thread(target=scan, name='Library availability')
        self._thread.start()

    def stop(self):
        self._cancel.set()
        if self._thread is not None:
            self._thread.join()

    def exists(self, value, *, revalidate=False):
        return self.available_resource_id(value, revalidate=revalidate) is not None

    def available_resource_id(self, value, *, revalidate=False):
        """Return the identity of the resource checked at this action boundary."""
        return self._check_record(self.index.resource(value), revalidate)

    def available_bound_resource_id(self, value, resource_id, *, revalidate=False):
        """Validate the frozen identity without resolving the path to another row."""
        return self._check_record(self.index.bound_resource_record(resource_id, value), revalidate)

    def _check_record(self, record, revalidate):
        if record is None:
            return None
        if not revalidate:
            return record['id'] if record['status'] == 'normal' else None
        path = self.index.absolute_path(record)
        status = 'normal' if resource_file_present(path) else 'missing'
        if status != record['status']:
            with self.index.connect() as db:
                applied = db.execute('UPDATE resources SET status=? WHERE id=? AND relative_path=? AND status=?',
                                     (status, record['id'], record['relative_path'], record['status'])).rowcount
            if not applied:
                current = self.index.resource_by_id(record['id'])
                if (current and current['relative_path'] == record['relative_path']
                        and current['status'] == 'normal'):
                    return current['id']
                return None
            self.changed.emit(((record['id'], path, status),))
        return record['id'] if status == 'normal' else None

    def refresh(self):
        changes = []
        with self.index.connect() as db:
            records = db.execute('SELECT id,relative_path,status FROM resources').fetchall()
        for record in records:
            if self._cancel.is_set():
                return
            path = self.index.absolute_path(record)
            status = 'normal' if resource_file_present(path) else 'missing'
            if status != record['status']:
                changes.append((status, record['id'], record['relative_path'], record['status'], path))
        if not changes or self._cancel.is_set():
            return
        committed = []
        with self.index.connect() as db:
            for status, identity, relative, original, path in changes:
                if db.execute('UPDATE resources SET status=? WHERE id=? AND relative_path=? AND status=?',
                              (status, identity, relative, original)).rowcount:
                    committed.append((identity, path, status))
        if committed:
            self.changed.emit(tuple(committed))
