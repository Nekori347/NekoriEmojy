from fluent_ui.components import browse_focus
from services.i18n import t
import os
import ctypes
from concurrent.futures import ThreadPoolExecutor
from PySide6.QtWidgets import QWidget, QVBoxLayout, QGridLayout, QLabel, QApplication
from PySide6.QtCore import Qt, QTimer, QEvent, QPoint, Signal
from PySide6.QtGui import QCursor, QGuiApplication
from fluent_ui.components.controls import SearchLineEdit
from qfluentwidgets import ScrollArea, isDarkTheme, BodyLabel

from fluent_ui.components.emoji_card import EmojiCard, thumbnail_source_stamp
from fluent_ui.components.pointer_projection import PointerProjectionGate
from fluent_ui.components.hover_preview import HoverPreviewPopup
from fluent_ui.components.hover_preview_controller import CatalogPreviewSource, HoverPreviewController
from services.send_target import SendTargetService, SendResult

user32 = ctypes.windll.user32

class QuickPanel(QWidget, CatalogPreviewSource):
    send_finished = Signal(object)
    search_finished = Signal(object, object)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Escape and self.config.get('esc_hide_quick', False):
            self.hide_panel()
            event.accept()
            return
        super().keyPressEvent(event)

    def __init__(self, storage_service, clipboard_service, config_service, parent=None, *, send_target_service=None, representative_source=None):
        super().__init__(parent)
        self.storage = storage_service
        self._search_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='QuickPanel search')
        self._search_future = None
        self._search_key = None
        self._search_again = False
        self.search_finished.connect(self._finish_search, Qt.QueuedConnection)
        backfill = getattr(self.storage, 'animation_backfill', None)
        if backfill is not None:
            backfill.changed.connect(self._animation_changed)
        if representative_source is not None:
            representative_source.representative_changed.connect(self._representative_changed)
        self.clipboard = clipboard_service
        self.config = config_service
        self.send_target_service = send_target_service or SendTargetService(self)
        self.last_send_result = None
        
        # 设置为 Tool 窗口，无边框，置顶
        self.setWindowFlags(Qt.Tool | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint)
        self.setAttribute(Qt.WA_TranslucentBackground)
        
        # 初始化时读取一次尺寸（后续 show_at_cursor 会再次读取最新值）
        w = self.config.get("quick_panel_width", 360)
        h = self.config.get("quick_panel_height", 480)
        self.resize(w, h)
            
        self._all_card_widgets = []
        self._pointer_projection = PointerProjectionGate(self)
        self._presentation_generation = 0
        self._pending_use_count = 0
        self._use_batch_failed = False
        from fluent_ui.components.external_click import ExternalClickWatcher
        self._external_click = ExternalClickWatcher(self)
        self._external_click.clicked.connect(self._outside_click, Qt.QueuedConnection)
        self._current_columns = 0
        self._painted_scope = None
        self._cached_query = None
        self._cached_results = None
        self._cached_records = ()
        self._activation_guard = False
        # When the panel hides itself because it lost focus, remember when: a
        # tray click makes it lose focus, so the click that follows is the
        # "close" half of a toggle rather than a request to open it again.
        self._auto_hidden_at = 0.0
        self._activation_guard_timer = QTimer(self)
        self._activation_guard_timer.setSingleShot(True)
        self._activation_guard_timer.timeout.connect(self._end_activation_guard)
        
        # 布局常量
        self.LAYOUT_TOP_MARGIN = 10
        self.LAYOUT_SPACING = 8
        
        self._init_ui()
        browse_focus.watch_editor_exit(self, self.search_box)
        from fluent_ui.components.feedback import FeedbackHost
        from fluent_ui.components.drop_contract import DropFeedback
        self.feedback_host = FeedbackHost(self.bg_widget, self.bg_layout, before=self.scroll_area,
                                          overlay_parent=self.scroll_area.viewport())
        self.bg_widget.feedback_host = self.feedback_host
        self.drop_feedback = DropFeedback(self.bg_widget)
        for surface in (self, self.bg_widget, self.scroll_area.viewport()):
            surface.setAcceptDrops(True)
            surface.installEventFilter(self)
        from services.ocr_service import ocr_service
        self._ocr_search_timer=QTimer(self)
        self._ocr_search_timer.setSingleShot(True);self._ocr_search_timer.setInterval(600)
        self._ocr_search_timer.timeout.connect(lambda:self._perform_search(force=True))
        ocr_service(self.storage).text_changed.connect(self._ocr_text_changed)
        from fluent_ui.components.import_queue import import_queue
        self.imports=import_queue(self.storage)
        self.imports.files_finished.connect(self._queued_import_finished)
        self.imports.resources_committed.connect(self._thumbnail_sources_committed)
        from services.backup_service import backup_service
        backup_service(self.storage).attach(self)
        
        # 悬停预览组件
        self.preview_popup = HoverPreviewPopup(self)
        # 实例级修改 flag，避免抢占焦点导致 QuickPanel 隐藏
        self.preview_popup.setWindowFlags(
            self.preview_popup.windowFlags() | 
            Qt.WindowTransparentForInput | 
            Qt.WindowDoesNotAcceptFocus
        )
        
        self.preview_controller = HoverPreviewController(
            self,
            self.preview_popup,
            self.scroll_area.viewport(),
            parent=self,
        )
        self.preview_controller.set_delay(self.config.get("preview_delay", 500))
        
        # 搜索防抖
        self.search_timer = QTimer(self)
        self.search_timer.setSingleShot(True)
        self.search_timer.timeout.connect(self._perform_search)
        self._projection_timer = QTimer(self)
        self._projection_timer.setSingleShot(True)
        self._projection_timer.setInterval(24)
        self._projection_timer.timeout.connect(self._refresh_projection)
        self._projection_recheck_source = False
        QApplication.instance().aboutToQuit.connect(self.shutdown)
        
        self.update_theme()
        self.storage.availability.changed.connect(self._availability_changed)
        self.storage.recent_changed.connect(self._recent_changed)
        self.storage.tags_changed.connect(self._tag_fields_changed)

    def _schedule_projection(self, *, recheck_source=False):
        # Distinct commits in one UI burst should not enqueue identical reads.
        # A pending new user query already gets fresh rows/stamps.
        if not self.isVisible() or self.search_timer.isActive():
            return
        self._projection_recheck_source |= recheck_source
        if not self._projection_timer.isActive():
            self._projection_timer.start()

    def _refresh_projection(self):
        recheck, self._projection_recheck_source = self._projection_recheck_source, False
        if self.isVisible() and not self.search_timer.isActive():
            self._perform_search(recheck_source=recheck)

    def _recent_changed(self):
        if self.isVisible() and not self.search_box.text().strip():
            self._perform_search(force=True)

    def _tag_fields_changed(self, tags):
        if not self.isVisible() or not self.search_box.text().strip():
            return
        from services.search_text import search_projection, search_query
        query = search_query(self.search_box.text())
        if query.rank(search_projection(tags=' '.join(tags))) is not None:
            self._schedule_projection()

    def _init_ui(self):
        from fluent_ui.presentation.quick import build_quick
        build_quick(self)

    def _on_scroll(self, value):
        self._pointer_projection.cancel()
        backfill = getattr(self.storage, 'animation_backfill', None)
        if backfill is not None:
            backfill.yield_to_foreground()
        self._lazy_load_timer.start(32)
        

    def _apply_lazy_loading(self):
        if not hasattr(self, '_all_card_widgets') or not self._all_card_widgets:
            return
            
        scrollbar = self.scroll_area.verticalScrollBar()
        scroll_y = scrollbar.value()
        viewport_height = self.scroll_area.viewport().height()
        
        visible_top = scroll_y
        visible_bottom = scroll_y + viewport_height
        
        columns = getattr(self, '_current_columns', max(1, self.scroll_area.viewport().width() // (self.config.get("quick_panel_thumbnail_size", 72) + self.LAYOUT_SPACING)))
        current_size = self.config.get("quick_panel_thumbnail_size", 72)
        
        for index, widget in enumerate(self._all_card_widgets):
            row = index // columns
            
            card_y = self.LAYOUT_TOP_MARGIN + row * (current_size + self.LAYOUT_SPACING)
            card_bottom = card_y + current_size
            
            is_far_above = card_bottom < visible_top - 500
            is_far_below = card_y > visible_bottom + 500
            is_near = (card_bottom >= visible_top - 200) and (card_y <= visible_bottom + 200)
            
            if is_far_above or is_far_below:
                if getattr(widget, '_is_loaded', True):
                    widget.clear_resources()
            elif is_near:
                if widget.needs_reload(current_size):
                    widget.update_size(current_size, load_image=True)

    def set_target_hwnd(self, hwnd):
        self.send_target_service.remember(hwnd)

    def _availability_changed(self, changes):
        by_path = {path: status for _, path, status in changes}
        affected = False
        for card in self._all_card_widgets:
            if card.image_path in by_path:
                status = by_path[card.image_path]
                card.cancel_pointer_press()
                card.set_thumbnail_source_stamp(None)
                affected = True
                card.setProperty('state', status)
                from services.i18n import t
                card.setToolTip(t('表情文件缺失') if status == 'missing' else '')
                card.update_style()
        # Recent hides missing files: restoration can introduce a row
        # without there being an old card to update.
        if affected or (not self.search_box.text().strip() and 'normal' in by_path.values()):
            self._schedule_projection(recheck_source=affected)

    def showEvent(self,event):
        super().showEvent(event)
        from fluent_ui.materials import native_material,sync_native_clip
        native_material(self);sync_native_clip(self)

    def paintEvent(self, event):
        from PySide6.QtGui import QPainter, QColor, QPainterPath, QPen
        from PySide6.QtCore import QRectF
        from fluent_ui import visual
        c=visual.colors();p=QPainter(self);p.setRenderHint(QPainter.Antialiasing)
        from fluent_ui.materials import shell_color,shell_radius
        p.setCompositionMode(QPainter.CompositionMode_Source);p.fillRect(self.rect(),Qt.transparent);p.setCompositionMode(QPainter.CompositionMode_SourceOver)
        p.setBrush(shell_color(self));p.setPen(QPen(QColor(c['border']),1))
        radius=shell_radius(self)
        p.drawRoundedRect(QRectF(self.rect()).adjusted(.5,.5,-.5,-.5),radius,radius)
        p.setPen(Qt.NoPen);p.setBrush(QColor(c['accent']))
        p.drawRoundedRect(QRectF(10,3,max(0,self.width()-20),3),1.5,1.5)

    def update_theme(self):
        from fluent_ui import visual
        visual.theme.material(self)
        from fluent_ui import visual
        c=visual.colors()
        visual.apply_typography(self)
        self.setStyleSheet(visual.control_style())
        self.search_box.setStyleSheet(f"SearchLineEdit {{ color: {c['text']}; background: {c['surface']}; border: 1px solid {c['border']}; border-radius: 8px; }} SearchLineEdit:focus {{ border-color: {c['accent']}; }}")
        self.scroll_area.setStyleSheet('QScrollArea { background: transparent; border: none; }')
        self.scroll_area.viewport().setAutoFillBackground(False)
        self.scroll_area.viewport().setStyleSheet('background: transparent;')
        self.grid_container.setAutoFillBackground(False)
        self.grid_container.setStyleSheet('background: transparent;')
        self.empty_label.setStyleSheet(f"color: {c['muted']}; background: transparent;")
        self.update()

    def _ocr_text_changed(self,rid):
        if self.isVisible() and self.search_box.text().strip() and not self._ocr_search_timer.isActive():
            self._ocr_search_timer.start()

    def _sync_result_scope(self):
        # Revisions refresh the same list; a different keyword/library does not.
        current = self._painted_scope == (self.storage.index, self.search_box.text().strip())
        if self.grid_container.isEnabled() != current:
            if not current:
                for card in self._all_card_widgets:
                    card.cancel_pointer_press()
                self.preview_controller.cancel()
            self.grid_container.setEnabled(current)
        return current

    def _on_search_text_changed(self, text):
        self._sync_result_scope()
        self.search_timer.start(150)

    def _update_i18n_texts(self, lang):
        from services.i18n import t
        if hasattr(self, 'search_box'):
            self.search_box.setPlaceholderText(t('搜索名称、标签或关键词…'))
        keyword = self.search_box.text().strip() if hasattr(self, 'search_box') else ""
        if hasattr(self, 'empty_label'):
            self.empty_label.setText(t("没有找到匹配的表情") if keyword else t("暂无最近使用的表情"))

    def resume_library_reads(self):
        if getattr(self,'_deferred_library_read',False):
            self._deferred_library_read=False
            self.search_timer.start(0)

    def _perform_search(self, force=False, *, recheck_source=False):
        self._sync_result_scope()  # show_at_cursor may have blocked textChanged
        if getattr(self.storage,'_library_switching',False):
            self._deferred_library_read=True
            return
        from services.i18n import t
        keyword = self.search_box.text().strip()
        limit = self.config.get("recent_limit", 30)
        index = self.storage.index
        query_key = (index, keyword, limit, index.search_revision if keyword else index.recent_revision)
        cached = not force and query_key == self._cached_query and self._cached_results is not None
        if cached and not recheck_source:
            return
        if self._search_executor is None:
            return
        if self._search_future is not None:
            if self._pointer_projection.active is not None and self._sync_result_scope():
                self._search_again = True
                return
            if self._search_key == query_key:
                self._search_again |= force
                return
            self._search_future.cancel()
        storage = self.storage
        cached_records = self._cached_records if cached else None
        def read():
            records = cached_records
            if records is None:
                records = storage.search_records(keyword, limit=30) if keyword else storage.recent_records(limit)
            paths = tuple(index.absolute_path(row) for row in records)
            return records, paths, tuple(thumbnail_source_stamp(path) for path in paths), cached
        future = self._search_executor.submit(read)
        self._search_future = future
        self._search_key = query_key
        self._search_again = False
        future.add_done_callback(lambda completed: self.search_finished.emit(query_key, completed))

    def _finish_search(self, query_key, future):
        if self._search_executor is None or future is not self._search_future:
            return
        # Only same painted scope can hold a refresh. New queries/libraries
        # still invalidate old gestures and never borrow this protection.
        if (self._sync_result_scope() and
                self._pointer_projection.defer('search', lambda: self._finish_search(query_key, future))):
            return
        self._search_future = None
        again, self._search_again = self._search_again, False
        self._search_key = None
        if getattr(self.storage, '_library_switching', False):
            self._deferred_library_read = True
            return
        index, keyword, limit, revision = query_key
        if index is not self.storage.index:
            return
        if (keyword != self.search_box.text().strip() or limit != self.config.get('recent_limit', 30)
                or revision != (index.search_revision if keyword else index.recent_revision)):
            self._perform_search(force=True)
            return
        try:
            records, results, stamps, rechecked = future.result()
        except Exception:
            self._cached_query = None
            if not future.cancelled() and self.isVisible():
                # Keep usable rows only for a failed refresh of the same scope.
                if self._all_card_widgets and self._sync_result_scope():
                    self.feedback_host.toast(t('无法刷新表情，仍可使用当前列表。'))
                else:
                    self._apply_search_results(index, keyword, (), ())
                    self.empty_label.setText(t('无法加载表情'))
                    self.grid_layout.addWidget(self.empty_label, 0, 0)
                    self.empty_label.show()
        else:
            if rechecked:
                # The live card may already have a new representative frame
                # not reflected in cached search metadata. Refresh pixels only.
                if query_key == self._cached_query:
                    by_key = {(row['id'], path): stamp for row, path, stamp in zip(records, results, stamps)}
                    changed = False
                    for card in self._all_card_widgets:
                        identity = (card.entry_id, card.image_path)
                        if card.entry_index is index and identity in by_key:
                            changed |= card.set_thumbnail_source_stamp(by_key[identity])
                    if changed and self.isVisible():
                        self._apply_lazy_loading()
            else:
                self._cached_query, self._cached_results, self._cached_records = query_key, results, records
                self._apply_search_results(index, keyword, results, records, stamps)
        finally:
            if again:
                self._perform_search(force=True)

    def _apply_search_results(self, index, keyword, results, records, stamps=()):
        # Retain a renderer for the same resource. Ordinary recent persistence
        # often supplies exactly the same list, including the card being clicked.
        old = self._all_card_widgets
        previous = {(c.entry_index, c.entry_id, c.image_path): (n, c) for n, c in enumerate(old)}
        cards = []
        size = self.config.get('quick_panel_thumbnail_size', 72)
        thumbnails_changed = False
        for n, (path, record) in enumerate(zip(results, records)):
            frame = self.storage.representative_frame(record)
            crop = self.storage.representative_crop(record)
            animated = index.animation_attribute(record) is True
            existing = previous.pop((index, record['id'], path), None)
            if existing is not None:
                old_position, card = existing
                if old_position != n:
                    card.cancel_pointer_press()
                card.set_representative(frame, crop, load_image=False)
                state = 'missing' if record['status'] == 'missing' else 'normal'
                if card.property('state') != state:
                    card.setProperty('state', state)
                    card.setToolTip(t('表情文件缺失') if state == 'missing' else '')
                    card.update_style()
                if card._animated != animated:
                    card._animated = animated
                    card.update()
            else:
                card = EmojiCard(path, size=size, parent=self.grid_container, frame=frame, crop=crop,
                                 animated=animated, library_id=os.path.normcase(str(index.root)),
                                 availability=self.storage.availability, status=record['status'], load_image=False)
                card.entry_id, card.entry_index = record['id'], index
                card._trace_source = 'quick_panel'
                self._pointer_projection.watch(card)
                card.drag_usage_provider = lambda paths, snapshot, w=card: self._capture_drag_usage(w, paths)
                card.installEventFilter(self)
                def send_card(path, _modifiers=None, *, w=card, pointer=False):
                    trace = w.take_pointer_send_trace() if pointer else None
                    if w in self._all_card_widgets and self._sync_result_scope():
                        self._on_card_clicked(
                            path, expected=(w.entry_id, w.entry_index),
                            pointer_target=w.pointer_send_target() if pointer else None,
                            expected_binding=w.pointer_send_binding() if pointer else None,
                            trace=trace)
                    elif trace is not None:
                        trace.finish('cancelled', 'view_changed')
                def send_pointer(path, mods, *, dispatch=send_card):
                    dispatch(path, mods, pointer=True)
                card.clicked.connect(send_pointer)
                card.double_clicked.connect(send_pointer)
                card.activated.connect(send_card)
                card.customContextMenuRequested.connect(lambda pos, w=card: self._show_resource_menu(w, pos))
                card.hover_started.connect(lambda path, w=card: self._on_card_hover_started(w, path))
                card.hover_ended.connect(lambda w=card: self._on_card_hover_ended(w))
            if n < len(stamps):
                thumbnails_changed |= card.set_thumbnail_source_stamp(stamps[n])
            cards.append(card)
        if cards != old:
            self.preview_controller.cancel()
            for _, removed in previous.values():
                removed.cancel_pointer_press()
                self.grid_layout.removeWidget(removed)
                removed.close()
                removed.deleteLater()
            self._all_card_widgets = cards
            if cards and self.isVisible():
                self._trigger_responsive_layout(force=True)
        elif thumbnails_changed and self.isVisible():
            self._apply_lazy_loading()
        if cards:
            self.grid_layout.removeWidget(self.empty_label)
            self.empty_label.hide()
        else:
            self.empty_label.setText(t('没有找到匹配的表情') if keyword else t('暂无最近使用的表情'))
            self.grid_layout.addWidget(self.empty_label, 0, 0)
            self.empty_label.show()

        self._painted_scope = index, keyword
        self._sync_result_scope()

    def _representative_changed(self, path):
        cards = [card for card in self._all_card_widgets
                 if os.path.normcase(card.image_path) == os.path.normcase(path)]
        if not cards:
            return
        record = self.storage.index.resource(path)
        if record is None:
            return
        frame = self.storage.representative_frame(record)
        crop = self.storage.representative_crop(record)
        for card in cards:
            card.set_representative(frame, crop, load_image=False)
        if self.isVisible():
            self._apply_lazy_loading()

    def _animation_changed(self, changed):
        if None in changed.values():
            for card in self._all_card_widgets:
                if card.entry_id in changed and changed[card.entry_id] is None:
                    card.cancel_pointer_press()
            # Rebinding can change a card path and the membership of visible
            # results. Refresh the bounded result set once, before enrichment.
            self._cached_query = None
            if self.isVisible():
                self._perform_search()
                return
        for card in self._all_card_widgets:
            if getattr(card, 'entry_id', None) in changed:
                card._animated = changed[card.entry_id] is True
                card.update()

    def _trigger_responsive_layout(self, force=False):
        if not self._all_card_widgets:
            return
            
        card_size = self.config.get("quick_panel_thumbnail_size", 72)
        available_width = self.scroll_area.viewport().width() - 16
        columns = max(1, available_width // (card_size + self.LAYOUT_SPACING))
        
        if self._current_columns != columns or force:
            self._pointer_projection.cancel()
            self._current_columns = columns
            self._rearrange_gallery(columns)

    def _rearrange_gallery(self, columns):
        self.grid_container.setUpdatesEnabled(False)
        
        while self.grid_layout.count():
            item = self.grid_layout.takeAt(0)
            # 不删除 widget，只是从 layout 中移除
            
        for index, widget in enumerate(self._all_card_widgets):
            row = index // columns
            col = index % columns
            self.grid_layout.addWidget(widget, row, col)
            widget.show()
            
        self.grid_container.setUpdatesEnabled(True)
        self.grid_container.update()
        
        # 重排后触发懒加载
        self._apply_lazy_loading()

    def _apply_thumbnail_size(self, size):
        self._pointer_projection.cancel()
        # 第一阶段：仅更新尺寸，不判断可见性
        for widget in self._all_card_widgets:
            widget.update_size(size, load_image=False)
                
        self._trigger_responsive_layout(force=True)
        
        # 第二阶段：等待 layout 完成后，异步刷新可见区域
        QTimer.singleShot(0, self._refresh_visible_thumbnails)

    def _refresh_visible_thumbnails(self):
        if not hasattr(self, '_all_card_widgets') or not self._all_card_widgets:
            return
            
        scrollbar = self.scroll_area.verticalScrollBar()
        scroll_y = scrollbar.value()
        viewport_height = self.scroll_area.viewport().height()
        
        visible_top = scroll_y - 100
        visible_bottom = scroll_y + viewport_height + 100
        
        columns = getattr(self, '_current_columns', max(1, self.scroll_area.viewport().width() // (self.config.get("quick_panel_thumbnail_size", 72) + self.LAYOUT_SPACING)))
        current_size = self.config.get("quick_panel_thumbnail_size", 72)
        
        for index, widget in enumerate(self._all_card_widgets):
            row = index // columns
            card_y = self.LAYOUT_TOP_MARGIN + row * (current_size + self.LAYOUT_SPACING)
            card_bottom = card_y + current_size
            
            if card_bottom >= visible_top and card_y <= visible_bottom:
                if widget.needs_reload(current_size):
                    widget.update_size(current_size, load_image=True)

    def _track_external_drop(self, event):
        from services.clipboard import ClipboardService
        from fluent_ui.components.drop_contract import INTO, RESOURCE_MIME, TAG_MIME, NODE_MIME
        mime = event.mimeData()
        internal = any(mime.hasFormat(fmt) for fmt in (RESOURCE_MIME, TAG_MIME, NODE_MIME))
        if not internal and ClipboardService.advertises_import(mime):
            self._activation_guard = True
            self._activation_guard_timer.stop()
            self.preview_controller.cancel()
            self.drop_feedback.show_target(INTO, self.bg_widget.rect().adjusted(5,5,-5,-5))
            event.acceptProposedAction()
        else:
            self.drop_feedback.clear()
            self.feedback_host.hint(t('无法导入此内容'), event.position().toPoint() + self.mapToGlobal(QPoint()))
            event.ignore()

    def _import_external_payload(self, payload):
        kind, data = payload
        from services.resource_import import ImportTarget
        try:
            if kind == 'file':
                self.imports.submit(data,ImportTarget(),self)
            elif kind == 'image':
                self.imports.submit([data.copy()],ImportTarget(),self)
            else:
                self.imports.submit([data],ImportTarget(),self)
        except Exception as error:
            self.feedback_host.finish(t('导入失败'), str(error), outcome='error')
            self._activation_guard_timer.start(180)

    def _thumbnail_sources_committed(self, paths, _parents):
        # Search can gain a new hit; Recent only needs existing card media
        # rechecked on a replacement (import is not a usage event).
        changed = {os.path.normcase(path) for path in paths}
        if not changed:
            return
        affected = [card for card in self._all_card_widgets
                    if os.path.normcase(card.image_path) in changed]
        for card in affected:
            card.cancel_pointer_press()
            card.set_thumbnail_source_stamp(None)
        if affected or self.search_box.text().strip():
            self._schedule_projection(recheck_source=bool(affected))

    def _queued_import_finished(self,request):
        if request.owner is self:
            # The committed signal owns refresh. Finishing only releases the
            # activation guard; it must not send a duplicate projection read.
            self._activation_guard_timer.start(180)

    def library_read_executors(self):
        executor = getattr(self, '_search_executor', None)
        return () if executor is None else (executor,)

    def shutdown(self):
        self._external_click.stop()
        self._pointer_projection.clear()
        executors = self.library_read_executors()
        self._search_executor = None
        for executor in executors:
            executor.shutdown(wait=True, cancel_futures=True)
        self.search_timer.stop()
        self._ocr_search_timer.stop()
        self._projection_timer.stop()
        self._activation_guard_timer.stop()
        self.preview_controller.shutdown()

    def eventFilter(self, obj, event):
        if obj in (self, getattr(self,'bg_widget',None), getattr(self,'scroll_area',None).viewport() if hasattr(self,'scroll_area') else None):
            if event.type() in (QEvent.DragEnter, QEvent.DragMove):
                self._track_external_drop(event)
                return True
            if event.type() == QEvent.DragLeave:
                self.drop_feedback.clear()
                self._activation_guard_timer.start(180)
                return True
            if event.type() == QEvent.Drop:
                self._track_external_drop(event)
                self.drop_feedback.clear()
                if event.isAccepted():
                    from services.clipboard import ClipboardService
                    payload = ClipboardService.importable_payload(event.mimeData(), self.storage.SUPPORTED_FORMATS)
                    if payload[0]:
                        self._import_external_payload(payload)
                    else:
                        self.feedback_host.hint(t('无法导入此内容'), self.mapToGlobal(QPoint()))
                        self._activation_guard_timer.start(180)
                        event.ignore()
                return True
        if event.type() == QEvent.Wheel and (obj == self.scroll_area.viewport() or isinstance(obj, EmojiCard)):
            for card in self._all_card_widgets:
                card.cancel_pointer_press()
            if obj == self.scroll_area.viewport() and QApplication.keyboardModifiers() & Qt.ControlModifier:
                delta = event.angleDelta().y()
                step = 6 if delta > 0 else -6
                
                current_size = self.config.get("quick_panel_thumbnail_size", 72)
                new_size = max(40, min(200, current_size + step))
                
                if new_size != current_size:
                    self.config.set("quick_panel_thumbnail_size", new_size)
                    self._apply_thumbnail_size(new_size)
                    
                return True
        return super().eventFilter(obj, event)

    def _capture_drag_usage(self, card, paths):
        from services.resource_usage import capture_drag_completion
        return capture_drag_completion(self.storage, self.send_target_service, (card.entry_id,),
                                       self.config.get('recent_limit', 30), card.entry_index, paths=paths)

    def _show_resource_menu(self, card, pos):
        if card not in self._all_card_widgets or not self._sync_result_scope():
            return
        from services.send_intent import SendIntent, configured_intent
        from fluent_ui.components.safe_round_menu import SafeRoundMenu
        from qfluentwidgets import Action
        from fluent_ui.icons import Icon
        from services.i18n import translated
        path, resource_id, index = card.image_path, card.entry_id, card.entry_index
        watch = index.watch_resource_binding(resource_id)
        binding = (watch, watch.state)
        target = (self.send_target_service.capture_quick_gesture(int(self.winId()))
                  if configured_intent(self.config) is SendIntent.QUICK_SEND else None)
        menu = SafeRoundMenu(parent=self)
        for icon, label, intent in ((Icon.COPY,'复制表情',SendIntent.COPY_ONLY),
                                    (Icon.SEND,'发送表情',SendIntent.QUICK_SEND)):
            action = translated(Action, icon, label, parent=menu)
            action.triggered.connect(lambda checked=False, mode=intent:
                self._on_card_clicked(path, expected=(resource_id,index),
                    pointer_target=target if mode is SendIntent.QUICK_SEND else None,
                    expected_binding=binding, intent=mode))
            menu.addAction(action)
        browse_focus.prepare_pointer_menu(menu, self)
        menu_hwnd = int(menu.winId())
        self._external_click.include(menu_hwnd)
        menu.aboutToHide.connect(lambda: self._external_click.exclude(menu_hwnd))
        menu.destroyed.connect(lambda *_: self._external_click.exclude(menu_hwnd))
        menu.exec(card.mapToGlobal(pos))

    def _on_card_clicked(self, path, modifiers=None, *, expected=None, pointer_target=None,
                         expected_binding=None, intent=None, trace=None):
        from services.send_trace import SendTrace, handoff
        if trace is None:
            trace = SendTrace('quick_panel')
            trace.mark('activation')
        if getattr(self.storage, '_library_switching', False):
            trace.finish('cancelled', 'library_changed')
            return
        if expected is not None and expected[1] is not self.storage.index:
            trace.finish('cancelled', 'library_changed')
            return
        from services.send_intent import SendIntent, configured_intent
        if self.config.get('send_mode_needs_choice', False):
            from fluent_ui.components.send_mode_prompt import ensure_send_mode
            if not ensure_send_mode(self):
                trace.finish('cancelled', 'mode_choice_cancelled')
                return
        intent = (configured_intent(self.config) or SendIntent.COPY_ONLY) if intent is None else intent
        # Ignore acquisition-induced focus loss until the send result is known.
        self._activation_guard = True
        self._activation_guard_timer.stop()
        guard = {} if expected is None else dict(expected_resource_id=expected[0], expected_library=expected[1])
        if pointer_target is not None:
            guard['pointer_target'] = pointer_target
        if expected_binding is not None:
            guard['expected_binding'] = expected_binding
        if intent is not None:
            guard['intent'] = intent
            guard['source_hwnd'] = int(self.winId())
            if not self._pending_use_count:
                self._use_batch_failed = False
            self._pending_use_count += 1
            generation = self._presentation_generation
            completed = lambda result: self._on_send_finished(result, intent=intent, generation=generation)
        else:
            completed = self._on_send_finished
        with handoff(trace):
            self.send_target_service.send(path, self.clipboard, self.storage,
                                          completed, self.config.get('recent_limit', 30), **guard)

    def _on_send_finished(self, result, *, intent=None, generation=None):
        self.last_send_outcome=getattr(self.send_target_service,'last_outcome',None)
        from fluent_ui.components.feedback import feedback_for
        local = feedback_for(self.bg_widget)
        self.feedback_host = local
        self.last_send_result = result
        self.send_finished.emit(result)
        if result in (SendResult.SENT, SendResult.COPIED_ONLY):
            self._cached_query = self._cached_results = None
        if intent is not None:
            from services.send_intent import SendIntent
            from fluent_ui.components.send_feedback import show_send_feedback
            if generation != self._presentation_generation:
                return  # result belongs to a previous opening, not this panel
            self._pending_use_count = max(0, self._pending_use_count - 1)
            successful = (result == SendResult.SENT or
                          (intent is SendIntent.COPY_ONLY and result == SendResult.COPIED_ONLY
                           and getattr(self.last_send_outcome, 'reason', None) == 'copy_only'))
            self._use_batch_failed |= not successful
            can_hide = (successful and not self._use_batch_failed and not self._pending_use_count
                        and self._temporary_panel() and self._pointer_projection.active is None
                        and self.isVisible() and QApplication.activePopupWidget() is None)
            self._end_activation_guard()
            if can_hide:
                local.dismiss()
                primary = getattr(self, 'feedback_owner', None)
                show_send_feedback(primary if primary is not None else local,
                                   result, self.last_send_outcome)
                self.hide_panel()
            else:
                show_send_feedback(local, result, self.last_send_outcome)
            return
        if result == SendResult.SENT:
            local.dismiss()
            from fluent_ui.components.send_feedback import show_send_feedback
            primary=getattr(self,'feedback_owner',None)
            show_send_feedback(primary if primary is not None else local,result,self.last_send_outcome)
            if not self.config.get(browse_focus.KEY, False):
                self.hide_panel()
            else:
                self._end_activation_guard()
        else:
            self._activation_guard_timer.start(180)
            from fluent_ui.components.send_feedback import show_send_feedback
            show_send_feedback(local,result,self.last_send_outcome)

    def _on_card_hover_started(self, card, path):
        self.preview_controller.set_delay(self.config.get("preview_delay", 500))
        self.preview_controller.enter(card, path)

    def _on_card_hover_ended(self, card):
        self.preview_controller.leave(card)

    def get_preview_size(self):
        return self.config.get("preview_size", 320)

    def get_preview_metadata(self, path):
        cats = self.storage.get_categories_by_image(path)
        cat_str = ", ".join(cats)
        kw_str = self.storage.get_image_keywords(path) or ""
        return cat_str, kw_str

    def _end_activation_guard(self):
        self._activation_guard = False

    def _temporary_panel(self):
        return self.config.get('quick_panel_presentation', 'temporary') == 'temporary'

    def sync_presentation(self):
        if browse_focus.uses_explicit_intent(self) and self.isVisible() and self._temporary_panel():
            self._external_click.start(int(self.winId()))
        else:
            self._external_click.stop()

    def _outside_click(self, generation):
        if (generation == self._external_click.generation and self.isVisible()
                and self._temporary_panel()):
            self.hide_panel(auto=True)

    def show_at_cursor(self, *, search_text=None):
        self._presentation_generation += 1
        self._pending_use_count = 0
        self._use_batch_failed = False
        if search_text is not None and browse_focus.is_nonactivating(self):
            browse_focus.start_text_edit(self)
        # 每次唤醒时读取最新的宽高配置
        w = self.config.get("quick_panel_width", 360)
        h = self.config.get("quick_panel_height", 480)
        if self.width() != w or self.height() != h:
            self.resize(w, h)
            
        self._update_i18n_texts(None)
        self.update_theme()
        if search_text is not None:
            from PySide6.QtCore import QSignalBlocker
            with QSignalBlocker(self.search_box):self.search_box.setText(search_text)
            self.search_timer.stop()
            self._perform_search(recheck_source=True)
        elif self.search_box.text():
            self.search_box.clear()
        else:
            self._perform_search(recheck_source=True)
        
        # 计算位置
        cursor_pos = QCursor.pos()
        screen = QGuiApplication.screenAt(cursor_pos)
        if not screen:
            screen = QGuiApplication.primaryScreen()
            
        avail_geo = screen.availableGeometry()
        
        x = cursor_pos.x() + 10
        y = cursor_pos.y() + 10
        
        if x + self.width() > avail_geo.right():
            x = cursor_pos.x() - self.width() - 10
            
        if y + self.height() > avail_geo.bottom():
            y = cursor_pos.y() - self.height() - 10
            
        self.move(x, y)
        browsing = browse_focus.prepare(self, keyboard=search_text is not None)
        # show() 到 Windows 完成激活之间可能产生一次伪失焦事件，暂时忽略它。
        self._activation_guard = True
        self._activation_guard_timer.start(180)
        self.show()
        self.sync_presentation()
        
        # 延迟触发布局计算，确保窗口已经显示且 viewport 宽度准确
        QTimer.singleShot(0, lambda: self._trigger_responsive_layout(force=True))
        
        # 恢复强制系统级前台和聚焦
        if not browsing:
            user32.SetForegroundWindow(int(self.winId()))
            self.activateWindow()
            self.search_box.setFocus()
        else:
            browse_focus.raise_without_activation(self)

    def nativeEvent(self, kind, message):
        activation = browse_focus.native_input(self, message)
        if activation is not None:
            return activation
        return super().nativeEvent(kind, message)

    def hideEvent(self, event):
        if hasattr(self, '_external_click'):
            self._external_click.stop()
        if browse_focus.uses_explicit_intent(self):
            self._presentation_generation += 1
            self._pending_use_count = 0
            self._use_batch_failed = False
            self.send_target_service.retire_edit(int(self.winId()))
        super().hideEvent(event)

    def hide_panel(self, auto=False):
        self._pointer_projection.cancel()
        self.preview_controller.cancel()
        if auto:
            import time
            self._auto_hidden_at = time.monotonic()
        self.hide()

    def hidden_by_focus_loss_within(self, seconds=0.6):
        """Whether the panel just hid itself because it lost focus."""
        import time
        return bool(self._auto_hidden_at) and time.monotonic() - self._auto_hidden_at < seconds
        
    def resizeEvent(self, event):
        super().resizeEvent(event)
        from fluent_ui.materials import sync_native_clip
        sync_native_clip(self)
        # 窗口大小改变时，重新计算列数并重排
        if self.isVisible():
            self._trigger_responsive_layout()

    def changeEvent(self, event):
        if event.type() == QEvent.ActivationChange:
            browse_focus.resume_after_edit(self)
        super().changeEvent(event)
