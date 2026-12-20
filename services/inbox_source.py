"""Identify the exact Inbox arrival through its inexpensive file metadata."""
import os
import stat


def inbox_stamp(path):
    try:
        entry = os.stat(path, follow_symlinks=False)
    except OSError:
        return None
    if not stat.S_ISREG(entry.st_mode) or not entry.st_size:
        return None
    return entry.st_dev, entry.st_ino, entry.st_size, entry.st_mtime_ns, entry.st_ctime_ns
