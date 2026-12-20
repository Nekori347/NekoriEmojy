"""Internal drags carry resource paths; external file drops receive disposable copies."""
import json
import os
import shutil
import stat
import tempfile
import time
from pathlib import Path

from PySide6.QtCore import QByteArray, QMetaType, QMimeData, QUrl

from services.app_paths import app_data_dir


def execute_resource_drag(drag):
    """Use target feedback only on a native Windows desktop; keep safe Qt fallback."""
    from PySide6.QtGui import QGuiApplication
    from PySide6.QtCore import Qt
    if os.name == 'nt' and QGuiApplication.platformName() == 'windows':
        try:
            from services.windows_resource_drag import execute
            import pywintypes
        except ImportError:
            pass  # no native receiver capability; disposable files remain safe
        else:
            try:
                return execute(drag)
            except (OSError, pywintypes.error, pywintypes.com_error) as error:
                # Never restart a failed OLE session or infer a deletion from it.
                drag.mimeData().error = error
                return False
    drag.exec(Qt.CopyAction | Qt.MoveAction, Qt.CopyAction)
    return False


def _file_stamp(path):
    value = os.stat(path)
    if not stat.S_ISREG(value.st_mode):
        return None
    return (value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns, value.st_ctime_ns)


class ResourceDragMimeData(QMimeData):
    """Materialize only when a target requests file URLs/text, not for internal moves.

    Keep exports beyond QDrag.exec(): chat clients may open dropped files later.
    Old exports are reclaimed on the next process's first external export.
    Never use hard links or fall back to the managed source on copy failure.
    """
    _cleaned_roots = set()

    def __init__(self, paths, *, validate_sources=None):
        super().__init__()
        from fluent_ui.components.drop_contract import RESOURCE_MIME
        paths = tuple(paths)
        self.setData(RESOURCE_MIME, json.dumps(paths).encode('utf-8'))
        self._source_stamps = {}
        for path in paths:
            try:
                stamp = _file_stamp(path)
            except OSError:
                continue
            if stamp is not None:
                self._source_stamps[path] = stamp
        self._sources = tuple(path for path in paths if path in self._source_stamps)
        self._validate_sources = validate_sources
        self._exports = None
        self.error = None
        self.complete_file_delivery = False
        self.external_usage_accepted = False
        self._resource_count = len(paths)
        from fluent_ui.components.drop_contract import prepare_drag,DRAG_SESSION_MIME
        operation=prepare_drag(self)
        self.setData(DRAG_SESSION_MIME,operation.id.encode())

    def formats(self):
        formats = super().formats()
        return formats + ['text/uri-list', 'text/plain'] if self._sources else formats

    def hasFormat(self, mime_type):
        if mime_type in ('text/uri-list', 'text/plain'):
            return bool(self._sources)
        return super().hasFormat(mime_type)

    def _require_current_sources(self):
        if self._validate_sources is not None and not self._validate_sources():
            raise OSError('Resource binding changed during drag')
        if any(_file_stamp(path) != stamp for path, stamp in self._source_stamps.items()):
            raise OSError('Source file changed during drag')

    def _files(self):
        if self._exports is not None:
            return self._exports
        self._exports = []
        started=time.perf_counter()
        folder = None
        try:
            self._require_current_sources()
            root = app_data_dir() / 'cache' / 'external_drag'
            root.mkdir(parents=True, exist_ok=True)
            if root not in self._cleaned_roots:
                self._cleaned_roots.add(root)
                cutoff = time.time() - 7 * 24 * 60 * 60
                for folder in root.glob('drag-*'):
                    if (folder.is_dir() and not folder.is_symlink()
                            and folder.resolve().parent == root.resolve()
                            and folder.stat().st_mtime < cutoff):
                        shutil.rmtree(folder, ignore_errors=True)
            folder = Path(tempfile.mkdtemp(prefix='drag-', dir=root))
            exports = []
            for i, source in enumerate(self._sources):
                # Separate directories preserve original names even for duplicate basenames.
                destination = folder / str(i) / Path(source).name
                destination.parent.mkdir()
                shutil.copyfile(source, destination)
                exports.append(str(destination))
            # Only publish the disposable filenames once every copied
            # source and its catalog binding still match the gesture.
            self._require_current_sources()
            self._exports = exports
            self.complete_file_delivery = len(exports) == self._resource_count
        except OSError as error:
            self.error = error
            if folder is not None:
                shutil.rmtree(folder, ignore_errors=True)
        finally:
            self._validate_sources = None
        from fluent_ui.components.drop_contract import prepare_drag
        operation=prepare_drag(self)
        from services import crash_evidence as evidence
        evidence.breadcrumb('drag_files_prepared',session=operation.id,files=len(self._exports),elapsed_ms=round((time.perf_counter()-started)*1000,2),failed=self.error is not None)
        return self._exports

    def retrieveData(self, mime_type, preferred_type):
        if mime_type == 'text/uri-list':
            urls = [QUrl.fromLocalFile(path) for path in self._files()]
            if preferred_type.id() == QMetaType.QVariantList:
                return urls
            return QByteArray(b''.join(bytes(url.toEncoded()) + b'\r\n' for url in urls))
        if mime_type == 'text/plain':
            text = os.pathsep.join(self._files())
            return QByteArray(text.encode('utf-8')) if preferred_type.id() == QMetaType.QByteArray else text
        return super().retrieveData(mime_type, preferred_type)
