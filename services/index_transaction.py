"""Cooperative lock acquisition for interactive SQLite edits."""
from concurrent.futures import CancelledError
from time import monotonic
import sqlite3


def begin_interactive(db, cancelled=None):
    """SQLite waits only on the worker. Shutdown can interrupt a contended lock."""
    if cancelled is None:
        db.execute('BEGIN IMMEDIATE')
        return
    db.execute('PRAGMA busy_timeout=40')
    deadline = monotonic() + 30
    while not cancelled.is_set():
        try:
            db.execute('BEGIN IMMEDIATE')
            if cancelled.is_set():
                raise CancelledError()
            return
        except sqlite3.OperationalError as error:
            if (getattr(error, 'sqlite_errorcode', 0) & 255) != sqlite3.SQLITE_BUSY or monotonic() >= deadline:
                raise
    raise CancelledError()

