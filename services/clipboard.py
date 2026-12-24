from PySide6.QtGui import QGuiApplication, QImage, QClipboard
from PySide6.QtCore import QObject, QMimeData, QUrl, Signal, Slot, QRunnable, QThreadPool, QTimer, QThread, QCoreApplication, Qt
import os
import re
from collections import OrderedDict
from threading import Lock
from contextlib import nullcontext
from pathlib import Path
import html
import hashlib
import uuid
from dataclasses import dataclass
from math import ceil
from time import monotonic
from PIL import Image
from services.send_format import configured_send_format, send_format
from services.send_payload_cache import (
    EXPORT_GRACE_SECONDS, PayloadCache, commit_snapshot as _commit_snapshot, file_stamp as _file_stamp,
)


_SEND_MARKER = 'application/x-nekori-send-request'


@dataclass(frozen=True)
class ClipboardHandoffPolicy:
    # Only overlapping new payloads wait. Fast incidental format requests
    # are not handoff evidence; a later data request is only a hint, not an
    # acknowledgement from the focused process.
    ignore_reads_before: float = .060
    minimum_hold: float = .140
    maximum_hold: float = .250


class _PreparedImage(tuple):
    def __new__(cls, path, image, stamp, source_stamp=None, *, requested_format='original',
                effective_format='original', fallback_reason=None, export_pin=None):
        value = super().__new__(cls, (path, image))
        value.stamp = stamp
        value.resource_binding = None
        value.source_stamp = source_stamp
        value.requested_format = requested_format
        value.effective_format = effective_format
        value.fallback_reason = fallback_reason
        value.export_pin = export_pin
        value.expected_clipboard_ticket = None
        value.prepublication_target_change = None
        value.publication_refusal = None
        return value

    @property
    def publication_identity(self):
        if self.source_stamp is None or self.stamp is None:
            return None
        path, image = self
        return (self.source_stamp, self.stamp, os.path.splitext(path)[1].lower(),
                image.format(), image.width(), image.height())

    def still_current(self, source):
        return (self.publication_identity is not None
                and _file_stamp(source) == self.source_stamp
                and _file_stamp(self[0]) == self.stamp)


@dataclass
class _Publication:
    token: str
    stamp: tuple | None = None
    ticket: tuple | None = None
    started: float | None = None
    payload_requested: bool = False
    requested_format: str = 'original'
    effective_format: str = 'original'
    fallback_reason: str | None = None
    export_pin: object = None


class _DeliveryMimeData(QMimeData):
    def __init__(self, on_read):
        super().__init__()
        self._on_read = on_read
        self._local_reads = 0

    def inspect_locally(self, reader, *args, **kwargs):
        self._local_reads += 1
        try:
            return reader(*args, **kwargs)
        finally:
            self._local_reads -= 1

    def retrieveData(self, mime_type, preferred_type):
        value = super().retrieveData(mime_type, preferred_type)
        if (not self._local_reads and
                (mime_type in ('text/uri-list', 'application/x-qt-image') or mime_type.startswith('image/'))):
            self._on_read()
        return value


class _PreparedSignals(QObject):
    finished=Signal(str,object,str)


class _PrepareImage(QRunnable):
    def __init__(self,identity,prepare):
        super().__init__();self.identity=identity;self.prepare=prepare;self.signals=_PreparedSignals()

    def run(self):
        try:result,error=self.prepare(),''
        except Exception as exception:result,error=None,str(exception)
        self.signals.finished.emit(self.identity,result,error)

class ClipboardService(QObject):
    def __init__(self, config_service=None, *, handoff_policy=None, clipboard_port=None):
        super().__init__()
        # Explicitly experimental: generic Qt/Win32 does not identify
        # which receiver requested MIME data. Safe publication/ownership
        # checks are independent and remain active in the default path.
        self.handoff_policy = handoff_policy
        # 获取系统的剪切板
        self.clipboard = QGuiApplication.clipboard() if clipboard_port is None else clipboard_port
        self._native_clipboard = clipboard_port is None
        self._retired_pins = OrderedDict()
        self._export_cleanup_after = None
        self.config_service = config_service
        self._revision = 0
        self._publication = None
        self._publishing = None
        self._payload_cache = None
        self._payload_cache_lock = Lock()
        self._handoff_waiter = None
        self._handoff_timer = QTimer(self)
        self._handoff_timer.setSingleShot(True)
        self._handoff_timer.timeout.connect(self._wake_handoff)
        self.clipboard.dataChanged.connect(self._clipboard_changed)
        self._preparations={}
        self._prepare_pool=QThreadPool(self);self._prepare_pool.setMaxThreadCount(1)
        # Cache retirement is independent of the one foreground send worker.
        # A maintenance task has one finite slice and never takes the send FIFO.
        self._maintenance_pool = QThreadPool(self)
        self._maintenance_pool.setMaxThreadCount(1)
        if hasattr(self._maintenance_pool, 'setThreadPriority'):
            self._maintenance_pool.setThreadPriority(QThread.LowPriority)
        self._maintenance_task = None
        self._maintenance_stopping = False
        self._payload_maintenance = QTimer(self)
        self._payload_maintenance.setSingleShot(True)
        self._payload_maintenance.timeout.connect(self._maintain_payload_cache)
        self._payload_maintenance.start(60_000)
        application = QCoreApplication.instance()
        if application is not None:
            application.aboutToQuit.connect(self._stop_payload_maintenance)
        
        # 确定缓存目录
        from services.app_paths import app_data_dir
        self.cache_dir = str(app_data_dir() / "cache" / "gif_output")
        try:
            os.makedirs(self.cache_dir, exist_ok=True)
        except Exception as e:
            print(f"[WARNING] 创建 GIF 转换缓存目录失败: {e}")

    def _get_config_service(self):
        if self.config_service:
            return self.config_service
        try:
            from services.config import ConfigService
            self.config_service = ConfigService()
            return self.config_service
        except Exception:
            return None

    def _clipboard_changed(self):
        self._revision += 1
        if (self._publishing is None and self._publication is not None
                and self._publication.export_pin is not None
                and self._owned_marker() != self._publication.token):
            self._retire_publication(self._publication)
        if self._handoff_waiter is not None:
            self._handoff_timer.start(0)

    def _retire_publication(self, publication):
        pin = publication.export_pin if publication is not None else None
        if pin is not None:
            self._retired_pins[pin.folder] = (pin, monotonic() + EXPORT_GRACE_SECONDS)
            self._retired_pins.move_to_end(pin.folder)
            publication.export_pin = None
        self._expire_retired_pins()

    def _expire_retired_pins(self):
        now = monotonic()
        while self._retired_pins and next(iter(self._retired_pins.values()))[1] <= now:
            self._retired_pins.popitem(last=False)

    def _sequence(self):
        if self._native_clipboard and os.name == 'nt' and QGuiApplication.platformName() == 'windows':
            import ctypes
            return int(ctypes.windll.user32.GetClipboardSequenceNumber())
        return self._revision

    def _owned_marker(self):
        # Never read a foreign native IDataObject to verify ownership: its
        # provider may be blocked or render on demand. Offscreen Qt has no
        # ownership API; the in-process MIME marker is its clipboard evidence.
        if QGuiApplication.platformName() != 'offscreen' and not self.clipboard.ownsClipboard():
            return ''
        mime = self.clipboard.mimeData()
        if not isinstance(mime, _DeliveryMimeData):
            return ''
        marker = bytes(mime.data(_SEND_MARKER))
        for publication in (self._publishing, self._publication):
            if publication is not None and marker == publication.token.encode():
                return publication.token
        return ''

    def delivery_revision(self):
        owner = self._owned_marker() if self._publication or self._publishing else ''
        return self._sequence(), owner

    @staticmethod
    def same_delivery_generation(first, second):
        if first == second:
            return True
        # Windows delayed rendering advances the sequence but not the
        # verified publication. External snapshots have no local token.
        return (isinstance(first, tuple) and isinstance(second, tuple)
                and len(first) == len(second) == 2
                and bool(first[1]) and first[1] == second[1])

    def delivery_matches(self, ticket):
        return self.same_delivery_generation(ticket, self.delivery_revision())

    def publication_ticket(self):
        return self._publication.ticket if self._publication is not None else None

    def begin_delivery_handoff(self, ticket):
        if self.handoff_policy is None:
            return None
        publication = self._publication
        if publication is not None and ticket == publication.ticket:
            prior = publication.started, publication.payload_requested
            publication.payload_requested = False
            publication.started = monotonic()
            return prior
        return None

    def cancel_delivery_handoff(self, ticket, prior):
        publication = self._publication
        if prior is not None and publication is not None and ticket == publication.ticket:
            # A failed re-paste of the same publication must not remove an
            # earlier successful submission's pending handoff.
            publication.started, publication.payload_requested = prior
            self._wake_handoff()

    def _note_payload_read(self, publication):
        # Ignore reads before input, including our own publication/marker
        # checks. This is a rendering observation, never a client ACK.
        if (publication is self._publication and publication.started is not None
                and monotonic() - publication.started >= self.handoff_policy.ignore_reads_before):
            publication.payload_requested = True
            if self._handoff_waiter is not None:
                self._handoff_timer.start(0)

    def _handoff_delay_ms(self, publication):
        if (self.handoff_policy is None or publication is None or publication.started is None
                or publication is not self._publication
                or not self.delivery_matches(publication.ticket)):
            return 0
        policy = self.handoff_policy
        limit = policy.minimum_hold if publication.payload_requested else policy.maximum_hold
        return max(0, ceil((publication.started + limit - monotonic()) * 1000))

    def handoff_successor(self, data, enqueued_at, resume):
        # Classify a queued successor; never imply client acknowledgement.
        if self.handoff_policy is None:
            return 'ready', None
        publication = self._publication
        if (publication is None or publication.started is None
                or not self.delivery_matches(publication.ticket)):
            return 'ready', None
        stamp = getattr(data, 'stamp', None)
        if stamp is not None and stamp == publication.stamp:
            # Each click is still injected, but rereading the clipboard in
            # either order can only obtain the same verified file version.
            return 'reuse', publication.ticket
        if enqueued_at >= publication.started + self.handoff_policy.maximum_hold:
            # A new action outside the overlap window is an explicit request
            # to publish a different payload, not an automatic replay.
            return 'ready', None
        remaining = self._handoff_delay_ms(publication)
        if remaining:
            self._handoff_waiter = publication, resume
            self._handoff_timer.start(remaining)
            return 'waiting', None
        return ('ready', None) if publication.payload_requested else ('unconfirmed', None)

    def _wake_handoff(self):
        if self._handoff_waiter is None:
            return
        publication, resume = self._handoff_waiter
        remaining = self._handoff_delay_ms(publication)
        if remaining:
            self._handoff_timer.start(remaining)
            return
        self._handoff_waiter = None
        QTimer.singleShot(0, self, resume)

    def prepare_image(self, image_path, convert_enabled):
        """File IO/Pillow/QImage only; bool callers retain their old semantics."""
        mode = send_format(convert_enabled, convert_enabled)
        root = Path(self.cache_dir).parent / 'send_payloads_v2'
        with self._payload_cache_lock:
            if self._payload_cache is None or self._payload_cache.exports.parent != root:
                self._payload_cache = PayloadCache(root)
            cache = self._payload_cache
        payload = cache.prepare(image_path, mode, self._convert_static_to_1frame_gif)
        if payload is None:
            return _PreparedImage(str(image_path), QImage(), None, None, requested_format=mode)
        offer, pin, image, source_stamp, effective, fallback = payload
        return _PreparedImage(str(offer.path), image, offer.stamp, source_stamp,
                              requested_format=mode, effective_format=effective,
                              fallback_reason=fallback, export_pin=pin)

    def _exports_may_be_cleaned(self):
        # A new process cannot know which old export Windows still offers
        # without reading somebody else's clipboard. Once we have verified
        # our first replacement, grant inherited exports the normal grace.
        # Short sessions can defer this cleanup; subsequent writes within
        # one session never renew the startup deadline. Derivatives are
        # still swept independently, and no path is inspected on the GUI.
        deadline = self._export_cleanup_after
        return deadline is not None and monotonic() >= deadline

    def _maintenance_should_yield(self):
        # Admission lives on the GUI. Reading whether its pending set is
        # nonempty is sufficient to stop optional work between file entries.
        return self._maintenance_stopping or bool(self._preparations)

    def _maintain_payload_cache(self):
        if self._maintenance_stopping:
            return
        self._expire_retired_pins()
        cache = self._payload_cache
        if cache is None:
            self._payload_maintenance.start(60_000)
            return
        if self._maintenance_task is not None:
            return
        if self._maintenance_should_yield():
            self._payload_maintenance.start(1000)
            return
        allow_exports = self._exports_may_be_cleaned()
        task = _PrepareImage(uuid.uuid4().hex,
            lambda: cache.sweep(allow_exports=allow_exports,
                                should_yield=self._maintenance_should_yield))
        task.signals.finished.connect(self._maintenance_finished, Qt.QueuedConnection)
        self._maintenance_task = task
        self._maintenance_pool.start(task)

    @Slot(str, object, str)
    def _maintenance_finished(self, _identity, more, error):
        self._maintenance_task = None
        if not self._maintenance_stopping:
            # Continue the bounded cursor while idle rather than waiting one
            # minute per eight entries; never build a maintenance backlog.
            self._payload_maintenance.start(250 if more and not error else 60_000)

    @Slot()
    def _stop_payload_maintenance(self):
        self._maintenance_stopping = True
        self._payload_maintenance.stop()

    def prepare_image_async(self,path,completed, *, availability=None):
        config=self._get_config_service()
        mode = configured_send_format(config)
        from services.send_trace import worker_phase
        trace = getattr(availability, 'trace', None)
        def prepare():
            with worker_phase(trace, 'prepare_start', 'prepare_done'):
                if availability is not None and not availability.exists(path, revalidate=True):
                    return None
                data = self.prepare_image(path, mode)
                verify = getattr(type(availability), 'verify_prepared', None)
                return data if not verify or verify(availability, path, data) else None
        self._queue_preparation(prepare, completed)

    def revalidate_prepared_async(self, path, data, completed, *, availability):
        # The clipboard handoff may have waited; verify this resource and its
        # source/output versions off-GUI without re-encoding an existing GIF.
        from services.send_trace import worker_phase
        trace = getattr(availability, 'trace', None)
        def revalidate():
            with worker_phase(trace, 'revalidate_start', 'revalidate_done'):
                return data if availability.verify_prepared(path, data) else None
        self._queue_preparation(revalidate, completed)

    def _queue_preparation(self, prepare, completed):
        identity = uuid.uuid4().hex
        task = _PrepareImage(identity, prepare)
        task.signals.finished.connect(self._prepared, Qt.QueuedConnection)
        self._preparations[identity] = task, completed
        self._prepare_pool.start(task)

    @Slot(str,object,str)
    def _prepared(self,identity,data,error):
        task,completed=self._preparations.pop(identity)
        completed(data,error)

    def publish_prepared(self,data):
        """Clipboard ownership always changes on the GUI thread."""
        if data is None or self._publishing is not None:
            return False
        path, image = data
        if isinstance(data, _PreparedImage):
            data.publication_refusal = None
            if data.source_stamp is None or data.stamp is None:
                return False
        publication = _Publication(
            uuid.uuid4().hex, getattr(data, 'stamp', None),
            requested_format=getattr(data, 'requested_format', 'original'),
            effective_format=getattr(data, 'effective_format', 'original'),
            fallback_reason=getattr(data, 'fallback_reason', None),
            export_pin=getattr(data, 'export_pin', None))
        mime = _DeliveryMimeData(lambda: self._note_payload_read(publication))
        mime.setUrls([QUrl.fromLocalFile(path)])
        mime.setData(_SEND_MARKER, publication.token.encode())
        if not image.isNull():
            mime.setImageData(image)
        self._publishing = publication
        try:
            # QClipboard.setMimeData returns void even when Windows rejects
            # the write. Only the actual owned MIME token counts as copied.
            watch = getattr(data, 'resource_binding', None)
            with (watch[0].publication(watch[1]) if watch else nullcontext(True)) as current:
                if not current:
                    return False
                if isinstance(data, _PreparedImage):
                    # Resource binding is checked by the managed publication
                    # guard. File stamp checks already ran on the preparation
                    # worker and after a delayed handoff, never on this UI thread.
                    target_check = data.prepublication_target_change
                    if callable(target_check) and (reason := target_check()):
                        data.publication_refusal = reason
                        return False
                    expected = data.expected_clipboard_ticket
                    if expected is not None and not self.delivery_matches(expected):
                        data.publication_refusal = 'clipboard_changed'
                        return False
                self.clipboard.setMimeData(mime)
            observed = self.delivery_revision()
            if observed[1] != publication.token:
                return False
            publication.ticket = observed
            self._retire_publication(self._publication)
            self._publication = publication
            if self._export_cleanup_after is None:
                self._export_cleanup_after = monotonic() + EXPORT_GRACE_SECONDS
            return True
        finally:
            self._publishing = None

    def _convert_static_to_1frame_gif(self, image_path, cache_path=None):
        """
        将静态图片（PNG/JPG/WEBP 等）转换为高质量的 1 帧 GIF 格式并缓存。
        妥善处理 RGBA 透明通道：
        - GIF 仅支持 1 位透明索引（全透/不透）
        - 透明度 < 128 的像素设为完全透明，>= 128 保持不透明
        - 使用自适应调色板量化保留图像色彩
        :param image_path: 原始图片绝对路径
        :return: 转换后的 GIF 文件路径；如果转换失败则返回 None
        """
        temporary=None
        try:
            if not os.path.exists(image_path):
                return None

            # 基于文件路径和修改时间生成缓存文件名，避免重复转换
            if cache_path is None:
                mtime = os.path.getmtime(image_path)
                file_key = f"{os.path.abspath(image_path)}_{mtime}"
                cache_filename = hashlib.md5(file_key.encode('utf-8')).hexdigest() + ".gif"
                cache_path = os.path.join(self.cache_dir, cache_filename)

            # 命中有效缓存直接返回
            if os.path.exists(cache_path) and os.path.getsize(cache_path) > 0:
                return cache_path

            # 读取原始图像并进行转换
            with Image.open(image_path) as img:
                # 如果本身是动态图（如 animated WebP 或 多帧 GIF），无需转为静态 1 帧
                if getattr(img, "is_animated", False):
                    return None

                img_rgba = img.convert("RGBA")
                alpha = img_rgba.getchannel('A')

                # 对 RGB 部分做调色板量化（最多 255 色，留 1 个索引给透明色）
                rgb_img = img_rgba.convert('RGB')
                p_img = rgb_img.quantize(colors=255, method=Image.Quantize.MEDIANCUT)

                # 将二值化透明掩码（Alpha < 128 为透明）写入调色板图像的指定透明索引（255）
                # 创建透明掩码: alpha < 128 设为 255 (标记透明)，其余为 0
                mask = Image.eval(alpha, lambda a: 255 if a < 128 else 0)
                p_img.paste(255, mask)

                # 保存为 1 帧 GIF，指定 transparency 索引为 255
                temporary=cache_path+'.'+uuid.uuid4().hex+'.tmp'
                p_img.save(
                    temporary,
                    format="GIF",
                    transparency=255,
                    disposal=2
                )

            _commit_snapshot(temporary, cache_path)
            return cache_path

        except Exception as e:
            print(f"[ERROR] 静态图片转 1 帧 GIF 失败 ({image_path}): {e}")
            return None
        finally:
            if temporary and os.path.exists(temporary):os.remove(temporary)

    @staticmethod
    def advertises_import(mime):
        """No external OLE rendering before drop; inspect format names only."""
        if mime is None:return False
        return any(fmt in {'text/uri-list','text/html','text/plain','application/x-qt-image'}
                   or fmt.startswith('image/') or fmt.startswith('application/x-qt-windows-mime;value="FileContents"')
                   for fmt in mime.formats())

    @staticmethod
    def rendered_image(mime):
        """Snapshot index=0 during Drop/Paste while the native provider is alive.

        FILEDESCRIPTOR metadata is optional/advisory: Chromium can omit the
        size flag. The received QByteArray's size is the actual acceptance bound.
        Only owned bytes and an optional URL snapshot escape this call;
        no filename, MIME object or descriptor is retained by the worker.
        """
        from services.resource_import import ImportBytes,MAX_IMPORT_BYTES
        base='application/x-qt-windows-mime;value="FileContents"'
        formats=set(mime.formats())
        if base not in formats and base+';index=0' not in formats:return None
        descriptor='application/x-qt-windows-mime;value="FileGroupDescriptorW"'
        if descriptor in formats:
            header=mime.data(descriptor)
            if header.size()>4096:return None
            raw=bytes(header)
            if len(raw)>=76:
                if int.from_bytes(raw[:4],'little')!=1:return None
                if int.from_bytes(raw[4:8],'little')&0x40:
                    declared=(int.from_bytes(raw[68:72],'little')<<32)|int.from_bytes(raw[72:76],'little')
                    if declared>MAX_IMPORT_BYTES:return None
        buffer=mime.data(base+';index=0')
        if not 0<buffer.size()<=MAX_IMPORT_BYTES:return None
        data=bytes(buffer)
        valid=(data.startswith((b'\x89PNG\r\n\x1a\n',b'GIF87a',b'GIF89a',b'\xff\xd8\xff',b'BM'))
               or (data.startswith(b'RIFF') and data[8:12]==b'WEBP'))
        if not valid:return None
        fallback=next((u.toString() for u in mime.urls() if u.isValid() and u.scheme() in ('http','https') and u.host()),'')
        return ImportBytes(data,fallback)

    @staticmethod
    def decode_mime_data(mime_data, supported_formats=None, *, rendered=None, rendered_checked=False):
        """Paste and external drops share the same payload recognition."""
        decode = ClipboardService._decode_mime_payload
        if isinstance(mime_data, _DeliveryMimeData):
            return mime_data.inspect_locally(decode, mime_data, supported_formats, rendered, rendered_checked)
        return decode(mime_data, supported_formats, rendered, rendered_checked)

    @staticmethod
    def _decode_mime_payload(mime_data, supported_formats, rendered, rendered_checked):
        if mime_data is None:
            return None, None
        if mime_data.hasUrls():
            files = [url.toLocalFile() for url in mime_data.urls() if url.isLocalFile()]
            # Browser OLE may advertise an expired/unsupported temporary file
            # alongside a valid bitmap or URL. Reject that candidate, not the payload.
            files = [p for p in files if os.path.isdir(p) or
                     (os.path.isfile(p) and (supported_formats is None or p.lower().endswith(supported_formats)))]
            if files:
                return 'file', files
        if not rendered_checked:rendered=ClipboardService.rendered_image(mime_data)
        if rendered is not None:return 'image_bytes',rendered
        if mime_data.hasHtml():
            match = re.search(r'<img[^>]+src=["\']([^"\'>]+)["\']', mime_data.html(), re.IGNORECASE)
            if match:
                url = html.unescape(match.group(1))
                if QUrl(url).scheme() in ('http', 'https'):
                    return 'network_url', url
        if mime_data.hasImage():
            image = mime_data.imageData()
            if hasattr(image, 'toImage'):
                image = image.toImage()
            if isinstance(image, QImage) and not image.isNull():
                return 'image', image
        if mime_data.hasUrls():
            for url in mime_data.urls():
                if url.isValid() and url.scheme() in ('http', 'https'):
                    return 'network_url', url.toString()
        if mime_data.hasText():
            url = QUrl(mime_data.text().strip())
            if url.isValid() and url.scheme() in ('http', 'https') and url.host():
                return 'network_url', url.toString()
        return None, None

    def get_data_from_clipboard(self):
        return self.decode_mime_data(self.clipboard.mimeData())

    @classmethod
    def importable_payload(cls, mime, supported_formats, **snapshot):
        kind, payload = cls.decode_mime_data(mime, supported_formats, **snapshot)
        if kind == 'file':
            paths = [path for path in payload if os.path.isdir(path) or
                     (os.path.isfile(path) and path.lower().endswith(supported_formats))]
            return ('file', paths) if paths else (None, None)
        return kind, payload

    def has_importable_data(self, supported_formats):
        # QWindowsMimeData.hasImage() asks the external OLE provider to convert
        # formats. Native advertisements avoid that work on window activation.
        import sys
        if sys.platform=='win32' and QGuiApplication.platformName()=='windows' and not self.clipboard.ownsClipboard():
            import win32clipboard as native
            key=(native.GetClipboardSequenceNumber(),tuple(supported_formats))
            if getattr(self,'_availability_key',None)==key:return self._availability_value
            images=(2,6,8,17)+tuple(native.RegisterClipboardFormat(name) for name in ('PNG','image/png','image/jpeg','GIF','JFIF'))
            if any(native.IsClipboardFormatAvailable(fmt) for fmt in images):value=True
            else:
                advertised={'urls':native.IsClipboardFormatAvailable(15),
                    'html':native.IsClipboardFormatAvailable(native.RegisterClipboardFormat('HTML Format')),
                    'text':native.IsClipboardFormatAvailable(13) or native.IsClipboardFormatAvailable(1)}
                value=self._has_importable_mime(supported_formats,advertised)
            self._availability_key=key;self._availability_value=value
            return value
        return self._has_importable_mime(supported_formats)

    def _has_importable_mime(self,supported_formats,advertised=None):
        # Availability is a cheap advertisement check. Retrieving imageData
        # here asks an external OLE provider to render its payload on every
        # clipboard notification, before the user has chosen to import it.
        mime = self.clipboard.mimeData()
        if isinstance(mime, _DeliveryMimeData):
            return mime.inspect_locally(self._inspect_mime_availability, mime, supported_formats, advertised)
        return self._inspect_mime_availability(mime, supported_formats, advertised)

    @staticmethod
    def _inspect_mime_availability(mime, supported_formats, advertised):
        if mime is None:return False
        if advertised is None and mime.hasImage():return True
        if (mime.hasUrls() if advertised is None else advertised['urls']):
            for url in mime.urls():
                if url.isLocalFile():
                    path=url.toLocalFile()
                    if os.path.isdir(path) or (os.path.isfile(path) and path.lower().endswith(supported_formats)):return True
                elif url.isValid() and url.scheme() in ('http','https') and url.host():return True
        if (mime.hasHtml() if advertised is None else advertised['html']):
            match=re.search(r'<img[^>]+src=["\']([^"\'>]+)["\']',mime.html(),re.IGNORECASE)
            if match:
                url=QUrl(html.unescape(match.group(1)))
                if url.isValid() and url.scheme() in ('http','https') and url.host():return True
        if (mime.hasText() if advertised is None else advertised['text']):
            text=mime.text().strip()
            url=QUrl(text)
            return bool(url.isValid() and url.scheme() in ('http','https') and url.host())
        return False

    def copy_image_to_clipboard(self, image_path):
        """Compatibility entry point; use the same preparation and ownership contract."""
        try:
            data = self.prepare_image(image_path, configured_send_format(self._get_config_service()))
            return self.publish_prepared(data)
        except (OSError, ValueError):
            return False
