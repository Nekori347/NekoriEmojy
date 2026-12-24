import os
from threading import BoundedSemaphore

from PySide6.QtWidgets import QLabel, QApplication, QMenu
from PySide6.QtGui import QCursor, QDrag, QPixmap, QImageReader, QPixmapCache
from PySide6.QtCore import Qt, Signal, QPoint, QSize, QObject, QRunnable, QThreadPool, QEvent
from fluent_ui.components.controls import TransparentToolButton
from fluent_ui.icons import Icon as FluentIcon

from fluent_ui import visual


class _ThumbnailLoadSignals(QObject):
    finished = Signal(str, object, int, int)


# Disk persistence is opportunistic; cold paint must not wait for PNG encoding
# and a stalled drive must not build an unbounded queue of decoded QImages.
_thumbnail_write_pool = QThreadPool()
_thumbnail_write_pool.setMaxThreadCount(1)
_thumbnail_write_slots = BoundedSemaphore(8)


class _ThumbnailWriteTask(QRunnable):
    def __init__(self, path, image):
        super().__init__()
        self.path, self.image = path, image

    def run(self):
        import tempfile
        temporary = None
        try:
            if os.path.isfile(self.path):
                return
            fd, temporary = tempfile.mkstemp(suffix='.tmp', dir=os.path.dirname(self.path))
            os.close(fd)
            if self.image.save(temporary, 'PNG'):
                os.replace(temporary, self.path)
        except OSError:
            pass  # Atomic disk cache is optional, not a render failure.
        finally:
            if temporary is not None:
                try:
                    os.unlink(temporary)
                except OSError:
                    pass
            _thumbnail_write_slots.release()


def thumbnail_source_stamp(path):
    """Opaque file version. Read on the QuickPanel query/decode lanes, not Qt."""
    import stat
    try:
        current = os.stat(path)
        if stat.S_ISREG(current.st_mode):
            return (current.st_mtime_ns, current.st_size, current.st_ctime_ns, current.st_ino)
    except OSError:
        pass
    return None


class _ThumbnailLoadTask(QRunnable):
    """在线程池中解码缩略图，只传递 QImage，不在线程中创建 QPixmap。"""

    def __init__(self, image_path, target_size, request_id, frame=0, cache_file=None, crop=None, source_stamp=None):
        super().__init__()
        self.image_path = image_path
        self.target_size = target_size
        self.request_id = request_id
        self.frame = int(frame or 0)
        self.crop = crop
        self.cache_file = cache_file
        self.source_stamp = source_stamp
        self.used_disk_cache = False
        self._cancelled = False
        self.signals = _ThumbnailLoadSignals()

    def _matches_source(self):
        if self.source_stamp is None:
            return True
        current = thumbnail_source_stamp(self.image_path)
        return current is not None and current[:len(self.source_stamp)] == self.source_stamp

    def run(self):
        image = None
        try:
            if self._cancelled:
                return

            if not self._matches_source():
                self._emit_finished(self.image_path, None, self.request_id, self.target_size)
                return
            if self.cache_file and os.path.isfile(self.cache_file):
                cached = QImageReader(self.cache_file).read()
                if not cached.isNull():
                    self.used_disk_cache = True
                    self._emit_finished(self.image_path, cached, self.request_id, self.target_size)
                    return
            if self.frame or self.crop:
                # A requested frame goes through the shared frame decoder:
                # QImageReader cannot step GIF frames here, so asking it for a
                # frame silently produced frame 0 every time.
                from services.image_frames import frame_at
                loaded = frame_at(self.image_path, self.frame)
                from services.image_frames import crop_image
                loaded = crop_image(loaded,self.crop)
                if loaded is not None and not loaded.isNull():
                    loaded = loaded.scaled(self.target_size, self.target_size,
                                           Qt.KeepAspectRatio, Qt.SmoothTransformation)
            else:
                reader = QImageReader(self.image_path)
                original_size = reader.size()

                if original_size.isValid():
                    original_size.scale(
                        self.target_size,
                        self.target_size,
                        Qt.KeepAspectRatio
                    )
                    reader.setScaledSize(original_size)

                loaded = reader.read()
            if self._cancelled:
                return
            if loaded and not loaded.isNull() and self._matches_source():
                image = loaded
        except Exception as e:
            print(
                f"[Error] Async thumbnail failed: "
                f"{self.image_path}, error: {e}"
            )

        if self._cancelled:
            return

        # The card can be gone by the time a decode finishes (shutdown, or a
        # category switch that dropped it), which deletes the signals object.
        self._emit_finished(
            self.image_path,
            image,
            self.request_id,
            self.target_size
        )
        if image is not None and self.cache_file and _thumbnail_write_slots.acquire(blocking=False):
            try:
                _thumbnail_write_pool.start(_ThumbnailWriteTask(self.cache_file, image))
            except RuntimeError:
                _thumbnail_write_slots.release()

    def _emit_finished(self, *args):
        """Emit unless the receiving card already went away.

        A decode can outlive its card (shutdown, or a category switch that
        dropped it), and the signals object dies with the card.
        """
        try:
            self.signals.finished.emit(*args)
        except RuntimeError:
            pass


class ThumbnailCache:
    _instance = None
    _initialized = False

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __init__(self):
        if not self._initialized:
            self._normal_limit_kb = 128 * 1024  # Bounded resource cache, independent of cards.

            QPixmapCache.setCacheLimit(self._normal_limit_kb)

            self._initialized = True

    _library_identity = None
    _library_identity_source = None

    @classmethod
    def library_identity(cls):
        """Library root used in cache keys, resolved once per library.

        Resolving the path (a filesystem syscall) and re-reading the config on
        every key made each lookup cost more than the decode it exists to
        avoid, and produced unstable keys while the config was still unset.
        Kept as an explicit cache invalidated by the configured source instead.
        """
        from services.app_paths import selected_library
        from fluent_ui import visual
        config = visual.theme.config
        try:
            source = os.environ.get('NEKORI_LIBRARY') or (
                config.get('library_path') if config is not None else '') or ''
        except Exception:
            source = ''
        if cls._library_identity is None or source != cls._library_identity_source:
            cls._library_identity_source = source
            try:
                cls._library_identity = os.path.normcase(str(selected_library(config)))
            except Exception:
                cls._library_identity = ''
        return cls._library_identity

    @classmethod
    def cache_key(cls, image_path, target_size, frame=0, crop=None, library_id=None):
        """Identity of one cached thumbnail.

        The library root is part of the key so switching libraries without
        restarting cannot hit another library's file under the same path.
        """
        return (f"{cls.library_identity() if library_id is None else library_id}|{image_path}"
                f"|{target_size}x{target_size}|{int(frame or 0)}" + (f"|crop={tuple(crop)}" if crop else ""))

_thumbnail_pool = QThreadPool()
# 缩略图解码通常受磁盘和图片解码器限制；降低并发可减少快速滚动时
# 同时存在的 QImage 峰值，避免线程池积压造成内存突增。
_thumbnail_pool.setMaxThreadCount(2)


class EmojiCard(QLabel):
    """
    Fluent风格的图片组件，用于在网格中展示缩略图并支持点击事件和拖拽排序
    """
    clicked = Signal(str, Qt.KeyboardModifiers)  # 点击信号，传递图片路径和键盘修饰键状态
    activated = Signal(str)  # A deliberate keyboard action.
    pointer_held_changed = Signal(bool)
    double_clicked = Signal(str, Qt.KeyboardModifiers)
    delete_requested = Signal(object, str) # 请求删除的信号: (Widget实例, 路径)
    selection_changed = Signal(str, bool)  # 选中状态改变信号: (路径, 是否选中)

    hover_started = Signal(str) # 悬停进入
    hover_ended = Signal()      # 悬停离开
    drag_started = Signal()
    drag_finished = Signal()
    recycle_requested = Signal(object)

    def __init__(self, image_path, size=120, parent=None, load_image=True, frame=0, availability=None, status=None, crop=None, library_id=None, animated=None):
        super().__init__(parent)
        self.image_path = image_path
        self.setFocusPolicy(Qt.StrongFocus)
        self._drag_start_pos = None
        self._pressed_resource = None
        self._pointer_trace = None
        self._releasing_trace = None
        self._trace_source = None
        self._pressed_modifiers = Qt.NoModifier
        self._double_press = False
        self._is_dragging = False
        self.current_size = size
        self.frame = int(frame or 0)
        self.crop = crop
        self.thumbnail_library_id = library_id
        self._versioned_thumbnail = False
        self._thumbnail_source_stamp = None
        self._animated = animated is True
        # Set by the gallery: returns every path that should travel with one drag.
        self.drag_payload_provider = None
        self.drag_sources_provider = None
        self.drag_identity_provider = None
        self.drag_usage_provider = None
        self._loaded_size = 0  # 记录当前实际加载的图片尺寸
        self._is_loaded = False
        self._is_loading = False
        self._loading_size = 0
        self._load_request_id = 0
        self._load_task = None

        # 入场动画资源。动画结束后会移除 opacity effect，避免长期增加绘制开销。

        self.is_selectable = False
        self.is_selected = False
        self._hovered = False

        self.setFixedSize(self.current_size, self.current_size)
        self.setCursor(QCursor(Qt.PointingHandCursor))
        self.setContextMenuPolicy(Qt.CustomContextMenu)

        self.setAlignment(Qt.AlignCenter)

        self.setObjectName("EmojiCard")
        from fluent_ui import visual
        visual.theme.changed.connect(self.update_style)
        visual.theme.accent_changed.connect(self.update)
        import os
        exists = status!='missing' if status is not None else availability.exists(image_path) if availability is not None else os.path.isfile(image_path)
        self.setProperty("state", "normal" if exists else "missing")
        from services.i18n import t, bind_text
        # No tooltip on a healthy card: the hover preview already carries the
        # file identity, and a full path tooltip on top of it was pure noise.
        # A missing file still needs to say so, without repeating the path.
        if not exists:
            bind_text(self, t('表情文件缺失'), 'setToolTip')
        self.update_style()
        self.update_size(self.current_size, load_image=load_image)

    def set_selectable(self, selectable):
        self.is_selectable = selectable
        if not selectable:
            self.set_selected(False)

    def set_selected(self, selected):
        if self.is_selected == selected:
            return
        self.is_selected = selected
        self.update_style()
        self.selection_changed.emit(self.image_path, selected)

    def update_style(self):
        if not self.styleSheet():
            self.setStyleSheet('QLabel#EmojiCard {background:transparent;border:none;}')
        self.update()

    def paintEvent(self, event):
        from PySide6.QtGui import QPainter, QPainterPath, QPen, QColor
        from PySide6.QtCore import QRectF, QPointF
        from fluent_ui import visual
        p=QPainter(self);p.setRenderHint(QPainter.Antialiasing);p.setRenderHint(QPainter.SmoothPixmapTransform)
        c=visual.colors();r=QRectF(self.rect()).adjusted(.5,.5,-.5,-.5)
        p.setPen(Qt.NoPen);p.setBrush(QColor(c['surface_alt']))
        p.drawRoundedRect(r,10,10)
        image=r.adjusted(2,2,-2,-2)
        movie=self.movie();pix=movie.currentPixmap() if movie else self.pixmap()
        if pix is not None and not pix.isNull():
            clip=QPainterPath();clip.addRoundedRect(image,6,6);p.save();p.setClipPath(clip)
            size=pix.size().toSizeF();size.scale(image.size(),Qt.KeepAspectRatio)
            target=QRectF(0,0,size.width(),size.height());target.moveCenter(image.center())
            p.drawPixmap(target,pix,QRectF(pix.rect()));p.restore()
        if self.property('state')=='missing':
            p.setPen(QPen(QColor(c['muted']),1))
            q=image.adjusted(18,18,-18,-28)
            p.drawLine(q.topLeft(),q.bottomRight());p.drawLine(q.topRight(),q.bottomLeft())
            p.setFont(visual.font('data'));p.drawText(image,Qt.AlignBottom|Qt.AlignHCenter,'MISSING')
        config=visual.theme.config
        if self._animated and self.property('state')!='missing':
            get = config.get if config is not None else lambda _key, default: default
            visual.paint_thumbnail_animation_badge(p, QRectF(self.rect()), get, self._hovered)
        if self.is_selected or self._hovered:
            p.setBrush(Qt.NoBrush);p.setPen(QPen(QColor(c['accent']),2 if self._hovered else 1.5))
            selection=r.adjusted(1,1,-1,-1)
            p.drawRoundedRect(selection,9,9)
            if self.is_selected:
                p.setPen(QPen(QColor(c['accent']),2))
                p.drawLine(QPointF(selection.left()+selection.width()*.22,selection.top()+4),
                           QPointF(selection.right()-selection.width()*.22,selection.top()+4))

    def needs_reload(self, target_size):
        target_img_size = max(10, target_size - 8)
        if self._is_loading and self._loading_size == target_img_size:
            return False
        return not self._is_loaded or self._loaded_size != target_size

    def set_representative(self, frame, crop, *, load_image=True):
        """Replace the pair once; obsolete async results keep their old identity."""
        frame = max(0, int(frame or 0))
        crop = tuple(crop) if crop is not None else None
        if (self.frame, self.crop) == (frame, crop):
            return False
        self.clear_resources()
        self.frame, self.crop = frame, crop
        if load_image:
            self.update_size(self.current_size, load_image=True)
        return True

    def set_thumbnail_source_stamp(self, stamp):
        if self._versioned_thumbnail and self._thumbnail_source_stamp == stamp:
            return False
        self._versioned_thumbnail = True
        self._thumbnail_source_stamp = stamp
        self.clear_resources()
        return True

    def _cancel_thumbnail_task(self):
        task = self._load_task
        self._load_task = None
        if task is not None:
            task._cancelled = True

    def clear_resources(self):
        """释放图片引用，但保留卡片控件和占位外观。"""
        self._cancel_thumbnail_task()
        self._load_request_id += 1
        self._is_loading = False
        self._loading_size = 0
        self.clear()
        self._is_loaded = False
        self._loaded_size = 0
        self.setText("⋯")

    def _cache_key(self, target_img_size):
        # One key format for the whole app: the card and the shared cache must
        # agree, and the key carries the library identity.
        key = ThumbnailCache.cache_key(self.image_path, target_img_size, self.frame, self.crop, self.thumbnail_library_id)
        return f'{key}|source={self._thumbnail_source_stamp}' if self._versioned_thumbnail else key

    def _on_thumbnail_loaded(
        self, image_path, image, request_id, target_size
    ):
        if (
            request_id != self._load_request_id
            or image_path != self.image_path
            or target_size != max(10, self.current_size - 8)
        ):
            return

        self._load_task = None
        self._is_loading = False
        self._loading_size = 0
        if image is None or image.isNull():
            self._is_loaded = False
            self._loaded_size = 0
            present = (self._thumbnail_source_stamp is not None if self._versioned_thumbnail
                       else os.path.isfile(self.image_path))
            self.setText(" " if present else "?")
            return

        pixmap = QPixmap.fromImage(image)
        if pixmap.isNull():
            self._is_loaded = False
            self._loaded_size = 0
            self.setText(" ")
            return

        target_img_size = max(10, self.current_size - 8)
        QPixmapCache.insert(self._cache_key(target_img_size), pixmap)
        self.setText("")
        self.setPixmap(pixmap.scaled(target_img_size, target_img_size, Qt.KeepAspectRatio, Qt.SmoothTransformation))
        self._is_loaded = True
        self._loaded_size = self.current_size

    def _load_thumbnail_async(self, target_size):
        if self._versioned_thumbnail and self._thumbnail_source_stamp is None:
            return
        if self._is_loading and self._loading_size == target_size:
            return

        cache_key = self._cache_key(target_size)
        cached = QPixmap()
        if QPixmapCache.find(cache_key, cached):
            self.setText("")
            self.setPixmap(cached.scaled(target_size, target_size, Qt.KeepAspectRatio, Qt.SmoothTransformation))
            self._is_loaded = True
            self._loaded_size = self.current_size
            return

        self._cancel_thumbnail_task()
        self._load_request_id += 1
        request_id = self._load_request_id
        self._is_loading = True
        self._loading_size = target_size

        task = _ThumbnailLoadTask(
            self.image_path,
            target_size,
            request_id,
            self.frame,
            crop=self.crop,
            source_stamp=self._thumbnail_source_stamp,
        )
        task.signals.finished.connect(self._on_thumbnail_loaded)
        self._load_task = task
        _thumbnail_pool.start(task)

    def update_size(self, new_size, load_image=True):
        target_img_size = max(10, new_size - 8)
        if (
            load_image
            and self._is_loading
            and self._loading_size == target_img_size
            and self.current_size == new_size
        ):
            return

        self.current_size = new_size
        self.setFixedSize(new_size, new_size)

        if not load_image:
            # 尺寸调整期间保留旧 pixmap，避免先清空造成闪烁；
            # 但新建卡片没有旧图时显示稳定的占位符。
            self._cancel_thumbnail_task()
            self._load_request_id += 1
            self._is_loading = False
            self._loading_size = 0
            if not self._is_loaded:
                pixmap = self.pixmap()
                if pixmap is None or pixmap.isNull():
                    self.setText("⋯")
            return

        target_img_size = max(10, new_size - 8)
        self._is_loaded = False
        self._loaded_size = 0
        self.setText("⋯")
        self._load_thumbnail_async(target_img_size)

    def closeEvent(self, event):
        """卡片销毁前取消异步任务并释放仍由 QLabel 持有的缩略图。"""
        self.cancel_pointer_press()
        self._cancel_thumbnail_task()
        self._load_request_id += 1
        self.clear()
        super().closeEvent(event)

    def interaction_identity(self):
        entry = getattr(self, 'content_entry', None) or {}
        return (getattr(self, 'entry_index', None), getattr(self, 'entry_id', None),
                self.image_path, entry.get('_parent'))

    def cancel_pointer_press(self, reason='gesture_cancelled'):
        """Retire an uncommitted click without interrupting a native drag."""
        trace, self._pointer_trace = self._pointer_trace, None
        if trace is not None:
            trace.finish('cancelled', reason)
        held = self._pressed_resource is not None
        self._pressed_resource = None
        self._pressed_binding = None
        self._pressed_pointer_target = None
        self._drag_start_pos = None
        self._pressed_modifiers = Qt.NoModifier
        self._double_press = False
        if held:
            self.pointer_held_changed.emit(False)

    def _press_current(self):
        if self._pressed_resource is None or self._pressed_resource != self.interaction_identity():
            return False
        binding = getattr(self, '_pressed_binding', None)
        return binding is None or binding[0].unchanged(binding[1])

    def _begin_pointer_press(self, event, *, double=False):
        if self._is_dragging:
            return
        if self._trace_source is not None:
            from services.send_trace import SendTrace
            if self._pointer_trace is not None:
                self._pointer_trace.finish('cancelled', 'superseded')
            self._pointer_trace = SendTrace(self._trace_source)
            self._pointer_trace.mark('press')
        self._drag_start_pos = event.position().toPoint()
        self._pressed_resource = self.interaction_identity()
        index, resource_id = self._pressed_resource[:2]
        watch = getattr(type(index), 'watch_resource_binding', None)
        binding = watch(index, resource_id) if callable(watch) and resource_id else None
        self._pressed_binding = (binding, binding.state) if binding is not None else None
        self._pressed_modifiers = event.modifiers()
        self._double_press = double
        top = self.window()
        service = getattr(top, 'send_target_service', None)
        from services.send_intent import SendIntent, configured_intent
        config = getattr(top, 'config', None)
        intent = configured_intent(config) if config is not None else None
        if intent is SendIntent.QUICK_SEND:
            capture = getattr(service, 'capture_quick_gesture', None)
            self._pressed_pointer_target = capture(int(top.winId())) if callable(capture) else None
        else:
            self._pressed_pointer_target = None
        self.pointer_held_changed.emit(True)

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self._begin_pointer_press(event)
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        # Native OLE pumps Qt events. Further moves still carry LeftButton,
        # but belong to the drag already in progress, not another press.
        if self._is_dragging:
            event.accept()
            return
        if not (event.buttons() & Qt.LeftButton) or self._drag_start_pos is None:
            return super().mouseMoveEvent(event)

        if not self._press_current():
            self.cancel_pointer_press('resource_changed')
            return super().mouseMoveEvent(event)
        if (event.position().toPoint() - self._drag_start_pos).manhattanLength() <= QApplication.startDragDistance():
            return super().mouseMoveEvent(event)

        self.cancel_pointer_press('drag_started')
        self._is_dragging = True
        payload = [self.image_path]
        if self.drag_payload_provider is not None:
            resolved = self.drag_payload_provider(self.image_path)
            if resolved is None:
                self._is_dragging = False
                return  # The gesture was consumed, never reinterpret it as a click.
            payload = list(resolved)

        snapshot = self.drag_identity_provider(payload) if self.drag_identity_provider else None
        if self.drag_identity_provider and snapshot is None:
            self._is_dragging = False
            return
        complete_usage = (self.drag_usage_provider(payload, snapshot)
                          if self.drag_usage_provider is not None else None)
        if self.drag_usage_provider is not None and complete_usage is None:
            self._is_dragging = False
            return
        from services.external_drag import ResourceDragMimeData, execute_resource_drag
        drag = QDrag(self)
        mime_data = ResourceDragMimeData(payload, validate_sources=(
            complete_usage.is_current if complete_usage is not None else None))
        if self.drag_sources_provider is not None:
            import json
            from fluent_ui.components.drop_contract import RESOURCE_SOURCES_MIME
            mime_data.setData(RESOURCE_SOURCES_MIME, json.dumps(self.drag_sources_provider(payload)).encode('utf-8'))
        drag.setMimeData(mime_data)

        pixmap = self.grab()
        drag.setPixmap(pixmap.scaled(60, 60, Qt.KeepAspectRatio, Qt.SmoothTransformation))
        drag.setHotSpot(QPoint(30, 30))

        from fluent_ui.components.drop_contract import begin_drag,finish_drag
        if not begin_drag(self,mime_data):
            self._is_dragging=False;self._drag_start_pos=None;drag.deleteLater()
            return

        self.setCursor(QCursor(Qt.ClosedHandCursor))
        recycled = False
        try:
            self.drag_started.emit()
            # MOVE remains available to our internal placement contract. Shell
            # receives disposable files, regardless of the reported action.
            if snapshot is not None or complete_usage is not None:
                recycled = execute_resource_drag(drag)
            else:
                drag.exec(Qt.CopyAction | Qt.MoveAction, Qt.CopyAction)
        finally:
            self._is_dragging = False
            self._drag_start_pos = None
            finish_drag(mime_data)
            from shiboken6 import isValid
            if isValid(self):
                self.setCursor(QCursor(Qt.PointingHandCursor))
                self.drag_finished.emit()
            if isValid(drag):drag.deleteLater()
        if recycled and snapshot is not None and isValid(self):
            self.recycle_requested.emit(snapshot)
        elif complete_usage is not None and mime_data.external_usage_accepted:
            complete_usage()
        if mime_data.error and isValid(self):
            from fluent_ui.components import dialogs
            from services.i18n import t
            dialogs.message(self.window(), t('无法拖出表情'),
                            t('准备外部拖放文件失败，图库原件未改动。'), code='DROP')

    def pointer_send_target(self):
        return getattr(self, '_releasing_pointer_target', None)

    def pointer_send_binding(self):
        return getattr(self, '_releasing_binding', None)

    def take_pointer_send_trace(self):
        trace, self._releasing_trace = self._releasing_trace, None
        return trace

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.LeftButton:
            target = self._pressed_resource
            valid = (not self._is_dragging and self._press_current()
                     and self.rect().contains(event.position().toPoint()))
            # Releasing Ctrl/Shift before the mouse must not turn a selection
            # gesture into a send. Reset before invoking callbacks that can relayout.
            modifiers = self._pressed_modifiers | event.modifiers()
            double = self._double_press
            pointer_target = getattr(self, '_pressed_pointer_target', None) if valid else None
            binding = getattr(self, '_pressed_binding', None) if valid else None
            trace, self._pointer_trace = self._pointer_trace, None
            if trace is not None:
                trace.mark('release')
            self.cancel_pointer_press()
            if valid:
                previous = self.pointer_send_target()
                previous_binding = self.pointer_send_binding()
                self._releasing_pointer_target = pointer_target
                self._releasing_binding = binding
                previous_trace, self._releasing_trace = self._releasing_trace, trace
                try:
                    if double:
                        self.double_clicked.emit(target[2], modifiers)
                    elif self.is_selectable and not modifiers:
                        if trace is not None:
                            trace.discard()  # Selection alone is not a send.
                        self.set_selected(not self.is_selected)
                    else:
                        self.clicked.emit(target[2], modifiers)
                finally:
                    if self._releasing_trace is not None:
                        self._releasing_trace.finish('cancelled', 'not_admitted')
                    self._releasing_trace = previous_trace
                    self._releasing_pointer_target = previous
                    self._releasing_binding = previous_binding
            elif trace is not None:
                trace.finish('cancelled', 'invalid_gesture')
        super().mouseReleaseEvent(event)

    def enterEvent(self, event):
        self.set_hovered(True)
        super().enterEvent(event)

    def set_hovered(self, hovered):
        """Transient pointer hit, shared by Qt events and gallery geometry sync."""
        if self._hovered == hovered:
            return
        self._hovered = hovered
        self.update()
        if hovered:
            self.hover_started.emit(self.image_path)
        else:
            self.hover_ended.emit()

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.LeftButton:
            # Native Qt uses DoubleClick as the second press of the pair.
            # It is not a release, and may still turn into a drag.
            self._begin_pointer_press(event, double=True)
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key_Return, Qt.Key_Enter):
            if not event.isAutoRepeat() and not (event.modifiers() & ~Qt.KeypadModifier):
                self.activated.emit(self.image_path)
            event.accept()
            return
        super().keyPressEvent(event)

    def leaveEvent(self, event):
        self.set_hovered(False)
        super().leaveEvent(event)

    def event(self, event):
        if event.type() == QEvent.UngrabMouse and getattr(self, '_pressed_resource', None) is not None:
            self.cancel_pointer_press()
        return super().event(event)

    def hideEvent(self,event):
        self.cancel_pointer_press()
        self.set_hovered(False)
        super().hideEvent(event)
