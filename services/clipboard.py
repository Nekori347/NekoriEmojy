from PySide6.QtGui import QGuiApplication, QImage, QClipboard
from PySide6.QtCore import QObject, QMimeData, QUrl, Signal, Slot, QRunnable, QThreadPool, QTimer, Qt
import os
import re
import shutil
from contextlib import nullcontext
from pathlib import Path
import html
import hashlib
import uuid
from dataclasses import dataclass
from math import ceil
from time import monotonic, time
from PIL import Image


_SEND_MARKER = 'application/x-nekori-send-request'


@dataclass(frozen=True)
class ClipboardHandoffPolicy:
    # Only overlapping new payloads wait. Fast incidental format requests
    # are not handoff evidence; a later data request is only a hint, not an
    # acknowledgement from the focused process.
    ignore_reads_before: float = .060
    minimum_hold: float = .140
    maximum_hold: float = .250


def _file_stamp(path):
    try:
        f = os.stat(path)
        return (os.path.normcase(os.path.abspath(path)), f.st_dev, f.st_ino,
                f.st_size, f.st_mtime_ns)
    except OSError:
        return None


def _commit_snapshot(stage, destination):
    # Keep the first complete file and its identity; another sender can be
    # offering that exact path. Any hard link here is to our private staged
    # copy and never to the managed library file.
    try:
        if os.name == 'nt':
            os.rename(stage, destination)
        else:
            os.link(stage, destination)
    except FileExistsError:
        pass


class _PreparedImage(tuple):
    def __new__(cls, path, image, stamp, source_stamp=None):
        value = super().__new__(cls, (path, image))
        value.stamp = stamp
        value.resource_binding = None
        value.source_stamp = source_stamp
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
    def __init__(self, config_service=None, *, handoff_policy=None):
        super().__init__()
        # Explicitly experimental: generic Qt/Win32 does not identify
        # which receiver requested MIME data. Safe publication/ownership
        # checks are independent and remain active in the default path.
        self.handoff_policy = handoff_policy
        # 获取系统的剪切板
        self.clipboard = QGuiApplication.clipboard()
        self.config_service = config_service
        self._revision = 0
        self._publication = None
        self._publishing = None
        self._snapshot_scan = None
        self._next_snapshot_prune = 0.0
        self._handoff_waiter = None
        self._handoff_timer = QTimer(self)
        self._handoff_timer.setSingleShot(True)
        self._handoff_timer.timeout.connect(self._wake_handoff)
        self.clipboard.dataChanged.connect(self._clipboard_changed)
        self._preparations={}
        self._prepare_pool=QThreadPool(self);self._prepare_pool.setMaxThreadCount(1)
        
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
        if self._handoff_waiter is not None:
            self._handoff_timer.start(0)

    def _sequence(self):
        if os.name == 'nt' and QGuiApplication.platformName() == 'windows':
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

    def prepare_image(self,image_path,convert_enabled):
        """Only file IO, Pillow and reentrant QImage; safe on the worker."""
        source_before = _file_stamp(image_path)
        if source_before is None:
            raise FileNotFoundError(image_path)
        key = hashlib.sha256(repr(source_before).encode('utf-8', 'surrogatepass')).hexdigest()
        cache_root = Path(self.cache_dir).parent / 'send_files'
        folder = cache_root / key
        folder.mkdir(parents=True, exist_ok=True)
        snapshot = folder / Path(image_path).name
        if not snapshot.exists():
            stage = folder / ('.' + uuid.uuid4().hex + '.part')
            try:
                shutil.copyfile(image_path, stage)
                if _file_stamp(image_path) != source_before:
                    # Do not cache a partial or newer read under this version.
                    return _PreparedImage(str(snapshot), QImage(), None, None)
                _commit_snapshot(stage, snapshot)
            finally:
                stage.unlink(missing_ok=True)
        os.utime(folder, None)
        self._prune_snapshots(cache_root, folder)
        final_path=str(snapshot)
        if convert_enabled and os.path.splitext(image_path)[1].lower()!='.gif':
            converted=self._convert_static_to_1frame_gif(
                str(snapshot), str(snapshot.with_suffix('.gif')))
            if converted and os.path.isfile(converted):final_path=converted
        before = _file_stamp(final_path)
        image = QImage(final_path)
        return _PreparedImage(final_path, image,
                              before if before == _file_stamp(final_path) else None,
                              source_before if source_before == _file_stamp(image_path) else None)

    def _prune_snapshots(self, root, preparing):
        # Worker only. Wait for a successful publication in this process so
        # opening the app cannot invalidate an outstanding clipboard file.
        publication = self._publication
        if not publication or not publication.stamp or monotonic() < self._next_snapshot_prune:
            return
        protected = {preparing, Path(publication.stamp[0]).parent}
        cutoff = time() - 7 * 86400
        try:
            if self._snapshot_scan is None:
                self._snapshot_scan = os.scandir(root)
            # Bound maintenance per send, not proportional to the whole gallery.
            for _ in range(8):
                entry = next(self._snapshot_scan, None)
                if entry is None:
                    self._snapshot_scan.close()
                    self._snapshot_scan = None
                    self._next_snapshot_prune = monotonic() + 3600
                    break
                child = Path(entry.path)
                if (child not in protected and re.fullmatch('[0-9a-f]{64}', entry.name)
                        and entry.is_dir(follow_symlinks=False)
                        and child.resolve().parent == root.resolve() and entry.stat().st_mtime < cutoff):
                    shutil.rmtree(child, ignore_errors=True)
        except OSError:
            pass  # cache maintenance cannot fail a send

    def prepare_image_async(self,path,completed, *, availability=None):
        config=self._get_config_service()
        convert=config.get('convert_static_to_gif',True) if config else True
        def prepare():
            if availability is not None and not availability.exists(path, revalidate=True):
                return None
            data = self.prepare_image(path, convert)
            verify = getattr(type(availability), 'verify_prepared', None)
            return data if not verify or verify(availability, path, data) else None
        self._queue_preparation(prepare, completed)

    def revalidate_prepared_async(self, path, data, completed, *, availability):
        # The clipboard handoff may have waited; verify this resource and its
        # source/output versions off-GUI without re-encoding an existing GIF.
        self._queue_preparation(
            lambda: data if availability.verify_prepared(path, data) else None, completed)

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
        publication = _Publication(uuid.uuid4().hex, getattr(data, 'stamp', None))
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
                self.clipboard.setMimeData(mime)
            observed = self.delivery_revision()
            if observed[1] != publication.token:
                return False
            publication.ticket = observed
            self._publication = publication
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
        """
        将本地图片复制到系统剪切板（以文件和图像双重形式，确保聊天软件能识别表情并自适应气泡大小）
        - 若已是 GIF 格式，直接按原文件复制
        - 若是 PNG/JPG/WEBP 等静态图且开启了设置，则转为 1 帧 GIF 路径放入剪贴板
        - 发生任何异常时自动回退至原图路径，确保复制操作绝对可靠
        :param image_path: 图片绝对路径
        :return: bool 是否复制成功
        """
        try:
            mime_data = QMimeData()
            final_path = image_path

            # 检查用户是否开启了“静态图转 GIF”设置（默认开启）
            cfg = self._get_config_service()
            convert_enabled = cfg.get("convert_static_to_gif", True) if cfg else True

            _, ext = os.path.splitext(image_path)
            is_gif = ext.lower() == '.gif'

            # 仅在非 GIF 且开关开启时执行转 1 帧 GIF
            if convert_enabled and not is_gif:
                converted_gif = self._convert_static_to_1frame_gif(image_path)
                if converted_gif and os.path.exists(converted_gif):
                    final_path = converted_gif

            # 1. 放入文件路径 (这是支持表情发送的关键，微信QQ等会优先读取路径按表情或图片发送)
            mime_data.setUrls([QUrl.fromLocalFile(final_path)])
            
            # 2. 放入图像数据 (这是兜底，某些只支持接收位图的场景)
            image = QImage(final_path if os.path.exists(final_path) else image_path)
            if not image.isNull():
                mime_data.setImageData(image)
                
            self.clipboard.setMimeData(mime_data)
            return True
        except Exception as e:
            print(f"复制图片到剪切板失败: {e}")
            # 最终兜底尝试复制原图路径
            try:
                fallback_mime = QMimeData()
                fallback_mime.setUrls([QUrl.fromLocalFile(image_path)])
                img = QImage(image_path)
                if not img.isNull():
                    fallback_mime.setImageData(img)
                self.clipboard.setMimeData(fallback_mime)
                return True
            except Exception as fallback_err:
                print(f"剪贴板兜底回退复制失败: {fallback_err}")
        return False
