"""A per-library FIFO for user edits. UI admission is not a database receipt."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event
import logging

from PySide6.QtCore import QObject, Qt, Signal, Slot

from services.index_transaction import begin_interactive


class InteractiveWrites(QObject):
    _ready = Signal(object)

    def __init__(self, storage):
        super().__init__()
        self.storage = storage
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='Library edit')
        self._pending = {}
        self._applying = 0
        self._ready.connect(self._consume, Qt.QueuedConnection)

    @property
    def busy(self):
        return bool(self._pending or self._applying)

    def submit(self, work, finished):
        """GUI only. work(bound_index, cancel_event); finished(value, error) on GUI."""
        if self._pool is None or getattr(self.storage, '_library_switching', False):
            return None
        cancel = Event()
        future = self._pool.submit(work, self.storage.index, cancel)
        self._pending[future] = cancel, finished
        future.add_done_callback(self._ready.emit)
        return cancel

    @Slot(object)
    def _consume(self, future):
        pending = self._pending.pop(future, None)
        if pending is None:
            return
        self._applying += 1
        try:
            try:
                value = future.result()
            except Exception as error:
                pending[1](None, error)
            else:
                pending[1](value, None)
        except Exception:
            # One failed GUI consumer must not skip other receipts at shutdown.
            logging.getLogger(__name__).exception('Could not apply library edit receipt')
        finally:
            self._applying -= 1

    def close(self):
        if self._pool is None:
            return
        # Already committed writes keep their real outcome. An edit waiting for
        # SQLite, or still in the FIFO, is cancelled without waiting 30 seconds.
        pool, self._pool = self._pool, None
        for cancelled, _ in self._pending.values():
            cancelled.set()
        pool.shutdown(wait=True, cancel_futures=True)
        for future in tuple(self._pending):
            self._consume(future)


def interactive_writes(storage):
    lane = getattr(storage, 'interactive_writes', None)
    if lane is None:
        lane = storage.interactive_writes = InteractiveWrites(storage)
    return lane
