"""Filesystem identity shared by delivery and reviewed deletion."""
import os
from dataclasses import dataclass


def source_path_key(path):
    return os.path.normcase(os.path.abspath(path))


def file_stamp(path, result=None):
    try:
        st = result if result is not None else os.stat(path)
        return (source_path_key(path), st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
    except OSError:
        return None


@dataclass(frozen=True)
class DeletionReview:
    catalog: object
    resource_id: str
    path: str
    stamp: tuple | None
