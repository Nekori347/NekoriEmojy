"""Private, reproducible derivatives with separately owned clipboard file offers."""
from collections import OrderedDict
from dataclasses import dataclass
import hashlib
import os
from services.resource_identity import file_stamp
from pathlib import Path
import re
import shutil
import stat
from threading import RLock
from time import monotonic, time
import uuid
from weakref import WeakSet

from PIL import Image
from PySide6.QtGui import QImage, QImageReader


EXPORT_GRACE_SECONDS = 600
_YIELD_RETIREMENT = object()


# Bump recipe ids only when output behavior changes. WebP adds no dependency.
RECIPES = {
    'gif': ('gif-median255-alpha128-v1', '.gif'),
    'webp': ('webp-lossless-m0-q25-exact-v1', '.webp'),
}
_TOKEN = re.compile(r'[a-f0-9]{32}')
_DERIVATIVE = re.compile(r'[a-f0-9]{64}\.(?:gif|webp)')
_TEMPORARY = re.compile(r'\.[a-f0-9]{32}\.part(?:\.[a-f0-9]{32}\.tmp)?')


def commit_snapshot(stage, destination):
    # Keep the first complete file even if an external consumer still has it.
    try:
        if os.name == 'nt':
            os.rename(stage, destination)
        else:
            os.link(stage, destination)
    except FileExistsError:
        pass


def _decode(path, expected_format=None):
    before = file_stamp(path)
    if not before or not before[3]:
        return None
    reader = QImageReader(str(path))
    reader.setDecideFormatFromContent(True)
    if expected_format and bytes(reader.format()) != expected_format.encode('ascii'):
        return None
    pixels = reader.read()
    if pixels.isNull() or file_stamp(path) != before:
        return None
    return pixels, before


@dataclass(frozen=True)
class _Offer:
    path: Path
    stamp: tuple


@dataclass(eq=False)
class _Pin:
    folder: Path


class PayloadCache:
    """Preparation is single-flight in one process, never deduplicates inputs.

    The private derivative is never an offered URL. Exports are independent
    copies, version-checked before reuse, and never overwritten in place.
    Idle maintenance scans and deletes outside the foreground preparation lock.
    """

    def __init__(self, root, *, ttl=7 * 86400, export_grace=EXPORT_GRACE_SECONDS,
                 derivative_budget=256 * 2**20, export_budget=512 * 2**20,
                 scan_batch=8):
        self.derivatives = Path(root) / 'derivatives'
        self.exports = Path(root) / 'exports'
        self._ttl = ttl
        self._grace = export_grace
        self._budgets = {self.derivatives: derivative_budget, self.exports: export_budget}
        self._scan_batch = scan_batch
        self._lock = RLock()
        self._pins = WeakSet()
        self._offers = OrderedDict()
        self._scans = {}
        self._pending_entries = {}
        self._next_scan = {}
        self._estimate = {}
        self._scanned_size = {}
        self._added_during_scan = {}
        self._sweeping = False

    def _account(self, root, delta):
        self._estimate[root] = max(0, self._estimate.get(root, 0) + delta)
        if root in self._scans:
            self._added_during_scan[root] = max(0, self._added_during_scan.get(root, 0) + delta)

    @staticmethod
    def _touch(path):
        try:
            os.utime(path, None)
        except OSError:
            pass

    def _derivative(self, source, version, mode, encode_gif):
        recipe, suffix = RECIPES[mode]
        key = hashlib.sha256(repr((version, recipe)).encode('utf-8', 'surrogatepass')).hexdigest()
        self.derivatives.mkdir(parents=True, exist_ok=True)
        final = self.derivatives / (key + suffix)
        # Exports never point here, so an invalid derivative may be atomically
        # replaced without invalidating a receiver's outstanding file offer.
        current = _decode(final, suffix[1:])
        if current is None:
            stage = self.derivatives / ('.' + uuid.uuid4().hex + '.part')
            previous = file_stamp(final)
            try:
                if mode == 'gif':
                    if not encode_gif(str(source), str(stage)):
                        return None
                else:
                    with Image.open(source) as image:
                        image.convert('RGBA').save(
                            stage, format='WEBP', lossless=True, quality=25, method=0, exact=True)
                current = _decode(stage, suffix[1:])
                if current is None or file_stamp(source) != version:
                    return None
                os.replace(stage, final)
                self._account(self.derivatives, current[1][3] - (previous[3] if previous else 0))
            finally:
                stage.unlink(missing_ok=True)
        self._touch(final)
        return final, current[0]

    def _offer(self, key, payload, name, pixels=None):
        known = self._offers.get(key)
        if known is not None and file_stamp(known.path) == known.stamp:
            self._offers.move_to_end(key)
            self._touch(known.path.parent)
            pin = _Pin(known.path.parent)
            self._pins.add(pin)
            image = QImage(str(known.path)) if pixels is None else pixels
            return known, pin, image
        self._offers.pop(key, None)
        before = file_stamp(payload)
        if not before:
            raise FileNotFoundError(payload)
        folder = self.exports / uuid.uuid4().hex
        folder.mkdir(parents=True)
        stage = folder / '.copy.part'
        final = folder / name
        try:
            shutil.copyfile(payload, stage)
            if file_stamp(payload) != before:
                raise OSError('Payload changed during export')
            commit_snapshot(stage, final)
            stamp = file_stamp(final)
            if not stamp or stamp[3] != before[3]:
                raise OSError('Incomplete file offer')
        finally:
            stage.unlink(missing_ok=True)
        self._account(self.exports, stamp[3])
        offer = _Offer(final, stamp)
        self._offers[key] = offer
        if len(self._offers) > 512:
            self._offers.popitem(last=False)
        pin = _Pin(folder)
        self._pins.add(pin)
        image = QImage(str(final)) if pixels is None else pixels
        return offer, pin, image

    def prepare(self, source, mode, encode_gif):
        source = Path(source)
        version = file_stamp(source)
        if version is None:
            raise FileNotFoundError(source)
        with self._lock:
            effective, fallback, payload, pixels = 'original', None, source, None
            if mode in RECIPES and source.suffix.lower() not in ('.gif', RECIPES[mode][1]):
                try:
                    with Image.open(source) as image:
                        animated = bool(getattr(image, 'is_animated', False))
                    if not animated:
                        derivative = self._derivative(source, version, mode, encode_gif)
                        if derivative is None:
                            fallback = 'conversion_failed'
                        else:
                            payload, pixels = derivative
                            effective = mode
                except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
                    fallback = 'conversion_failed'
            if file_stamp(source) != version:
                return None
            name = source.name if effective == 'original' else source.with_suffix(RECIPES[mode][1]).name
            offer, pin, pixels = self._offer((version, effective), payload, name, pixels)
            if file_stamp(source) != version or file_stamp(offer.path) != offer.stamp:
                return None
            return offer, pin, pixels, version, effective, fallback

    def sweep(self, *, allow_exports, should_yield=lambda: False):
        """Run one finite, interruptible idle slice; return whether more is due.

        Only the maintenance worker advances the cursor. Foreground work can
        update accounting, prepare a derivative, or pin an export while the
        scanner performs file I/O. No directory traversal or deletion holds
        the preparation lock.
        """
        with self._lock:
            if self._sweeping:
                return True
            self._sweeping = True
        try:
            more = self._sweep_root(self.derivatives, should_yield)
            if allow_exports:
                # Do not short circuit: each owned root gets a bounded slice.
                more = self._sweep_root(self.exports, should_yield) or more
            return more
        finally:
            with self._lock:
                self._sweeping = False

    def _claim(self, root, path, stamp, should_yield):
        """Detach one expired object from the reusable namespace.

        This is the only file-operation boundary shared with preparation.
        An export's UUID directory is never recreated. Remove its cached offer
        before releasing the lock so a later sender cannot pin that directory.
        Derivatives have deterministic names: atomically retire the old file
        under a unique temporary name before permitting a replacement.
        """
        if should_yield():
            return _YIELD_RETIREMENT
        with self._lock:
            if should_yield():
                return _YIELD_RETIREMENT
            try:
                current = path.stat(follow_symlinks=False)
                if file_stamp(path, current) != stamp:
                    return None
                age = time() - current.st_mtime
                grace = self._grace if root == self.exports else 60
                over = self._estimate.get(root, 0) > self._budgets[root]
                if not (age > self._ttl or (age > grace and over)):
                    return None
                if root == self.exports:
                    if any(pin.folder == path for pin in list(self._pins)):
                        return None
                    for key, offer in list(self._offers.items()):
                        if offer.path.parent == path:
                            del self._offers[key]
                    return path
                retired = root / ('.' + uuid.uuid4().hex + '.part')
                os.rename(path, retired)
                return retired
            except OSError:
                return None

    def _sweep_root(self, root, should_yield):
        with self._lock:
            if monotonic() < self._next_scan.get(root, 0):
                return False
            scan = self._scans.get(root)
        if should_yield():
            return True
        try:
            if scan is None:
                scan = os.scandir(root)
                with self._lock:
                    self._scans[root] = scan
                    self._scanned_size[root] = self._added_during_scan[root] = 0
            for _ in range(self._scan_batch):
                if should_yield():
                    return True
                entry = self._pending_entries.pop(root, None)
                if entry is None:
                    entry = next(scan, None)
                if entry is None:
                    scan.close()
                    with self._lock:
                        self._scans.pop(root)
                        # Additions during a cursor can conservatively double
                        # count until the next scan, as before.
                        self._estimate[root] = self._scanned_size.pop(root) + self._added_during_scan.pop(root)
                        self._next_scan[root] = monotonic() + 60
                    return False
                path = Path(entry.path)
                if root == self.exports:
                    if not _TOKEN.fullmatch(entry.name):
                        continue
                    # Use fresh Path.stat, not cached Windows DirEntry.stat
                    # (which leaves device/inode zero), including a resumed
                    # entry. Never follow a symlink/junction into another tree.
                    snapshot = path.stat(follow_symlinks=False)
                    if not stat.S_ISDIR(snapshot.st_mode) or getattr(path, 'is_junction', lambda: False)():
                        continue
                    # Never traverse arbitrary directories; at most one owned
                    # file and one staged file are allowed here.
                    with os.scandir(path) as children:
                        files = [next(children, None) for _ in range(3)]
                    if files[2] or any(f and not f.is_file(follow_symlinks=False) for f in files):
                        continue
                    files = [Path(f.path) for f in files if f]
                    size = sum(f.stat(follow_symlinks=False).st_size for f in files)
                else:
                    if not (_DERIVATIVE.fullmatch(entry.name) or _TEMPORARY.fullmatch(entry.name)):
                        continue
                    snapshot = path.stat(follow_symlinks=False)
                    if not stat.S_ISREG(snapshot.st_mode):
                        continue
                    files, size = [path], snapshot.st_size
                stamp = file_stamp(path, snapshot)
                age = time() - snapshot.st_mtime
                grace = self._grace if root == self.exports else 60
                # Most scan entries are live. Only possible evictions need
                # the short guarded revalidation; recheck the exact policy
                # inside _claim before retiring anything.
                may_expire = age > self._ttl or (age > grace and
                    self._estimate.get(root, 0) > self._budgets[root])
                # Do deletion outside the reusable namespace gate.
                # A foreground preparation that began during the scan wins.
                claimed = self._claim(root, path, stamp, should_yield) if may_expire else None
                if claimed is _YIELD_RETIREMENT:
                    # The scanner already consumed an expired entry. Keep
                    # exactly this one until the next idle slice instead of
                    # omitting it from the scan or waiting another minute.
                    self._pending_entries[root] = entry
                    return True
                removed = False
                if claimed is not None:
                    try:
                        if root == self.exports:
                            # No new offer can reference the detached directory.
                            # Refuse a changed directory rather than deleting its
                            # now-unrelated contents.
                            if file_stamp(path) == stamp:
                                for file in files:
                                    file.unlink(missing_ok=True)
                                path.rmdir()
                                removed = True
                        else:
                            claimed.unlink(missing_ok=True)
                            removed = True
                    except OSError:
                        pass  # A receiver/external process may still hold a file.
                with self._lock:
                    if removed:
                        self._estimate[root] = max(0, self._estimate.get(root, 0) - size)
                    else:
                        self._scanned_size[root] += size
            return True
        except OSError:
            if scan is not None:
                scan.close()
            with self._lock:
                self._scans.pop(root, None)
                self._pending_entries.pop(root, None)
                self._next_scan[root] = monotonic() + 60
            return False
