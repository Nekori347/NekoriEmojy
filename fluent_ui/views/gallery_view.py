"""Main library view: node navigation, mixed node/resource grid, selection, drops.

The view works directly with stable node IDs and the interleaved content order
from the library index. Category nodes and resources share one grid and one
manual order; the left tree is a projection of the same node tree.
"""
from services.i18n import t, bind_text, translated
import json
import os
import sqlite3
from concurrent.futures import CancelledError
from bisect import bisect_right
from time import time_ns

from PySide6.QtWidgets import (
    QWidget, QGridLayout, QApplication, QHBoxLayout, QVBoxLayout, QLabel,
    QFrame, QScrollArea, QSplitter, QFileDialog, QSizePolicy,
)
from PySide6.QtCore import Qt, QEvent, QTimer, QThread, Signal, QPoint, QRect, QSize
from PySide6.QtGui import QCursor, QIcon, QShortcut, QKeySequence

from qfluentwidgets import ScrollArea, InfoBar, InfoBarPosition, RoundMenu, Action, BodyLabel
from fluent_ui.components.controls import SplitPushButton
from fluent_ui.components.controls import PushButton, TransparentToolButton
from fluent_ui.icons import Icon as FIF

from fluent_ui.components.safe_round_menu import SafeRoundMenu as RoundMenu
from fluent_ui.components.emoji_card import EmojiCard
from fluent_ui.components.node_card import NodeCard, NODE_MIME, RESOURCE_MIME
from fluent_ui.components.gallery_model import occurrence_id
from fluent_ui.components.library_tree import LibraryTree, ALL_RESOURCES, HOVER_EXPAND_MS
from fluent_ui.components.hover_preview import HoverPreviewPopup
from fluent_ui.components.hover_preview_controller import CatalogPreviewSource, HoverPreviewController
from fluent_ui.components.keycap_label import KeycapLabel
from fluent_ui.components import dialogs
from fluent_ui.components.drop_contract import (
    APPLY_TAG, APPLY_TAG_TO_SUBTREE, APPEND, COPY, EdgeAutoScroller, DropFeedback, DropCancelZone, DropTarget, IMPORT,
    INSERT_AFTER, INSERT_BEFORE, INTO, INVALID, INVALID_TARGET, MOVE, TAG_MIME,
    axis_ratio, edge_placement, parse_list_payload, parse_node_payload,
    viewport_rect, tag_drop_target, current_drop_operation, DropReceipt,
)
from fluent_ui.components.tag_model import TagModel
from fluent_ui.components.tag_panel import TagPanel
from fluent_ui.components.panel_host import PanelSplitter, TagPanelHost
from fluent_ui.components.sidebar_icons import SidebarIcons, SidebarPresentationMode
from fluent_ui.components.interaction_controls import IconDropDownButton, ResourceSortIcon, DropDownButton, FilterCheckboxFlyout
from fluent_ui.components.section_index import SectionIndexModel, SectionNavigator, SortProjection
from services.i18n import t, i18n_engine, bind_text, translated
from fluent_ui import visual
from fluent_ui.components.navigation import TabStrip, ContentPane, HierarchyLocationHeader, SortCycleButton, AttachedTabRow
from services.library_index import ROOT, CategoryPromotionConflict
from services.action_policy import ActionContext, ActionPolicy
from services.resource_sort import ResourceSort
from services.send_target import SendTargetService, SendResult

FAILED_RETENTION_DAYS = 7
CLEANUP_THROTTLE_HOURS = 1
MAX_IMAGE_DOWNLOAD_BYTES = 256 * 1024 ** 2


class DownloadThread(QThread):
    finished = Signal(bool, str, str, str)  # success, temp_filepath, error_msg, url

    def __init__(self, url, parent=None, trace=None):
        super().__init__(parent)
        self.url = url
        self.trace = trace

    def run(self):
        import urllib.request
        import urllib.error
        import tempfile
        import os
        temp_path = None
        try:
            if self.trace:self.trace.enter('resolve')
            from urllib.parse import urlsplit
            parsed=urlsplit(self.url)
            if parsed.scheme not in {'http','https'} or not parsed.hostname:raise ValueError('Invalid URL')
            if self.trace:self.trace.enter('network')
            req = urllib.request.Request(self.url, headers={'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'})
            with urllib.request.urlopen(req, timeout=10) as response:
                if self.trace:self.trace.enter('validate')
                content_type = response.headers.get('Content-Type', '').lower()
                is_image = content_type.startswith('image/')

                if not is_image:
                    import urllib.parse
                    parsed_url = urllib.parse.urlparse(self.url)
                    _, ext = os.path.splitext(parsed_url.path)
                    if ext.lower() in ['.png', '.jpg', '.jpeg', '.gif', '.webp']:
                        is_image = True

                if not is_image:
                    if self.trace:self.trace.failure(error='not_image')
                    self.finished.emit(False, "", t("该链接不是有效的表情"), self.url)
                    return

                if int(response.headers.get('Content-Length', '0')) > MAX_IMAGE_DOWNLOAD_BYTES:
                    if self.trace:self.trace.failure(error='too_large')
                    raise ValueError(t('图片下载超过大小上限'))
                fd, temp_path = tempfile.mkstemp(suffix=".tmp")
                with os.fdopen(fd, 'wb') as f:
                    total = 0
                    while chunk := response.read(64 * 1024):
                        total += len(chunk)
                        if total > MAX_IMAGE_DOWNLOAD_BYTES:
                            if self.trace:self.trace.failure(error='too_large')
                            raise ValueError(t('图片下载超过大小上限'))
                        f.write(chunk)

                self.finished.emit(True, temp_path, "", self.url)
        except Exception as e:
            if self.trace:self.trace.failure(e)
            if temp_path and os.path.exists(temp_path):
                try:os.unlink(temp_path)
                except OSError as cleanup_error:
                    if self.trace:self.trace.failure(cleanup_error,stage='cleanup')
            self.finished.emit(False, "", str(e), self.url)


class ImportThread(QThread):
    """Background import. Every source keeps its own target node and position."""

    progress = Signal(int, int)
    stage = Signal(str)
    committed = Signal(object, object)  # reliable paths / changed direct parents
    result_ready = Signal(int, int, int)  # saved, duplicates, failed

    def __init__(self, sources, storage, target_node, delete_after=False, parent=None,
                 insert_position=None):
        super().__init__(parent)
        self.sources = list(sources)
        self.storage = storage
        self.target_node = target_node or ALL_RESOURCES
        self.insert_position = insert_position
        self.delete_after = delete_after
        self.inbox_sources = {}; self.inbox_skipped = set()
        import threading
        self.cancel_event=threading.Event();self.job_id='';self.duplicate_resolver=None
        self.result_paths=[];self.errors=[];self.cancelled_count=0
        self.new_resource_count=0
        self.operation=None;self.result=None
        self.duplicate_batch_resolver=None;self.kept_count=0
        self.recovery=None;self.recovery_waiting=''
        self.trace=None
        self.finish_storage = None
        self.finalize_error = ''
        self.ocr_job = None
        self.outcome=(0,0,0);self.result_emitted=False;self._temporaries=[]

    def cancel(self):self.cancel_event.set()

    def _inbox_source_matches(self, source):
        if source not in self.inbox_sources:
            return True
        from services.inbox_source import inbox_stamp
        return inbox_stamp(source) == self.inbox_sources[source]

    def _discard_imported_source(self, source):
        if self.delete_after and isinstance(source, str) and os.path.isfile(source) and self._inbox_source_matches(source):
            os.remove(source)

    def _handle_failed_import(self, filepath):
        import shutil
        from datetime import datetime
        if self.delete_after and os.path.exists(filepath) and self._inbox_source_matches(filepath):
            abs_filepath = os.path.normcase(os.path.abspath(filepath))
            abs_inbox = os.path.normcase(os.path.abspath(self.storage.inbox_dir))
            if abs_filepath.startswith(abs_inbox) and not abs_filepath.startswith(
                    os.path.normcase(os.path.abspath(self.storage.inbox_failed_dir))):
                try:
                    filename = os.path.basename(filepath)
                    target_path = os.path.join(self.storage.inbox_failed_dir, filename)
                    if os.path.exists(target_path):
                        name, ext = os.path.splitext(filename)
                        timestamp = datetime.now().strftime("%Y%m%d%H%M%S")
                        target_path = os.path.join(self.storage.inbox_failed_dir, f"{name}_{timestamp}{ext}")
                    shutil.move(filepath, target_path)
                except Exception as e:
                    print(f"[ERROR] 移动失败文件到 failed 目录失败: {e}")
            else:
                try:
                    os.remove(filepath)
                except Exception:
                    pass

    def _emit_result(self, saved, duplicates, failed):
        if self.result_emitted:return
        self.outcome=(saved,duplicates,failed);self.result_emitted=True
        if self.trace:self.trace.finish(saved,duplicates,failed,self.cancelled_count,
                                       self.cancel_event.is_set(),bool(self.recovery_waiting))
        self.result_ready.emit(saved,duplicates,failed)

    def _cleanup_temporaries(self):
        from pathlib import Path
        if self.trace:self.trace.enter('cleanup')
        # Only mkstemp paths obtained by this task, never a directory sweep or source path.
        paths,self._temporaries=self._temporaries,[]
        for temporary in paths:
            try:Path(temporary).unlink(missing_ok=True)
            except OSError as exc:
                if self.trace:self.trace.failure(exc,stage='cleanup')

    def run(self):
        from services.import_covers import ImportCovers
        covers = ImportCovers(self.storage)
        from services.resource_import import ProgressiveImport
        if self.operation is None or isinstance(self.operation, ProgressiveImport):
            self.storage.import_context.category_covers = covers
            self.storage.import_context.animation_updates = {}
        if isinstance(self.operation, ProgressiveImport):
            self.storage.import_context.held_animations = []
        try:self._run_import()
        except Exception as exc:
            if self.trace:self.trace.failure(exc,stage='finalize')
            self.errors.append(str(exc))
            saved,duplicates,failed=self.outcome
            self.outcome=(saved,duplicates,failed+int(not self.cancel_event.is_set()))
        finally:
            try:
                self.storage.importer.finish_held_animations()
                self.storage.importer.publish_animation_updates()
                covers.finish(self.cancel_event.is_set, lambda node: self.committed.emit([], {node}))
            finally:
                self.storage.import_context.category_covers = None
                self.storage.import_context.animation_updates = None
                self.storage.import_context.held_animations = None
            try:self._cleanup_temporaries()
            finally:
                context=self.storage.import_context
                from services.resource_import import ImportBytes
                for source in self.sources:
                    if isinstance(source,ImportBytes):source.data=b'';source.fallback_url=''
                for name,value in (('job_id',''),('duplicate_resolver',None),('cancelled',None),
                    ('normalized',None),('checkpoint',None),('deferred_duplicates',None),
                    ('duplicate_choice',''),('committed',None),('import_trace',None),('accepted',None),('registered_id',None)):
                    setattr(context,name,value)
        if self.finish_storage is not None:
            try:
                self.ocr_job = self.finish_storage(self)
            except Exception as exc:
                self.finalize_error = str(exc) or type(exc).__name__
                if self.trace:
                    self.trace.failure(exc, stage='finalize')
        self._emit_result(*self.outcome)

    def _run_import(self):
        from services.resource_import import DeferredDuplicates, ImportTarget
        from services.resource_import import ImportSkipped,ImportDeferred
        from PySide6.QtGui import QImage
        saved_count = skipped_count = failed_count = 0
        total = len(self.sources)
        from services.crash_evidence import ImportTrace
        self.trace=ImportTrace(self.job_id);self.trace.enter('receive')
        context=self.storage.import_context
        context.import_trace=self.trace
        context.job_id=self.job_id;context.duplicate_resolver=self.duplicate_resolver
        context.cancelled=self.cancel_event.is_set
        if self.operation is not None:
            self._run_operation(context)
            return
        context.committed=self.committed.emit
        deferred=DeferredDuplicates() if self.duplicate_batch_resolver else None
        pending=deferred.candidates if deferred is not None else []
        temporaries=self._temporaries
        context.deferred_duplicates=deferred
        stream=self.storage.index.content(self.target_node) if not self.recovery else []
        slot=max(0,self.insert_position or 0)
        before=(stream[slot]['kind'],stream[slot]['id']) if slot<len(stream) else None
        from services.task_recovery import RecoveryWait
        sources=self.sources
        if self.recovery:
            try:sources=self.recovery.prepare()
            except (RecoveryWait,OSError) as exc:
                self.recovery_waiting=str(exc);sources=[]
            total=sum(not u['directory'] for u in sources)
        for i, source in enumerate(sources):
            self.trace.begin_item()
            if self.cancel_event.is_set():break
            unit=source if self.recovery else None
            context.checkpoint=None
            context.duplicate_choice=''
            if unit:
                source=unit['source']
                try:
                    target=self.recovery.target(unit)
                    if unit['directory']:
                        self.recovery.directory(unit,target)
                        if deferred is not None:
                            deferred.accept(target.parent_node, ('node', unit['node']))
                        self.committed.emit([],{target.parent_node,unit['node']})
                        continue
                    if unit['state'] in {'done','skipped','failed'}:
                        if unit['state']=='done':
                            record=self.storage.index.resource_by_id(unit['resource'])
                            if record:self.result_paths.append(self.storage.index.absolute_path(record))
                            skipped_count+=int(unit.get('duplicate',False));saved_count+=int(not unit.get('duplicate',False))
                            self.kept_count+=int(unit.get('kept',False))
                        elif unit['state']=='skipped':self.cancelled_count+=1
                        else:failed_count+=1
                        self.outcome=(saved_count,skipped_count,failed_count)
                        self.progress.emit(saved_count+skipped_count+failed_count+self.cancelled_count,total+1)
                        continue
                    self.recovery.validate(unit)
                    context.checkpoint=(self.job_id,unit['id'])
                except (RecoveryWait,OSError) as exc:
                    self.recovery_waiting=str(exc);break
            temporary=None;pending_before=len(pending);paths_before=len(self.result_paths)
            try:
                if isinstance(source, str) and not self._inbox_source_matches(source):
                    raise ImportSkipped()
                if not unit:
                    position=self.storage.index.insertion_slot(self.target_node,before)
                    target=ImportTarget(self.target_node,position)
                from services.resource_import import ImportBytes,MAX_IMPORT_BYTES
                if isinstance(source,ImportBytes):
                    import tempfile,io
                    from PIL import Image,UnidentifiedImageError
                    self.trace.enter('validate');data=source.take();fallback=source.fallback_url;source.fallback_url=''
                    if not 0<len(data)<=MAX_IMPORT_BYTES:
                        self.trace.failure(error='too_large');raise ValueError('Invalid image snapshot size')
                    # Validate before any catalog write. Only a decode failure
                    # may try the captured URL once; a store failure is never replayed.
                    self.trace.enter('decode')
                    try:
                        with Image.open(io.BytesIO(data)) as image:image.verify()
                    except (UnidentifiedImageError,OSError,ValueError,Image.DecompressionBombError) as exc:
                        self.trace.failure(exc)
                        if not fallback:raise
                        source=fallback;self.trace.begin_item()
                    else:
                        fd,temporary=tempfile.mkstemp(suffix='.tmp');source=temporary
                        with os.fdopen(fd,'wb') as stream:stream.write(data)
                    data=b''
                if isinstance(source,str) and source.startswith(('https://','http://')):
                    response=[];download=DownloadThread(source,trace=self.trace)
                    download.finished.connect(lambda *args:response.append(args));download.run()
                    if not response or not response[0][0]:raise RuntimeError(response[0][2] if response else 'Download failed')
                    temporary=source=response[0][1]
                if isinstance(source,QImage):
                    saved,duplicate=self.storage.save_image(source,target)
                    if not saved:raise RuntimeError('Image could not be saved')
                    self.result_paths.append(saved);skipped_count+=int(duplicate);saved_count+=int(not duplicate)
                    self.new_resource_count+=int(not duplicate)
                else:
                    result = self.storage.import_paths([source], target)
                    self.result_paths.extend(result.paths)
                    self.cancelled_count+=result.cancelled
                    saved_count += result.imported;skipped_count += result.duplicates;failed_count += len(result.errors)
                    self.new_resource_count+=result.imported
                    self.errors.extend(result.errors.values())
                    if unit and result.errors:self.recovery.mark(unit,state='failed')
                    if result.errors:self._handle_failed_import(source)
                    elif not result.cancelled and len(pending)==pending_before:self._discard_imported_source(source)
                if unit and len(self.result_paths)>paths_before:
                    # register() committed the receipt; mirror it for this run's
                    # next sibling slot, including an initially empty category.
                    unit['state']='done'
            except ImportDeferred:pass
            except ImportSkipped:self.cancelled_count+=1
            except (RecoveryWait,KeyError) as exc:
                self.recovery_waiting=str(exc);break
            except InterruptedError:break
            except Exception as exc:
                self.trace.failure(exc)
                self.errors.append(str(exc))
                if isinstance(source,str):self._handle_failed_import(source)
                failed_count += 1
                if unit:self.recovery.mark(unit,state='failed')
            finally:
                if temporary:
                    from pathlib import Path
                    temporaries.append(temporary)
                context.normalized=None
                self.outcome=(saved_count,skipped_count,failed_count)
            self.progress.emit(saved_count+skipped_count+failed_count+self.cancelled_count+len(pending) if self.recovery else i+1, total+1)
        context.deferred_duplicates=None
        try:
            if pending and not self.cancel_event.is_set():
                self.staged_counts=(saved_count,skipped_count,failed_count)
                decisions=self.duplicate_batch_resolver(pending)
                for candidate,decision,relocate,destination in deferred.destinations(self.storage.index,decisions):
                    if self.cancel_event.is_set():break
                    context.checkpoint=candidate.checkpoint
                    context.duplicate_choice=decision
                    unit=self.recovery.units[candidate.checkpoint[1]] if self.recovery and candidate.checkpoint else None
                    if decision=='skip':
                        self.cancelled_count+=1
                        if isinstance(candidate.source, str) and candidate.source in self.inbox_sources:
                            self.inbox_skipped.add(candidate.source)
                        if unit:self.recovery.mark(unit,state='skipped')
                        continue
                    if isinstance(candidate.source, str) and not self._inbox_source_matches(candidate.source):
                        self.cancelled_count+=1
                        continue
                    if unit:
                        self.recovery.validate(unit)
                        if decision in {'keep','replace'}:self.recovery.mark(unit,state='uncertain')
                    context.duplicate_resolver=lambda old,new,choice=decision:choice
                    try:
                        if decision=='reuse':
                            with self.storage.lock:
                                self.storage.importer._validate_target(destination)
                                if not self.storage.index.resource(candidate.existing):raise FileNotFoundError(candidate.existing)
                                saved,duplicate=self.storage.importer._accept(candidate.existing,True,os.path.basename(candidate.existing),destination,
                                                                             reposition_duplicate=relocate)
                            self.storage.importer._notify(saved,True,destination)
                        elif isinstance(candidate.source,QImage):saved,duplicate=self.storage.save_image(candidate.source,destination)
                        else:saved,duplicate=self.storage.save_file(candidate.source,strict=True,target=destination)
                        self.result_paths.append(saved);skipped_count+=int(duplicate);saved_count+=int(not duplicate)
                        self.new_resource_count+=int(not duplicate)
                        self.kept_count+=int(decision=='keep' and not duplicate)
                        self._discard_imported_source(candidate.source)
                    except InterruptedError:break
                    except RecoveryWait as exc:self.recovery_waiting=str(exc);break
                    except Exception as exc:
                        self.errors.append(str(exc));failed_count+=1
                        if unit:self.recovery.mark(unit,state='failed')
        except RecoveryWait as exc:self.recovery_waiting=str(exc)
        finally:
            self.outcome=(saved_count,skipped_count,failed_count)
            self._cleanup_temporaries()
        self._emit_result(saved_count, skipped_count, failed_count)

    def _run_operation(self,context):
        context.accepted=[];context.skipped=0
        from services.resource_import import ProgressiveImport
        progressive = isinstance(self.operation, ProgressiveImport)
        before=None if progressive else {r['id'] for r in self.storage.index.resources()}
        failed=0
        def progress(done,total,message=''):
            if self.cancel_event.is_set():raise InterruptedError()
            if message:self.stage.emit(str(message))
            self.progress.emit(done,total+1 if total>0 else 0)
        try:
            if progressive:
                self.result=self.operation.run(progress, self.committed.emit)
            else:
                self.result=self.operation(progress)
        except InterruptedError:pass
        except Exception as exc:
            if not self.cancel_event.is_set():failed=1;self.errors.append(str(exc))
        finally:
            accepted=context.accepted;self.result_paths=list(dict.fromkeys(path for path,_ in accepted))
            self.cancelled_count=context.skipped
            saved=(len({path for path,duplicate in accepted if not duplicate}) if progressive else
                   len({r['id'] for path in self.result_paths if (r:=self.storage.index.resource(path))}-before))
            self.new_resource_count=saved
            duplicates=sum(int(duplicate) for _,duplicate in accepted)
            if isinstance(self.result,dict):
                failed+=self.result.get('skipped',0);self.errors.extend(self.result.get('errors',[]))
            context.job_id='';context.duplicate_resolver=None;context.cancelled=None;context.normalized=None;context.accepted=None;context.skipped=0
        self._emit_result(saved,duplicates,failed)


class FilterState:
    """Unified resource filter state."""

    def __init__(self):
        self.no_tag = False
        self.unclassified = False
        self.is_gif = False
        self.is_static = False
        self.missing = False

    def is_active(self):
        return any((self.no_tag, self.unclassified, self.is_gif, self.is_static, self.missing))


class Placement:
    """Where a content-area action should land.

    `parent` is the container the point belongs to (the deepest visible inline
    node when the point is inside one), `position` is an index into that
    container's canonical content stream, and `anchor` / `after` keep the entry
    the point was measured against. `exact` is False when the visible order no
    longer matches the manual order, in which case callers must append instead
    of writing an index the user never chose.
    """

    __slots__ = ('parent', 'position', 'anchor', 'after', 'exact')

    def __init__(self, parent, position=None, anchor=None, after=False, exact=True):
        self.parent = parent
        self.position = position
        self.anchor = anchor
        self.after = after
        self.exact = exact

    @property
    def append(self):
        return not self.exact or self.position is None

    def resolved_position(self):
        """Canonical insertion index, or None to append."""
        return None if self.append else self.position


from fluent_ui.presentation.surfaces import Surface

class CategorySidebar(Surface):
    """Left navigation hosting the real category node tree."""

    def __init__(self, storage, parent=None):
        super().__init__('navigation', parent, radius=12, edge=False)
        self.storage, self.gallery_view = storage, parent
        self.config = parent.config
        self.setObjectName('CategorySidebar')
        self.setMinimumWidth(172)
        self.setMaximumWidth(420)
        from fluent_ui.presentation.sidebar import build_sidebar
        build_sidebar(self)

    # -- compatibility surface ----------------------------------------
    def refresh_list(self, select_category=None, *, node_id=None):
        """A verified ID need not go through the legacy display-path adapter."""
        if node_id is None:
            node_id = self._as_node_id(select_category)
        self.tree.set_icon_size(self.config.get("sidebar_icon_size", 20) if self.config else 20)
        self.tree.refresh(select=node_id)
        if hasattr(self, 'icons'):
            self.icons.refresh()
            self._update_section_index()

    def update_theme(self):
        self.setStyleSheet(visual.sidebar_style())
        self.tree.viewport().setAutoFillBackground(False)
        self.tree.viewport().setStyleSheet('background:transparent;')
        from PySide6.QtWidgets import QTreeWidgetItemIterator
        from PySide6.QtGui import QIcon
        from fluent_ui.components.node_card import render_node_icon
        rows=QTreeWidgetItemIterator(self.tree);updated={}
        while rows.value():
            item=rows.value();record=self.tree._node_records.get(item.data(0,Qt.UserRole))
            if record and not record.get('icon'):
                item.setIcon(0,QIcon(render_node_icon(None,record,self.tree.iconSize().width())))
            if record:updated[record['id']]=item.icon(0)
            rows+=1
        if hasattr(self,'icons'):
            self.icons.canvas.items=[(key,name,updated.get(key,icon),depth,group) for key,name,icon,depth,group in self.icons.canvas.items]
        self.tree.viewport().update()
        if hasattr(self, 'icons'):
            self.icons.canvas.update()

    def sync_nodes(self, nodes, counts):
        if self.tree.sync_nodes(nodes, counts):
            self.icons.refresh()
            self._update_section_index()

    def apply_presentation(self):
        mode = SidebarPresentationMode(self.config.get('sidebar_mode', 'tree'))
        self.btn_view_mode.setIcon(FIF.TREE_VIEW if mode == SidebarPresentationMode.TREE else FIF.TILES)
        target = '分类树' if mode == SidebarPresentationMode.TREE else '分类图标'
        bind_text(self.btn_view_mode, target, 'setToolTip')
        bind_text(self.btn_view_mode, target, 'setAccessibleName')
        if self.tree.set_icon_size(self.config.get('sidebar_icon_size', 20)):
            self.icons.refresh()
        else:
            self.icons.canvas.relayout()
        self.tree.setVisible(mode == SidebarPresentationMode.TREE)
        self.icons.setVisible(mode == SidebarPresentationMode.CATEGORIZED_ICONS)
        self._update_section_index()

    def toggle_presentation(self):
        mode = 'categorized_icons' if self.config.get('sidebar_mode', 'tree') == 'tree' else 'tree'
        self.set_presentation(mode)

    def set_presentation(self, mode):
        self.config.set('sidebar_mode', mode)
        center = getattr(self.window(), 'setting_interface', None)
        if center is not None:
            center.sync_external_preference('sidebar_mode', mode)
        self.apply_presentation()

    def sync_root(self, count=None):
        if count is not None:
            self.root_count.setText(str(count))
        self.btn_root.setChecked(self.gallery_view.current_node == ROOT)
        bind_text(self.btn_root, t('表情库全部表情 · {value_0} 项').format(value_0=self.root_count.text()), 'setToolTip')
        self.btn_root.setAccessibleName(self.btn_root.toolTip())

    def set_display_sort(self, mode):
        projection = SortProjection.from_display(mode)
        mode = projection.display_mode
        self.config.set('sidebar_sort', projection.value)
        self.tree.set_display_sort(mode)
        self.btn_sort.set_mode(mode)
        self.icons.refresh()
        self._update_section_index()

    def _update_section_index(self):
        if not hasattr(self, 'index_view'):
            return
        projection = self.tree.section_projection
        self.index_view.set_model(SectionIndexModel(projection))
        self.index_view.setVisible(bool(projection.sections))

    def _jump_section(self, section):
        item = self.tree.section_headers.get(section)
        if item is None:
            return
        if self.tree.isVisible():
            self.tree.scrollToItem(item, self.tree.ScrollHint.PositionAtTop)
        else:
            rect = self.icons.canvas.section_headers.get(section)
            if rect is not None:
                self.icons.verticalScrollBar().setValue(rect.top())

    def set_active_category(self, category):
        self.tree.select_node(self._as_node_id(category))

    def _as_node_id(self, value):
        if not value or value in ("全部表情", "全部资源"):
            return ALL_RESOURCES
        if value == ROOT or value in self.tree._node_records:
            return value
        labels = self.storage.category_labels()
        if value in labels:
            return labels[value]
        return value

    # -- navigation ----------------------------------------------------
    def _on_node_selected(self, node_id):
        if self.gallery_view:
            self.gallery_view.set_node(node_id)

    def _on_node_reparented(self, node_id, parent_id, position):
        self._on_nodes_dropped([node_id], parent_id, position)

    def _on_nodes_dropped(self, node_ids, parent_id, position, *, target=None):
        ids = tuple(node_ids)
        if not ids:
            return False
        anchored = target is not None and target.placement in (INSERT_BEFORE, INSERT_AFTER)
        anchor = target.target_id if anchored else None
        after = anchored and target.placement == INSERT_AFTER
        if target is not None and target.placement == APPEND:
            position = None
        def apply(outcome):
            reordered, parents = outcome
            self.storage._drag_order_completed(reordered, 'node')
            if parents:
                self._project_nodes_dropped(ids, parent_id, parents)
            return bool(parents)
        return self.gallery_view._submit_sort(
            lambda index, cancel: index.move_nodes(ids, parent_id, position, report_parents=True,
                                                   anchor=anchor, after=after, cancelled=cancel),
            apply, t('无法移动分类'), is_change=lambda outcome: bool(outcome[1]))

    def _project_nodes_dropped(self, node_ids, parent_id, changed_parents):
        self.tree.patch_nodes(node_ids, parent_id)
        counts = self.storage.node_counts(changed_parents)
        self.tree.patch_direct_counts(counts)
        self.icons.refresh()
        self._update_section_index()
        gallery = self.gallery_view
        scope = getattr(gallery, 'active_view_node', gallery.current_node)
        if scope != gallery.content_scope_node():
            gallery.set_node(gallery.current_node, force=True)
        else:
            gallery.refresh_content_incremental(reason='structure', parents=changed_parents,
                                                counts=counts, partial_counts=True)
        return True

    def _on_resources_dropped(self, node_id, paths, global_pos, sources=None):
        if self.gallery_view:
            return self.gallery_view.request_resource_drop(paths, node_id, global_pos=global_pos, sources=sources)
        return False

    def _on_files_dropped(self, node_id, paths):
        if self.gallery_view:
            self.gallery_view.import_paths_to(paths, node_id)

    def _error(self, title, content):
        if self.gallery_view:
            self.gallery_view.show_error(title, content)

    # -- node operations ----------------------------------------------
    def create_node(self, parent_id, position=None):
        name, ok = dialogs.prompt_text(
            self.window(), t("新建分类"), t("分类名称"), "",
            hint=t("分类是逻辑关系，不会创建或移动磁盘目录。"), code="NODE/NEW")
        if not ok or not name.strip():
            return
        try:
            self.storage.create_node(name.strip(), parent_id or ALL_RESOURCES,
                                     position=position)
        except ValueError as exc:
            self._error("创建失败", str(exc))
            return
        self.refresh_list(self.tree.current_node_id)
        if self.gallery_view:
            self.gallery_view.refresh_content_incremental(reason='create_node')
            self.gallery_view.show_success(t("分类已创建"), name.strip(), quiet=True)

    def rename_node(self, node_id):
        node = self.storage.node(node_id)
        if not node or node_id == ROOT:
            return
        from fluent_ui.components import browse_focus
        with browse_focus.modal_edit(self.window()):
            name, ok = dialogs.prompt_text(self.window(), t("重命名分类"), t("分类名称"), node["name"], ok_text=t('重命名'),code="NODE/RENAME")
        if not ok or not name.strip() or name.strip() == node["name"]:
            return
        try:
            self.storage.rename_node(node_id, name.strip())
        except ValueError as exc:
            self._error("重命名失败", str(exc))
            return
        self.refresh_list(self.tree.current_node_id)
        if self.gallery_view:
            self.gallery_view.refresh_content_incremental(reason='rename_node')

    def set_node_icon(self, node_id):
        if not self.storage.index.node(node_id):
            return
        menu = RoundMenu(parent=self)
        action_emoji = translated(Action, "使用 Emoji 图标", parent=menu)
        action_emoji.triggered.connect(lambda: self._set_emoji_icon(node_id))
        menu.addAction(action_emoji)
        action_image = translated(Action, "使用本地表情…", parent=menu)
        action_image.triggered.connect(lambda: self._set_image_icon(node_id))
        menu.addAction(action_image)
        menu.addSeparator()
        action_reset = translated(Action, "恢复默认图标", parent=menu)
        action_reset.triggered.connect(lambda: self._reset_icon(node_id))
        menu.addAction(action_reset)
        menu.exec(QCursor.pos())

    def _set_emoji_icon(self, node_id):
        current = (self.storage.node(node_id) or {}).get("icon", "")
        text, ok = dialogs.prompt_text(self.window(), t("分类图标"), t("输入一个 Emoji"), current, code="NODE/ICON")
        if ok:
            self.storage.set_node_icon(node_id, text.strip())
            self._refresh_node_icon(node_id)

    def _set_image_icon(self, node_id):
        path, _ = QFileDialog.getOpenFileName(
            self.window(), t("选择分类图标"), "", t("表情 (*.png *.jpg *.jpeg *.gif *.webp *.bmp)"))
        if not path:
            return
        from services.image_frames import is_animated
        if is_animated(path):
            dialog = dialogs.FramePickerDialog(self.window(), self.storage, path,
                on_apply=lambda frame: self.storage.set_node_icon(node_id, path, frame=frame, crop=dialog.preview.crop),
                title='选择分类图标帧')
            if not dialog.exec():
                return
        else:
            self.storage.set_node_icon(node_id, path)
        self._refresh_node_icon(node_id)

    def _reset_icon(self, node_id):
        self.storage.set_node_icon(node_id, "")
        self._refresh_node_icon(node_id)

    def _refresh_node_icon(self, node_id):
        self.refresh_list(self.tree.current_node_id)
        if self.gallery_view:
            parent = (self.storage.node(node_id) or {}).get('parent_id') or ROOT
            self.gallery_view.refresh_content_incremental(reason='node_icon', parents={parent})

    def _parent_of(self, node_id):
        node = self.storage.node(node_id)
        return (node or {}).get('parent_id') or ALL_RESOURCES

    def _sibling_slot(self, node_id, mode):
        """Insertion index next to `node_id` among its siblings."""
        siblings = [entry['id'] for entry in self.storage.entries_of(self._parent_of(node_id))
                    if entry['kind'] == 'node']
        try:
            index = siblings.index(node_id)
        except ValueError:
            return None
        return index + (1 if mode == 'after' else 0)

    def import_folder_as_node(self, parent_id):
        directory = QFileDialog.getExistingDirectory(self.window(), t("选择要导入为分类的文件夹"), "")
        if not directory:
            return
        if self.gallery_view:
            self.gallery_view.import_paths_to([directory], parent_id or ALL_RESOURCES)

    def delete_node(self, node_id):
        index = self.storage.index
        node = index.node(node_id)
        if not node or node_id == ROOT:
            return
        stats = self.storage.node_counts((node_id,))[node_id]
        gallery = self.gallery_view
        old_scope = gallery.content_scope_node() if gallery else None
        confirmed = dialogs.confirm(
            self.window(), t("删除分类"),
            t('删除分类“{value_0}”？').format(value_0=node['name']),
            ok_text=t("删除"), danger=True, code="NODE/DELETE",
            hint=(t('分类本身将被删除，表情文件不会删除。\n其下 {child_count} 个子分类将提升到上一级。\n直接属于该分类的 {emote_count} 张表情将移出分类。').format(child_count=stats['children'], emote_count=stats['resources'])))
        if (not confirmed or index is not self.storage.index
                or getattr(self.storage, '_library_switching', False)):
            return
        import sqlite3
        try:
            parent = self.storage.delete_node(node_id, report_parent=True)
        except CategoryPromotionConflict as exc:
            self._error(t("无法删除分类"), t("上一级已存在同名分类“{name}”，子分类无法提升。原分类和表情均未改动。").format(name=str(exc)))
            return
        except sqlite3.Error as exc:
            self._error(t("无法删除分类"), str(exc))
            return
        if not parent:
            return
        nodes = index.nodes()
        counts = self.storage.node_counts()
        self.sync_nodes(nodes, counts)
        if gallery:
            if gallery.current_node == node_id:
                gallery.set_node(ALL_RESOURCES)
            elif old_scope == node_id:
                gallery.set_node(gallery.current_node, force=True)
            else:
                gallery.refresh_content_incremental(reason='delete_node', parents={parent},
                                                    nodes=nodes, counts=counts)
            gallery.show_success(t("分类已删除"), quiet=True)

    def export_node(self, node_id):
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QDesktopServices
        from fluent_ui.components.feedback import feedback_for
        from services.exchange_export import ExchangeExportService
        from services.export_control import ExportCancelled
        from fluent_ui.components.exchange_task_dialog import run_exchange_task
        node = self.storage.node(node_id)
        directory = QFileDialog.getExistingDirectory(self.window(), t('导出“{value_0}”到').format(value_0=node['name']), "")
        if not directory:
            return
        target = os.path.join(directory, node["name"] + ".zip")
        storage = self.storage
        service = ExchangeExportService(storage=storage)
        host = feedback_for(self.window())

        def export(progress, cancel):
            descendants = {node['id'] for node in storage.index.subtree(node_id)}
            categories = [label for label, key in storage.category_labels().items() if key in descendants]
            return service.export_zip(target, categories, progress, cancel_check=cancel)

        try:
            manifest = run_exchange_task(self.window(), "正在导出分类", export, cancellable=True)
            skipped = manifest.get('skipped', ())
            content = target
            if skipped:
                content += '\n' + t('有 {count} 个文件未能导出（如格式不支持或读取失败）。').format(count=len(skipped))
            host.notice(t('导出完成'), content, warning=bool(skipped), action_text=t('打开所在文件夹'),
                        action=lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(os.path.abspath(directory))))
        except ExportCancelled:
            host.notice(t('导出已停止'), t('未完成的临时文件已清理，原有目标文件保持不变。'))
        except Exception as exc:
            self._error("导出失败", str(exc))

    def _show_node_menu(self, node_id, global_pos, mode='into'):
        menu = RoundMenu(parent=self)
        action_open = translated(Action, "打开", parent=menu)
        action_open.triggered.connect(lambda: (self.tree.select_node(node_id), self._on_node_selected(node_id)))
        menu.addAction(action_open)
        menu.addSeparator()

        if mode in ('before', 'after'):
            # Right-clicking the gap above or below a row means "a sibling
            # here", not "a child of this category".
            sibling = translated(
                Action, '在此新建同级分类' if mode == 'before' else '在下方新建同级分类',
                parent=menu)
            sibling.triggered.connect(
                lambda: self.create_node(self._parent_of(node_id), position=self._sibling_slot(node_id, mode)))
            menu.addAction(sibling)

        action_child = translated(Action, "新建子分类", parent=menu)
        action_child.triggered.connect(lambda: self.create_node(node_id))
        menu.addAction(action_child)

        action_rename = translated(Action, "重命名…", parent=menu)
        action_rename.triggered.connect(lambda: self.rename_node(node_id))
        menu.addAction(action_rename)

        action_icon = translated(Action, "设置分类图标…", parent=menu)
        action_icon.triggered.connect(lambda: self.set_node_icon(node_id))
        menu.addAction(action_icon)

        action_import = translated(Action, "导入文件夹到此处…", parent=menu)
        action_import.triggered.connect(lambda: self.import_folder_as_node(node_id))
        menu.addAction(action_import)

        menu.addSeparator()
        action_export = translated(Action, "导出此分类为表情合集…", parent=menu)
        bind_text(action_export, '导出此分类及所有子分类中的表情。', 'setToolTip')
        action_export.triggered.connect(lambda: self.export_node(node_id))
        menu.addAction(action_export)

        menu.addSeparator()
        action_delete = translated(Action, "删除分类", parent=menu)
        action_delete.triggered.connect(lambda: self.delete_node(node_id))
        menu.addAction(action_delete)
        menu.exec(global_pos)

    def _show_root_menu(self, global_pos):
        menu = RoundMenu(parent=self)
        action_new = translated(Action, "新建根级分类", parent=menu)
        action_new.triggered.connect(lambda: self.create_node(ALL_RESOURCES))
        menu.addAction(action_new)
        action_import = translated(Action, "导入文件夹为分类…", parent=menu)
        action_import.triggered.connect(lambda: self.import_folder_as_node(ALL_RESOURCES))
        menu.addAction(action_import)
        menu.exec(global_pos)


class GalleryInterface(QWidget, CatalogPreviewSource):
    """Library view: left node tree + right mixed content grid."""

    setting_requested = Signal()
    exchange_requested = Signal()
    similarity_requested = Signal()
    qq_requested = Signal()
    tg_requested = Signal()
    about_requested = Signal()
    hide_after_paste_requested = Signal()
    send_finished = Signal(object)
    representative_changed = Signal(str)
    location_read = Signal(object, object)
    projection_read = Signal(object, object)
    frequent_read = Signal(object, object)
    recent_read = Signal(object, object)
    statistics_read = Signal(object, object)

    def __init__(self, storage_service, clipboard_service, config_service, parent=None, *, send_target_service=None, defer_background=False):
        super().__init__(parent=parent)
        from concurrent.futures import ThreadPoolExecutor
        self._location_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='Gallery read')
        # No slow statistics read can delay a later category or Recent read.
        self._statistics_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='Gallery statistics')
        self._location_future = self._statistics_future = None
        self._visible_count_context = self._visible_tag_context = None
        self.statistics_read.connect(self._apply_statistics_read, Qt.QueuedConnection)
        self._resource_lens = None
        self._frequent_entries = None
        self._frequent_future = None
        self._frequent_again = False
        self._recent_ids = ()
        self._recent_future = None
        self._recent_again = False
        self.recent_read.connect(self._apply_recent_read, Qt.QueuedConnection)
        self.frequent_read.connect(self._apply_frequent_read, Qt.QueuedConnection)
        self.location_read.connect(self._apply_location_read, Qt.QueuedConnection)
        self.projection_read.connect(self._apply_projection_read, Qt.QueuedConnection)
        QApplication.instance().aboutToQuit.connect(self.stop_location_reads)
        self._defer_background = defer_background
        self.storage = storage_service
        self.clipboard = clipboard_service
        self.config = config_service
        self.send_target_service = send_target_service or SendTargetService(self)
        self.last_send_result = None
        from fluent_ui.components.pointer_projection import PointerProjectionGate
        self._pointer_projection = PointerProjectionGate(self)
        self._send_visibility_epoch = 0
        self.setObjectName("GalleryInterface")

        self._view_state_key = os.path.normcase(os.path.abspath(self.storage.library_root))
        self._saved_view_state = self.config.get('library_view_states', {}).get(self._view_state_key, {})
        self._legacy_expanded_nodes = set(self._saved_view_state.get('inline_expanded', []))
        self._expanded_by_scope = {key: set(value) for key, value in self._saved_view_state.get('inline_expanded_by_scope', {}).items()}
        # Session position is restored from the saved working state; the
        # *transient* side of a session (search, filter, management mode,
        # selection) is deliberately not, and starts clean on every launch.
        self._pending_position = (self._decode_anchor(self._saved_view_state.get('gallery_anchor')), 0)
        self._location_anchors = dict(self._saved_view_state.get('gallery_anchors', {}))
        # The saved scroll is kept separately from the live one: the tree is
        # rebuilt during start-up and would otherwise overwrite it before the
        # window has a scroll range to restore it into.
        self._saved_sidebar_scroll = self._saved_view_state.get('sidebar_scroll')
        self._sidebar_scroll = self._saved_sidebar_scroll or 0
        self._selection_parents = {}
        self.return_child_hint = None  # transient, one-shot; never part of Session
        self.current_node = self._saved_view_state.get('location', ALL_RESOURCES)
        if not self.storage.index.node(self.current_node):
            self.current_node = ALL_RESOURCES
        self.active_view_node = self._saved_view_state.get('active_relative_view_node_id', self.current_node)
        if self.content_scope_node() != self.active_view_node:
            self.active_view_node = self.current_node
            self._pending_position = (self._decode_anchor(self._location_anchors.get(self.current_node)), 0)
        self._activate_inline_scope()
        self.current_category = "全部表情"
        self.search_keyword = ""
        self.search_scope = 'all' if self.config.get('gallery_search_scope') == 'all' else 'here'
        self.filter_state = FilterState()
        self.active_tags = set()
        self.mode = "normal"
        self.is_selection_mode = False
        self.selected_keys = set()
        self._last_clicked_key = None
        self._shift_anchor = None
        self._shift_touched = set()
        self._inbox_scanning = False
        self._last_cleanup_time = 0

        self._responsive_layout_timer = QTimer(self)
        self._responsive_layout_timer.setSingleShot(True)
        self._responsive_layout_timer.setInterval(0)
        self._responsive_layout_timer.timeout.connect(self._trigger_responsive_layout)

        from fluent_ui.components.gallery_model import GalleryEntryModel
        self.entry_model = GalleryEntryModel(self.storage)
        self.tag_model = TagModel(self.storage)
        self._entries = []
        # Signature of the view the current cards were built for; an incremental
        # update is only valid while it is unchanged.
        self._view_signature_at_build = None
        self._rendered_location = None
        self._display_mode = "mixed"
        # Manual order is canonical; a display sort is temporary and never
        # writes back, so position-level actions must fall back to append.
        # Library-local node identities own display order. The old global
        # resource_sort remains readable by old versions, but never seeds all nodes.
        valid_modes={mode.value for mode in ResourceSort}
        raw_sorts=self._saved_view_state.get('content_sorts',{})
        self._content_sorts={key:value for key,value in raw_sorts.items()
                             if isinstance(key,str) and isinstance(value,str) and value in valid_modes} if isinstance(raw_sorts,dict) else {}
        self.content_sort = self._sort_for_node(self.content_scope_node())
        self._loaded_count = 0
        self._is_loading = False
        self._target_load_count = 0
        self._all_card_widgets = []
        self._import_info_bar = None
        self.LAYOUT_TOP_MARGIN = 16
        self.LAYOUT_SPACING = 10

        self._init_ui()
        QApplication.clipboard().dataChanged.connect(self._refresh_paste_availability)
        QApplication.instance().applicationStateChanged.connect(self._on_application_state_changed)
        self._refresh_paste_availability()

        self.preview_popup = HoverPreviewPopup(self)
        self.preview_controller = HoverPreviewController(
            self, self.preview_popup, self.scroll_area.viewport(), parent=self)
        self.feedback_host.obstruction_changed.connect(self.preview_controller.cancel)
        self.apply_preview_position()
        self.preview_controller.set_delay(self.config.get("preview_delay", 500))

        self.focus_timer = QTimer(self)
        self.focus_timer.timeout.connect(self.track_active_window)
        self.focus_timer.start(500)

        self.import_thread = None
        self.setAcceptDrops(True)
        self.category_tabs.setAcceptDrops(True)
        self.category_tabs.installEventFilter(self)
        self._tab_drop_feedback = DropFeedback(self.category_tabs)
        self._tab_drag_session = None
        self._tab_hover_node = None
        self._tab_hover_timer = QTimer(self)
        self._tab_hover_timer.setSingleShot(True)
        self._tab_hover_timer.setInterval(HOVER_EXPAND_MS)
        self._tab_hover_timer.timeout.connect(self._activate_drag_tab)

        self._lazy_load_timer = QTimer(self)
        self._lazy_load_timer.setSingleShot(True)
        self._lazy_load_timer.timeout.connect(self._apply_lazy_loading)

        self.sidebar.tree.itemExpanded.connect(lambda _: self._save_view_state())
        self.sidebar.tree.itemCollapsed.connect(lambda _: self._save_view_state())
        # Tracked in memory: writing the session file on every wheel tick would
        # turn scrolling the sidebar into a stream of disk writes.
        self.sidebar.tree.verticalScrollBar().valueChanged.connect(self._remember_sidebar_scroll)
        # The restored ID was already resolved by index.node. The cold tree
        # has no cached nodes yet; treating this ID as a legacy label would
        # scan every category just to pass exactly the same ID downstream.
        self.sidebar.refresh_list(node_id=self.current_node)
        self._load_location()
        self.storage.availability.changed.connect(self._availability_changed)
        self.storage.availability.scan_failed.connect(self._availability_scan_failed)
        QApplication.instance().aboutToQuit.connect(self.storage.availability.stop)
        self.storage.recent_changed.connect(self._recent_changed)
        self.storage.usage_changed.connect(self._usage_changed)
        from services.ocr_service import ocr_service
        self.ocr=ocr_service(self.storage,start=not self._defer_background)
        self._ocr_paths=set()
        self._ocr_refresh_timer=QTimer(self)
        self._ocr_refresh_timer.setSingleShot(True);self._ocr_refresh_timer.setInterval(600)
        self._ocr_refresh_timer.timeout.connect(self._refresh_ocr_results)
        self.ocr.text_changed.connect(self._ocr_text_changed)
        self.ocr.control_failed.connect(self.show_error)
        from fluent_ui.components.import_queue import import_queue
        self.imports=import_queue(self.storage)
        self._task_refresh_timer=QTimer(self);self._task_refresh_timer.setSingleShot(True);self._task_refresh_timer.setInterval(80)
        self._task_refresh_timer.timeout.connect(self._sync_background_tasks)
        self.imports.changed.connect(self._schedule_task_refresh)
        self.ocr.changed.connect(self._schedule_task_refresh)
        self.imports.resources_committed.connect(self._queued_resources_committed)
        from services.task_recovery import ImportCheckpoint
        self._dismissed_recovery_notices=ImportCheckpoint.dismissed_notifications(self.storage.index)
        self.imports.restore(self)
        self._delete_worker = None
        QApplication.instance().aboutToQuit.connect(self._wait_for_deletion)
        from services.backup_service import backup_service
        self.backups=backup_service(self.storage,self,self.feedback_host,start=not self._defer_background)
        self._schedule_task_refresh()
        visual.theme.changed.connect(self.refresh_theme)
        i18n_engine.language_changed.connect(self.refresh_texts)

    # ==================================================================
    # UI construction
    # ==================================================================
    def _schedule_task_refresh(self, *_):
        self._task_refresh_timer.start()

    def _init_ui(self):
        from fluent_ui.presentation.workbench import build_workbench
        build_workbench(self)

    def _apply_splitter_style(self):
        """The sidebar divider keeps its 10px hit area; this only marks it.

        The width persistence, the stretch factors and the splitter itself are
        untouched -- a wider invisible handle with no feedback just reads as a
        dead gap between two panels.
        """
        sheet="QSplitter::handle { background: transparent; }"
        if self.splitter.styleSheet()!=sheet:self.splitter.setStyleSheet(sheet)


    def _refresh_paste_availability(self):
        self.btn_paste.button.setEnabled(bool(self.clipboard.has_importable_data(self.storage.SUPPORTED_FORMATS)))

    def _on_application_state_changed(self, state):
        if state == Qt.ApplicationActive:
            self._refresh_paste_availability()


    def _pick_import_files(self):
        paths, _ = QFileDialog.getOpenFileNames(self, t("导入表情"), "", t("表情 (*.png *.apng *.jpg *.jpeg *.gif *.webp *.bmp *.tiff *.tgs *.webm)"))
        if paths:
            self.import_paths_to(paths, self.content_scope_node())

    def _build_context_strip(self):
        self.context_strip = QWidget(self.right_container)
        self.context_strip.setObjectName("ContextStrip")
        self.context_strip.setFixedHeight(32)
        self.context_strip.setStyleSheet(visual.strip_style())
        outer = QHBoxLayout(self.context_strip)
        outer.setContentsMargins(14, 3, 14, 3)
        outer.setSpacing(8)

        self.chip_area = QScrollArea(self.context_strip)
        self.chip_area.setWidgetResizable(True)
        self.chip_area.setFrameShape(QFrame.NoFrame)
        self.chip_area.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.chip_area.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.chip_area.setStyleSheet("QScrollArea { border: none; background: transparent; }")
        self.chip_container = QWidget()
        self.chip_container.setStyleSheet("background: transparent;")
        self.chip_layout = QHBoxLayout(self.chip_container)
        self.chip_layout.setContentsMargins(0, 0, 0, 0)
        self.chip_layout.setSpacing(6)
        self.chip_area.setWidget(self.chip_container)
        outer.addWidget(self.chip_area, stretch=1)

        self.content_pane.content_layout.addWidget(self.context_strip)

    def _build_grid(self):
        self.scroll_area = QScrollArea(self.right_container)
        self.scroll_area.setWidgetResizable(False)
        self.scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        # Keep the narrow vertical gutter even when the content fits. A dock
        # animation can cross the overflow threshold; AsNeeded changes the
        # viewport width and shifts every centered resource row sideways.
        self.scroll_area.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOn)
        self.scroll_area.setStyleSheet("QScrollArea { border: none; background-color: transparent; }")
        self.grid_container = QWidget()
        self.grid_container.setAcceptDrops(True)
        self.grid_container.installEventFilter(self)
        self.grid_container.setObjectName("GalleryGrid")
        self.grid_container.setStyleSheet("QWidget#GalleryGrid { background: transparent; }")
        self.scroll_area.setWidget(self.grid_container)
        self.scroll_area.viewport().setAcceptDrops(True)

        # Empty content belongs to the visible resource area, not to the
        # scrollable card canvas. Its layout follows viewport/dock geometry
        # even when the Gallery widget itself receives no resize event.
        self.empty_state = QWidget(self.scroll_area.viewport())
        self.empty_state.setProperty("galleryDropSurface", True)
        self.empty_state.setAcceptDrops(True)
        self.empty_state.installEventFilter(self)
        viewport_layout = QVBoxLayout(self.scroll_area.viewport())
        viewport_layout.setContentsMargins(0, 0, 0, 0)
        viewport_layout.addWidget(self.empty_state)
        empty_layout = QVBoxLayout(self.empty_state)
        empty_layout.setContentsMargins(24, 20, 24, 20)
        empty_layout.setSpacing(12)
        empty_layout.addStretch()
        self.placeholder = KeycapLabel("", self.empty_state)
        self.placeholder.setWordWrap(True)
        self.placeholder.setAlignment(Qt.AlignCenter)
        self.placeholder.setProperty("role", "data")
        empty_layout.addWidget(self.placeholder)
        self.empty_import_button=translated(PushButton,'导入表情',self.empty_state)
        self.empty_import_button.setFixedHeight(32)
        self.empty_import_button.clicked.connect(lambda:self._pick_import_files())
        self.empty_import_button.hide()
        empty_layout.addWidget(self.empty_import_button, 0, Qt.AlignHCenter)
        empty_layout.addStretch()
        self.empty_state.hide()

        # Right-clicking the empty content area is the position-aware entry for
        # the level being viewed; cards keep their own menus.
        #
        # The handler is attached to the grid container as well as the viewport:
        # the grid fills the viewport, so it is the widget actually under the
        # cursor in the empty area, and its default context-menu policy does not
        # forward the event to the viewport. Without this the menu never opens.
        for surface in (self.scroll_area.viewport(), self.grid_container, self.empty_state):
            surface.setContextMenuPolicy(Qt.CustomContextMenu)
            surface.customContextMenuRequested.connect(
                lambda position, surface=surface: self.show_content_menu(position, surface))

        self.workspace_layout.addWidget(self.scroll_area, stretch=1)
        from fluent_ui.components.virtual_gallery import VirtualGallery
        self.renderer = VirtualGallery(self)
        from fluent_ui.components.new_resource_markers import NewResourceMarkers
        self.new_markers = NewResourceMarkers(self)
        # One indicator for the whole content area, owned here and only ever
        # moved: drawing the drop target never touches the real layout.
        self.drop_feedback = DropFeedback(self.grid_container)
        self.drop_cancel_zone = DropCancelZone(self.scroll_area.viewport(),
            bounds_provider=self.available_gallery_rect,
            thumbnail_size_provider=lambda:self.config.get('thumbnail_size',120))
        self.drop_cancel_zone.entered.connect(self._clear_drop)
        self.drop_scroller = EdgeAutoScroller(self.scroll_area)
        self._drop_target = INVALID_TARGET

    def _build_tag_panel(self):
        """The single tag foreground stays inside the gallery viewport.

        Search/tabs/commands and scrollbars are outside its coverage. The
        workspace keeps its geometry while the foreground extent changes.
        """
        self.tag_panel = TagPanel(self.tag_model, self.config, self.content_pane)
        self.tag_panel_host = TagPanelHost(self.workspace, self.tag_panel, self.config, self.content_pane, viewport=self.scroll_area.viewport())
        self.content_pane.content_layout.addWidget(self.tag_panel_host, 1)
        self.tag_panel_host.occlusion_changed.connect(self._tag_overlay_changed)
        self.tag_panel.tags_changed.connect(self._on_tags_changed)
        self.tag_panel.filter_requested.connect(self._toggle_tag)
        self.tag_panel.commit_resource_drop = self.apply_tag_to_paths
        self.tag_panel.message_requested.connect(self._on_tag_panel_message)
        flow = self.tag_panel.flow
        flow.manual_required.connect(lambda: self.feedback_host.hint(
            t('标签顺序')+'\n'+t('切换到手动顺序后可调整顺序'), self.tag_panel.btn_sort,
            owner=flow._drag_session))
        flow.drag_hint_cleared.connect(lambda owner: self.feedback_host.clear_hint(owner))

    def show_content_menu(self, position, source=None):
        """Position-aware menu for the empty content area.

        Right-clicking a specific spot means "do it here", so both actions take
        the same placement. Cards and nodes keep their own menus; only real
        gaps reach this one. `position` arrives in the emitting widget's
        coordinates, so it is converted once and used for both the placement and
        the popup location.
        """
        source = source if source is not None else self.scroll_area.viewport()
        position = source.mapTo(self, position)
        placement = self.placement_at(position)
        menu = RoundMenu(parent=self)
        paste = translated(Action, '粘贴到此处' if placement.exact else '粘贴到当前分类',
                           parent=menu)
        paste.setIcon(FIF.PASTE)
        paste.triggered.connect(lambda: self.paste_into(placement))
        menu.addAction(paste)

        node = translated(Action, '在此新建分类' if placement.exact else '在当前分类新建分类',
                          parent=menu)
        node.setIcon(FIF.NEW_CATEGORY)
        node.triggered.connect(lambda: self.create_node_here(placement))
        menu.addAction(node)

        if not placement.exact:
            menu.addSeparator()
            hint = translated(Action, '当前为搜索或临时排序，将添加到分类末尾', parent=menu)
            hint.setEnabled(False)
            menu.addAction(hint)
        menu.exec(self.mapToGlobal(position))

    def _exact_placement_available(self):
        """Whether the visible order still maps onto the canonical manual order.

        Search results and a temporary display sort reorder what is on screen
        without touching content.position, so a point in that layout no longer
        names a manual insertion slot. Filters keep the canonical order, so
        they do not affect placement.
        """
        return not self.search_keyword.strip() and self.content_sort == 'manual'

    def placement_at(self, position):
        """Resolve a content-area point into an insertion placement.

        Measured from the rendered layout only -- the nearest visible card, its
        container and its canonical index -- so it costs nothing on a large
        library and naturally lands inside a nested inline node when the point
        is inside one.
        """
        exact = self._exact_placement_available()
        entry, after = self._nearest_entry(position)
        if entry is None or self._below_last_card(position):
            # The empty area under the last row reads as "at the end", not as
            # "next to whichever card happens to be closest".
            return Placement(self.content_scope_node(), None, entry, False, exact)
        return Placement(entry['_parent'] or self.content_scope_node(),
                         entry['position'] + bool(after), entry, after, exact)

    def _below_last_card(self, position):
        view_pos = self.grid_container.mapFrom(self, position)
        return bool(self.renderer.index.rects) and view_pos.y() > self.renderer.index.rects[-1].bottom()

    def create_node_here(self, placement=None):
        """Create a node at the placement; in ALL_RESOURCES that is a root node."""
        if placement is None:
            placement = Placement(self.content_scope_node(), None, None, False,
                                  self._exact_placement_available())
        self.sidebar.create_node(placement.parent or self.content_scope_node(),
                                 position=placement.position if placement.exact else None)

    def _build_command_bar(self):
        self.command_bar = QWidget(self.content_pane)
        self.command_bar.setObjectName("CommandBar")
        self.command_bar.setFixedHeight(50)
        self.command_bar.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.command_bar.setStyleSheet(visual.command_bar_style())
        layout = QHBoxLayout(self.command_bar)
        layout.setContentsMargins(12, 0, 12, 0)
        layout.setSpacing(4)

        self.selected_count_label = BodyLabel(self.command_bar)
        self.selected_count_label.setObjectName("CommandCount")
        layout.addWidget(self.selected_count_label)

        self.btn_select_all = translated(PushButton, "全选当前结果", self.command_bar)
        bind_text(self.btn_select_all, "全选当前结果", 'setToolTip')
        self.btn_select_all.clicked.connect(self.select_all_cards)
        layout.addWidget(self.btn_select_all)
        layout.addSpacing(12)

        self.btn_add_to = translated(PushButton, "加入分类", self.command_bar)
        self.btn_add_to.clicked.connect(lambda: self._batch_assign(copy=True))
        layout.addWidget(self.btn_add_to)

        self.btn_move_to = translated(PushButton, "移动到分类", self.command_bar)
        self.btn_move_to.clicked.connect(lambda: self._batch_assign(copy=False))
        layout.addWidget(self.btn_move_to)

        self.btn_tags = translated(PushButton, "编辑标签", self.command_bar)
        self.btn_tags.clicked.connect(self._batch_tags)
        layout.addWidget(self.btn_tags)

        self.btn_arrange = DropDownButton(self.command_bar)
        bind_text(self.btn_arrange, '调整位置', 'setText')
        bind_text(self.btn_arrange, '调整所选内容在来源分类中的手动顺序；搜索或临时排序时不可用。', 'setToolTip')
        self.arrange_menu = RoundMenu(parent=self.btn_arrange)
        for label, front in (('移到最前', True), ('移到最后', False)):
            action = translated(Action, label, parent=self.arrange_menu)
            action.triggered.connect(lambda checked=False, front=front: self._move_selection_extreme(front))
            self.arrange_menu.addAction(action)
        self.btn_arrange.setMenu(self.arrange_menu)
        layout.addWidget(self.btn_arrange)
        layout.addStretch()

        self.btn_more = translated(PushButton, "更多", self.command_bar)
        bind_text(self.btn_more, "更多资源操作", 'setToolTip')
        self.btn_more.clicked.connect(self._show_more_menu)
        layout.addWidget(self.btn_more)

        self.btn_delete = translated(PushButton, FIF.DELETE, "删除资源", self.command_bar)
        self.btn_delete.clicked.connect(self._batch_delete)
        layout.addWidget(self.btn_delete)

        self.btn_exit_mode = translated(PushButton, "完成", self.command_bar)
        bind_text(self.btn_exit_mode, '完成', 'setToolTip')
        self.btn_exit_mode.clicked.connect(self.finish_selection)
        layout.addWidget(self.btn_exit_mode)

        self._organization_buttons = (self.btn_add_to, self.btn_move_to, self.btn_tags, self.btn_arrange)
        for button in (self.btn_select_all, *self._organization_buttons, self.btn_more, self.btn_delete, self.btn_exit_mode):
            # Reuse the existing Softframe input/focus/hover painter, with a
            # flat surface rather than an independent capsule for each action.
            button.ghost = True
            button.setFixedHeight(visual.COMPACT_CONTROLS.action_extent)
            button.setIconSize(QSize(16, 16))
            button.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self._selection_overflow = False
        self._overflow_buttons = ()
        self.btn_delete.setProperty('role', 'danger')
        self.content_pane.content_layout.addWidget(self.command_bar)
        self.command_bar.installEventFilter(self)
        self.command_bar.hide()

    def _layout_selection_actions(self):
        layout = self.command_bar.layout()
        required = (layout.contentsMargins().left() + layout.contentsMargins().right()
                    + sum(w.sizeHint().width() for w in
                          (self.selected_count_label, self.btn_select_all, *self._organization_buttons,
                           self.btn_more, self.btn_delete, self.btn_exit_mode))
                    + layout.spacing() * 8 + 12)
        overflow = []
        # Lower frequency actions overflow first, keeping the remaining primary
        # operations in their original order. One menu owns all overflow.
        for button in reversed(self._organization_buttons):
            if required <= self.command_bar.width():
                break
            overflow.append(button)
            required -= button.sizeHint().width() + layout.spacing()
        self._overflow_buttons = tuple(overflow)
        self._selection_overflow = bool(overflow)
        for button in self._organization_buttons:
            button.setVisible(button not in overflow)

    # ==================================================================
    # Library selection
    # ==================================================================
    def _choose_library(self):
        # Preserve the old entry without a second, immediate-write selection path.
        self.window().show_settings()
        center=self.window().settings_window.center
        center._select_page(3);center._show_tab(0);center._choose_library()

    # ==================================================================
    # Navigation and content pipeline
    # ==================================================================
    def content_scope_node(self):
        """The only content target: location itself or one valid direct child."""
        active = getattr(self, 'active_view_node', self.current_node)
        if active == self.current_node:
            return self.current_node
        node = self.sidebar.tree._node_records.get(active) if hasattr(self, 'sidebar') else self.storage.index.node(active)
        if self.current_node != ALL_RESOURCES and node and node.get('parent_id') == self.current_node:
            return active
        return self.current_node

    def _activate_inline_scope(self):
        # Each content projection owns its disclosure state. A relative tab
        # never opens the corresponding Node in its parent's projection.
        scope = self.content_scope_node()
        self._expanded_nodes = self._expanded_by_scope.setdefault(scope, set(self._legacy_expanded_nodes))

    def set_relative_view(self, node_id):
        self.renderer.loader.animation_backfill.yield_to_foreground()
        if node_id not in self._tab_nodes or node_id == self.content_scope_node():
            return
        self.active_view_node = node_id
        self._activate_inline_scope()
        self._load_content_sort()
        self._search_timer.stop()
        self.finish_selection()
        self._load_location(location_anchor=self._decode_anchor(self._location_anchors.get(node_id)))
        self._save_view_state()

    def _view_state_is_default(self):
        """Whether transient search/filter state is clear; saved sort is independent."""
        return (not self.search_keyword.strip()
                and not self.search_box.text().strip()
                and not self.filter_state.is_active()
                and not self.active_tags)

    def _drop_selection_only(self):
        changed=set(self.selected_keys)
        self.selected_keys.clear()
        self._selection_parents.clear()
        self._last_clicked_key = self._shift_anchor = None
        self._shift_touched.clear()
        self._shift_base=set()
        self._commit_selection_visuals(changed)

    def set_node(self, node_id, force=False):
        """Explicit category navigation resets the relative view to its location.

        Re-entering the same place with the same view state does nothing: every
        data change already refreshes the view where it happens, so a repeat
        click on the current category must not rebuild cards, re-decode
        thumbnails or relayout the grid. `force=True` is for the paths that
        really do need a rebuild after an external change.
        """
        self._pointer_projection.cancel()
        self.renderer.loader.animation_backfill.yield_to_foreground()
        if self._resource_lens:
            self._set_resource_lens(None)
        node_id = node_id or ALL_RESOURCES
        if node_id != ROOT and node_id not in self.sidebar.tree._node_records:
            node_id = ALL_RESOURCES
        if (not force and node_id == self.current_node and self.content_scope_node() == node_id
                and self._view_state_is_default() and self.scroll_area.isEnabled()
                and self._view_signature_at_build == self._view_signature()):
            self.finish_selection()
            return
        if node_id != self.current_node:
            ancestors = {n['id'] for n in self.storage.node_path(self.current_node, nodes=self.sidebar.tree._node_records)[:-1] if n['id'] != ROOT}
            self.return_child_hint = self.current_node if node_id in ancestors else None
        self.current_node = node_id
        self.active_view_node = node_id
        self._activate_inline_scope()
        self._load_content_sort()
        self.sidebar.tree.select_node(node_id, reveal=False)
        self.finish_selection()
        self.search_keyword = ''
        self.search_box.blockSignals(True)
        self.search_box.clear()
        self.search_box.blockSignals(False)
        self._search_timer.stop()
        self.filter_state = FilterState()
        self.active_tags.clear()
        self._load_location(force_read=force, location_anchor=self._decode_anchor(self._location_anchors.get(node_id)))
        self._save_view_state()

    def set_category(self, category_name):
        """Legacy entry point; accepts a node id, a breadcrumb label or a name."""
        if category_name in (None, "全部资源", "全部表情"):
            self.set_node(ALL_RESOURCES)
            return
        labels = self.storage.category_labels()
        self.set_node(labels.get(category_name, category_name))

    def set_search_keyword(self, keyword):
        if self.search_keyword.strip() != keyword.strip():
            self._cancel_view_gestures()
        self.search_keyword = keyword
        self._search_timer.start(280)

    def _execute_search(self):
        self._request_frequent_read()
        self._request_recent_read()
        self.refresh_content()

    def _ocr_text_changed(self,rid):
        if not self.search_keyword.strip():
            return
        record=self.storage.index.resource_by_id(rid)
        if record and self.search_keyword.strip():
            self._ocr_paths.add(self.storage.index.absolute_path(record))
            if not self._ocr_refresh_timer.isActive():self._ocr_refresh_timer.start()

    def _refresh_ocr_results(self):
        if self._pointer_projection.defer('ocr', self._refresh_ocr_results):
            return
        paths=list(self._ocr_paths);self._ocr_paths.clear()
        if paths and self.search_keyword.strip():
            self.refresh_content_incremental(reason='ocr',paths=paths,parents=set())

    def _projection_input(self):
        # All mutable view inputs are captured on the GUI thread.
        from copy import copy
        return (self.content_scope_node(), self.search_keyword, self.search_scope,
                copy(self.filter_state), frozenset(self.active_tags), frozenset(self._expanded_nodes),
                self.content_sort, t('全部表情'))

    def _collect_entries(self):
        from services.search_text import search_query
        from fluent_ui.components.gallery_model import project_gallery
        keyword = search_query(self.search_keyword).text
        self._display_mode = 'search' if keyword else ('resources' if self.content_scope_node() == ROOT else 'mixed')
        if self._resource_lens and not keyword:
            self._display_mode = self._resource_lens
            categories = self.storage.get_image_to_categories_map() if self.filter_state.unclassified else {}
            def matches(entry):
                tags = set(self.storage.parse_tags(entry['tags']))
                return self.active_tags.issubset(tags) and self._matches_filter(entry, tags, categories)
            if self._resource_lens == 'frequent':
                return [entry for entry in self._frequent_entries or () if matches(entry)]
            entries = {e['id']: e for e in self.entry_model.entries_of(ROOT) if e['kind'] == 'resource'}
            return [dict(entries[identity], _parent=ROOT, _depth=0) for identity in self._recent_ids
                    if identity in entries and matches(entries[identity])]
        return project_gallery(self.storage, self.entry_model.entries_of, *self._projection_input())

    def _matches_filter(self, entry, tags, categories_map):
        from fluent_ui.components.gallery_model import matches_filter
        return matches_filter(self.filter_state, self.storage, entry, tags, bool(categories_map.get(entry["path"])))

    def _view_signature(self):
        return (self.content_scope_node(), self.search_keyword.strip(), self.content_sort,
                self.search_scope if self.search_keyword.strip() else None,
                tuple(vars(self.filter_state).values()), tuple(sorted(self.active_tags)),
                tuple(sorted(self._expanded_nodes)), self._resource_lens)

    def _projection_epoch(self, signature):
        index = self.storage.index
        return (index, index.catalog_revision,
                index.search_revision if signature[1] else None,
                index.recent_revision if signature[-1] and not signature[1] else None)

    @property
    def _recent_view(self):
        return self._resource_lens == 'recent'

    def toggle_recent_view(self, checked=None):
        self._toggle_resource_lens('recent', checked)

    def toggle_frequent_view(self, checked=None):
        self._toggle_resource_lens('frequent', checked)

    def _toggle_resource_lens(self, lens, checked):
        active = self._resource_lens == lens
        enabled = not active if checked is None else bool(checked)
        if active != enabled:
            self._set_resource_lens(lens if enabled else None)

    def _set_resource_lens(self, lens):
        if lens == self._resource_lens:
            return
        if self._resource_lens is None:
            self._save_view_state()
            self._before_resource_lens = (self.search_keyword, self.filter_state, set(self.active_tags), self.content_sort)
        if lens is None:
            self.search_keyword, self.filter_state, self.active_tags, self.content_sort = self._before_resource_lens
        else:
            self.search_keyword = ''
            self.filter_state = FilterState()
            self.active_tags.clear()
            self.content_sort = 'manual'
        self.search_box.blockSignals(True); self.search_box.setText(self.search_keyword); self.search_box.blockSignals(False)
        self._search_timer.stop()
        self.finish_selection()
        self._resource_lens = lens
        self.btn_recent.setChecked(lens == 'recent')
        self.btn_frequent.setChecked(lens == 'frequent')
        self._update_resource_sort_label()
        if lens == 'frequent':
            self._frequent_entries = None
            self.entry_model.invalidate_projections(lens='frequent')
            self._request_frequent_read()
        elif lens == 'recent':
            self.entry_model.invalidate_projections(lens='recent')
            self._request_recent_read()
        self.refresh_content()

    def _recent_changed(self):
        self.entry_model.invalidate_projections(lens='recent')
        self._request_recent_read()

    def _request_recent_read(self):
        if not self._recent_view or self.search_keyword.strip() or self._location_executor is None:
            return
        if getattr(self.storage, '_library_switching', False):
            self._deferred_recent_read = True
            return
        if self._recent_future is not None:
            self._recent_again = True
            return
        self._recent_again = False
        index = self.storage.index
        limit = self.config.get('recent_limit', 30)
        revision = index.recent_revision
        future = self._location_executor.submit(self.storage.recent_records, limit)
        self._recent_future = future
        future.add_done_callback(lambda done: self.recent_read.emit((index, limit, revision), done))

    def _apply_recent_read(self, scope, future):
        if future is not self._recent_future:
            return
        self._recent_future = None
        index, limit, revision = scope
        if index is not self.storage.index or not self._recent_view or self.search_keyword.strip():
            return
        if getattr(self.storage, '_library_switching', False):
            self._deferred_recent_read = True
            return
        if self._recent_again or revision != index.recent_revision or limit != self.config.get('recent_limit', 30):
            self._request_recent_read()
            return
        try:
            identities = tuple(row['id'] for row in future.result())
        except Exception as error:
            if not future.cancelled():
                self.show_error(t('无法访问资源库'), str(error))
        else:
            if identities != self._recent_ids:
                self._recent_ids = identities
                self.entry_model.invalidate_projections(lens='recent')
                self.refresh_content(reason='recent')

    def _usage_changed(self):
        self.entry_model.invalidate_projections(lens='frequent')
        self._request_frequent_read()

    def _request_frequent_read(self):
        if self._resource_lens != 'frequent' or self.search_keyword.strip() or self._location_executor is None:
            return
        if getattr(self.storage, '_library_switching', False):
            self._deferred_frequent_read = True
            return
        if self._frequent_future is not None:
            self._frequent_again = True
            return
        self._frequent_again = False
        index = self.storage.index
        future = self._location_executor.submit(lambda: index.frequent_records(30, time_ns()))
        self._frequent_future = future
        future.add_done_callback(lambda done: self.frequent_read.emit(index, done))

    def _apply_frequent_read(self, index, future):
        if self._frequent_future is not future:
            return
        self._frequent_future = None
        if index is not self.storage.index or self._resource_lens != 'frequent':
            return
        if getattr(self.storage, '_library_switching', False):
            self._deferred_frequent_read = True
            return
        if self._frequent_again:
            self._request_frequent_read()
            return
        try:
            rows = future.result()
            self._frequent_entries = [dict(kind='resource', id=row['id'], position=position,
                name=row['display_name'], path=index.absolute_path(row), status=row['status'],
                tags=row['tags'], resource=row, _parent=ROOT, _depth=0) for position,row in enumerate(rows)]
        except Exception as error:
            self._frequent_entries = []
            self.show_error(t('无法访问资源库'), str(error))
        self.entry_model.invalidate_projections(lens='frequent')
        if not self.search_keyword.strip():
            self.refresh_content(reason='frequent')

    def refresh_content_incremental(self, *, reason='', paths=(), parents=None, nodes=None,
                                    counts=None, partial_counts=False):
        # Structural changes, rebinds, deletion and explicit edits must not
        # keep a card press alive even if the renderer happens to stay put.
        if reason != 'ocr':
            self._pointer_projection.cancel()
        if reason not in {'remove_membership', 'delete_node'}:
            self._request_frequent_read()
        if self._requires_projection():
            # Import/OCR cannot run a second synchronous projection while a
            # find/filter request already owns the latest-view read token.
            self.refresh_content(reason=reason, invalidate=reason != 'ocr')
            return
        if self._view_signature_at_build != self._view_signature() or not self.storage.index.node(self.current_node):
            self.refresh_content(reason=reason, invalidate=True)
            return
        anchors = tuple(self.renderer.visible_anchors())
        old_scroll = self.scroll_area.verticalScrollBar().value()
        node_records=self.entry_model.sync(parents=parents, paths=paths, nodes=nodes, counts=counts,
                                          partial_counts=partial_counts)
        plain = not self._resource_lens and not self.search_keyword.strip() and not self.filter_state.is_active() and not self.active_tags and self.content_sort == 'manual'
        if plain:
            first = self.entry_model.patch_normal(self._entries, self.content_scope_node(), self._expanded_nodes)
        else:
            first = self.entry_model.patch(self._entries, self._collect_entries())
        self._painted_projection_epoch = self._projection_epoch(self._view_signature_at_build)
        surviving = {occurrence_id(entry) for entry in self._entries}
        anchor = next((candidate for candidate in anchors if candidate[0] in surviving), None)
        self._reconcile_selection()
        if first < max(len(self._entries), len(self.renderer.index.rects)):
            self.renderer.relayout(first, anchor=anchor if old_scroll else None, scroll=old_scroll)
        else:
            self.renderer.sync()
        self._rebuild_context_strip(nodes=node_records)
        self._sync_command_bar()
        self._update_placeholder()

        self._update_back_top()

    def library_read_executors(self):
        """All serial reads owned by this view, for both draining and disposal."""
        return tuple(executor for executor in (getattr(self, '_location_executor', None),
                     getattr(self, '_statistics_executor', None)) if executor is not None)

    def stop_location_reads(self):
        self._pointer_projection.clear()
        writes = getattr(self.storage, 'interactive_writes', None)
        if writes is not None:
            writes.close()
        executors = self.library_read_executors()
        self._location_executor = self._statistics_executor = None
        self._location_future = self._frequent_future = self._recent_future = self._statistics_future = None
        for executor in executors:
            executor.shutdown(wait=True, cancel_futures=True)

    def resume_library_reads(self):
        if getattr(self, '_deferred_statistics_read', False):
            self._deferred_statistics_read = False
            self._request_context_statistics()
        if getattr(self, '_deferred_recent_read', False):
            self._deferred_recent_read = False
            self._request_recent_read()
        if getattr(self, '_deferred_frequent_read', False):
            self._deferred_frequent_read = False
            self._request_frequent_read()
        if getattr(self,'_deferred_library_read',False):
            self._deferred_library_read=False
            QTimer.singleShot(0,self,self._load_location)

    def _load_location(self, *, location_anchor=None, force_read=False):
        if getattr(self.storage,'_library_switching',False):
            self._deferred_library_read=True
            return
        if self.search_keyword.strip() or self.filter_state.is_active() or self.active_tags or self._resource_lens:
            self.refresh_content(location_anchor=location_anchor)
            return
        if self._location_executor is None:
            return
        previous, self._location_future = self._location_future, None
        if previous is not None:
            previous.cancel()
        signature = self._view_signature()
        index = self.storage.index
        revision = index.catalog_revision
        scope = self.content_scope_node()
        expanded = frozenset(self._expanded_nodes)
        cached = {} if force_read else self.entry_model.location_cache(index, revision)
        if self.current_node in cached and scope in cached:
            # The current painted projection covers exactly this signature,
            # including formerly expanded descendants below collapsed nodes.
            if (signature == self._view_signature_at_build and
                    self._rendered_location == (index, revision, self.current_node)):
                self._set_location_interactive(True)
                return
            if expanded.issubset(cached):
                # Do not queue a fully cached location behind an obsolete read.
                self.refresh_content(location_anchor=location_anchor)
                self._rendered_location = index, revision, self.current_node
                return
        # A same-scope read may refresh data without disabling the current view.
        # Leave a different scope inert until the requested location is known.
        if signature != self._view_signature_at_build:
            self._cancel_view_gestures()
            self._set_location_interactive(False)
        future = self._location_executor.submit(self.entry_model.read_location, self.current_node,
                                                scope, expanded, cached)
        self._location_future = future
        state = (index, signature, revision, location_anchor)
        future.add_done_callback(lambda done: self.location_read.emit(state, done))

    def _apply_location_read(self, state, future):
        if future is not self._location_future:
            return
        self._location_future = None
        if getattr(self.storage,'_library_switching',False):
            self._deferred_library_read=True
            return
        index, signature, revision, anchor = state
        current = self._view_signature()
        if index is not self.storage.index or signature != current or revision != index.catalog_revision:
            self._load_location(location_anchor=anchor if index is self.storage.index and signature == current else None)
            return
        try:
            direct = future.result()
        except Exception as error:
            if signature != self._view_signature_at_build:
                # Do not make an old category's cards interactive in the newly
                # selected location. Clear that stale projection and allow retry.
                self.clear_gallery()
                self._entries = []
                self._view_signature_at_build = None
                self._reconcile_selection()
                self._layout_position((None, 0))
                self._update_placeholder()
            self._set_location_interactive(True)
            if not future.cancelled():
                self.show_error(t('无法访问资源库'), str(error))
            return
        self.entry_model.accept_location(index, revision, direct)
        self.refresh_content(location_anchor=anchor, fresh_rows=True)
        self._rendered_location = index, revision, self.current_node

    def _cancel_view_gestures(self):
        self._pointer_projection.cancel()
        self.preview_controller.cancel()
        markers = getattr(self, "new_markers", None)
        if markers is not None:
            markers.cancel()
        for card in self.renderer.active.values():
            if isinstance(card, EmojiCard):
                card.cancel_pointer_press()

    def _set_location_interactive(self, enabled):
        self.scroll_area.setEnabled(enabled)
        self.command_bar.setEnabled(enabled)
        self.tag_panel.setEnabled(enabled)

    def _requires_projection(self):
        return bool(self.search_keyword.strip() or (not self._resource_lens and
                    (self.filter_state.is_active() or self.active_tags)))

    def _request_projection(self, options):
        from fluent_ui.components.gallery_model import project_gallery
        if self._location_executor is None:
            return
        if getattr(self.storage, '_library_switching', False):
            self._deferred_library_read = True
            return
        previous = self._location_future
        if previous is not None:
            previous.cancel()
        index, storage = self.storage.index, self.storage
        signature, read_input = self._view_signature(), self._projection_input()
        epoch = index.catalog_revision, index.search_revision if signature[1] else None
        if options.get('invalidate'):
            self.entry_model.invalidate()
        if signature != self._view_signature_at_build:
            self._cancel_view_gestures()
            self._set_location_interactive(False)
        def read():
            rows = {}
            def direct(parent):
                if parent not in rows:
                    rows[parent] = storage.entries_of(parent)
                return rows[parent]
            return project_gallery(storage, direct, *read_input)
        future = self._location_executor.submit(read)
        self._location_future = future
        state = index, signature, epoch, options
        future.add_done_callback(lambda done: self.projection_read.emit(state, done))

    def _apply_projection_read(self, state, future):
        if future is not self._location_future:
            return
        self._location_future = None
        index, signature, epoch, options = state
        if index is not self.storage.index or signature != self._view_signature():
            # The next debounce (if typing) or explicit refresh owns the view.
            return
        if getattr(self.storage, '_library_switching', False):
            self._deferred_library_read = True
            return
        if epoch != (index.catalog_revision, index.search_revision if signature[1] else None):
            self._request_projection(options)
            return
        try:
            prepared = future.result()
        except Exception as error:
            if signature != self._view_signature_at_build:
                self.clear_gallery()
                self._entries = []
                self._view_signature_at_build = None
                self._reconcile_selection()
                self._layout_position((None, 0))
                self._update_placeholder()
            self._set_location_interactive(True)
            if not future.cancelled():
                self.show_error(t('无法访问资源'), str(error))
            return
        self.refresh_content(**options, prepared=prepared)

    def refresh_content(self, *, reason='', anchor=None, first_key=None, invalidate=False, location_anchor=None, fresh_rows=False, prepared=None):
        """Rebuild the entry list; `anchor` keeps one entry fixed on screen.

        `first_key` names the entry that changed: everything from its row on is
        relaid out, everything above it is reused.
        """
        signature = self._view_signature()
        if signature != self._view_signature_at_build:
            self._pointer_projection.cancel()
        elif reason in {'recent', 'frequent', 'ocr'}:
            index = self.storage.index
            def refresh_after_press():
                if (self._location_executor is not None and index is self.storage.index
                        and signature == self._view_signature()):
                    # Rebuild from current data, not an async snapshot captured
                    # before a newer revision or explicit action.
                    self.refresh_content(reason=reason, invalidate=invalidate)
            if self._pointer_projection.defer('projection', refresh_after_press):
                return
        else:
            self._pointer_projection.cancel()
        if prepared is None and self._requires_projection():
            self._request_projection(dict(reason=reason, anchor=anchor, first_key=first_key,
                                          invalidate=invalidate, location_anchor=location_anchor,
                                          fresh_rows=fresh_rows))
            return
        previous, self._location_future = self._location_future, None
        if previous is not None:
            previous.cancel()
        self._rendered_location = None
        self._set_location_interactive(True)
        nodes = self.sidebar.tree._node_records
        if self.current_node != ROOT and self.current_node not in nodes:
            self.current_node = ROOT
            self.active_view_node = ROOT
            self._pending_position = None
            self._save_view_state()
        if self.active_view_node != self.content_scope_node():
            self.active_view_node = self.current_node
            self._pending_position = (self._decode_anchor(self._location_anchors.get(self.current_node)), 0)
        self._activate_inline_scope()
        self.current_category = '全部表情' if self.current_node == ROOT else nodes[self.current_node]['name']
        self.sidebar.tree.select_node(self.current_node)
        if hasattr(self, 'preview_controller'):
            self.preview_controller.cancel()
        signature = self._view_signature()
        old = self._view_signature_at_build
        # The scrollbar and occurrence belong to the built projection, even
        # when a new search term has already been typed.
        current_position = self._pending_position or self._position()
        if old is not None and old != signature:
            self._remember_location_anchor()
            self.entry_model.remember_view(old, self._entries, current_position,
                                           getattr(self, "_painted_projection_epoch", None))
        if invalidate:
            self.entry_model.invalidate()
        self.entry_model.validate_search_snapshots(self.storage.index)
        epoch = self._projection_epoch(signature)
        snapshot = self.entry_model.location_snapshot(signature, epoch) if old != signature else None
        self._display_mode = 'search' if self.search_keyword.strip() else ('resources' if self.content_scope_node() == ROOT else 'mixed')
        if prepared is not None:
            self._entries = prepared
        elif not fresh_rows and snapshot is not None and snapshot[0] is not None:
            self._entries = list(snapshot[0])
        else:
            self._entries = self._collect_entries()

        if anchor is not None:
            position = (anchor, current_position[1])
        elif old == signature:
            position = self._pending_position or current_position
        elif snapshot is not None:
            position = snapshot[1]
        else:
            position = current_position if old is None else (location_anchor, 0)
        self._pending_position = None
        self._reconcile_selection()
        self._view_signature_at_build = signature
        self._painted_projection_epoch = epoch
        self._layout_position(position or (None, 0), first=self._first_index(first_key))
        self._rebuild_context_strip(nodes=nodes)
        self._sync_command_bar()
        self._update_placeholder()

        self._update_back_top()

    def _first_index(self, key):
        """Row from which a relayout has to recompute; 0 when unknown."""
        if key is None:
            return 0
        for index, entry in enumerate(self._entries):
            if self._entry_key(entry) == key:
                return index
        return 0

    def _position(self):
        bar = self.scroll_area.verticalScrollBar()
        return self.renderer.anchor(), bar.value()

    def _layout_position(self, position, *, first=0):
        if self.scroll_area.viewport().isVisible():
            self._pending_position = None
            self.renderer.relayout(first, anchor=position[0], scroll=position[1])
        else:
            # A hidden viewport may clamp its range while being resized.
            self._pending_position = position
            self.renderer.relayout(first)

    def _availability_scan_failed(self, message):
        self.show_error(t('无法访问资源库'), message)

    def _remember_location_anchor(self):
        signature = self._view_signature_at_build
        if signature is None:
            return
        node, keyword, _, _, filters, tags, _, lens = signature
        if not keyword and not any(filters) and not tags and not lens:
            anchor = self._current_anchor()
            if anchor:
                self._location_anchors[node] = anchor

    def sync_content_after_reorder(self):
        self.refresh_content_incremental(reason='structure')

    def on_images_changed(self):
        self.renderer.loader.revisions.clear()
        self._request_frequent_read()
        self.refresh_content(invalidate=True)

    def refresh_gallery(self):
        self.on_images_changed()

    def _entry_key(self, entry):
        return entry["path"] if entry["kind"] == "resource" else entry["id"]

    def _update_placeholder(self):
        if self._entries:
            self.empty_state.hide()
            return
        if self._display_mode == "search":
            text = t("没有匹配的表情")
        elif self._recent_view:
            text = t('暂无最近使用的表情')
        elif self._resource_lens == 'frequent':
            text = t('正在读取常用表情…' if self._frequent_entries is None else '暂无常用表情')
        elif self.current_node == ALL_RESOURCES:
            text = t("表情库还是空的\n把表情、文件夹或截图拖进来，或按 Ctrl+V 粘贴")
        else:
            text = t("该分类还没有内容\n把表情拖到左侧分类或此区域即可加入")
        self.placeholder.setText(text)
        self.empty_import_button.setVisible(self.current_node==ALL_RESOURCES and self._display_mode!='search' and not self._resource_lens)
        self.empty_state.show()
        self.empty_state.raise_()

    # ==================================================================
    # Location header and compact active filter context
    # ==================================================================
    @staticmethod
    def _clear_layout(layout):
        while layout.count():
            item = layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.setParent(None)
                widget.deleteLater()

    def _rebuild_context_strip(self, *, nodes=None):
        self._clear_layout(self.chip_layout)
        path = ([dict(id=ROOT, name=t('全部表情'))] if self.current_node == ROOT
                else [n for n in self.storage.node_path(self.current_node,nodes=nodes) if n['id'] != ROOT])
        return_node = ((self.storage.index.node(self.return_child_hint) if nodes is None else nodes.get(self.return_child_hint))
                       if self.return_child_hint else None)
        if return_node and self.current_node not in {n['id'] for n in self.storage.node_path(self.return_child_hint,nodes=nodes)[:-1]}:
            return_node = None
        if not return_node:
            self.return_child_hint = None
        if self._resource_lens:
            lens_label = t('最近使用' if self._recent_view else '常用表情')
            self.location_rail.set_path([dict(id=self.current_node,name=lens_label)],None)
            self.location_rail.set_counts(t('表情 {count} 张').format(count=len(self._entries)))
        else:
            self.location_rail.set_path(path, return_node)
        for field, label in (('no_tag', '无标签'), ('unclassified', '未分类'),
                             ('is_gif', '动图'), ('is_static', '静态表情'), ('missing', '找不到文件的表情')):
            if getattr(self.filter_state, field):
                self.chip_layout.addWidget(self._make_chip(t(label), lambda f=field: self._update_filter(f, False), self.chip_container, active=True))
        self.context_strip.setVisible(self.filter_state.is_active())

        title = path[-1]["name"] if path else self.current_category
        self._rebuild_category_tabs(title, nodes=nodes)
        self.chip_layout.addStretch()
        self._request_context_statistics()

    def _context_statistics_key(self):
        index = self.storage.index
        scope = None if (self._resource_lens or self.search_keyword.strip()
                         or self.filter_state.is_active()) else self.content_scope_node()
        return index, index.catalog_revision, scope, not bool(self._resource_lens)

    def _request_context_statistics(self):
        if self._statistics_executor is None or self._view_signature_at_build != self._view_signature():
            return
        if getattr(self.storage, '_library_switching', False):
            self._deferred_statistics_read = True
            return
        key = self._context_statistics_key()
        index, revision, scope, need_counts = key
        seed = self.entry_model.statistics_seed(index, revision, scope)
        self._present_context_statistics(key, seed)
        if seed.ready(scope, need_counts) or self._statistics_future is not None:
            return
        future = self._statistics_executor.submit(self.entry_model.read_statistics, scope, need_counts, seed)
        self._statistics_future = future
        future.add_done_callback(lambda done: self.statistics_read.emit(key, done))

    def _apply_statistics_read(self, key, future):
        if future is not self._statistics_future:
            return
        self._statistics_future = None
        if getattr(self.storage, '_library_switching', False):
            self._deferred_statistics_read = True
            return
        index, revision, scope, _ = key
        if index is self.storage.index and revision == index.catalog_revision:
            try:
                data = future.result()
            except Exception:
                # This is auxiliary display only; an error cannot disable the
                # projection or erase the last valid same-location statistics.
                if key == self._context_statistics_key():
                    return
            else:
                # From a different, now hidden location we can still reuse the
                # same-revision library totals; scope tags stay bound to their key.
                self.entry_model.accept_statistics(index, revision, scope, data)
        # Recompute the desired key now, not when the older query was queued.
        self._request_context_statistics()

    def _present_context_statistics(self, key, data):
        index, _, scope, need_counts = key
        count_context = index, self.current_node, self._resource_lens
        if need_counts and (data.counts is not None or self._visible_count_context != count_context):
            resources = '…' if data.counts is None else data.counts.get(self.current_node, 0)
            nodes = self.sidebar.tree._node_records.values()
            children = 0 if self.current_node == ROOT else sum(n['parent_id'] == self.current_node for n in nodes)
            self.location_rail.set_counts(t('{value_0} 项表情').format(value_0=resources) + '\n' +
                                          t('{value_0} 个子分类').format(value_0=children))
        self._visible_count_context = count_context
        tag_context = index, scope, self._view_signature_at_build if scope is None else None
        if data.global_tags is not None and (scope is None or data.scope_tags is not None):
            tags = (self.storage.count_tags(e['resource']['tags'] for e in self._entries
                                           if e['kind'] == 'resource') if scope is None else data.scope_tags)
            self._rebuild_tag_panel(usage=(tags, data.global_tags))
        elif self._visible_tag_context != tag_context:
            # Don't let the last location's tags act on the new category.
            self._show_tag_items([])
        self._visible_tag_context = tag_context

    def _rebuild_tag_panel(self, *, usage=None):
        """Project the tags of the effective location onto the panel.

        A search or a filter changes what is effective, so the projection
        follows what is on screen; a plain location counts its whole subtree,
        so a collapsed child category still contributes its tags.
        """
        if not hasattr(self, 'tag_panel'):
            return
        if usage is None:
            self._request_context_statistics()
            return
        items = self.tag_model.project(usage=usage)
        self._show_tag_items(items)

    def _show_tag_items(self, items):
        # Active filters remain controllable even if another filter empties the
        # result set. Their chips disappear only when the tag/scope is removed.
        from fluent_ui.components.tag_model import TagItem
        shown={item.name for item in items}
        items += [TagItem(name,0) for name in sorted(self.active_tags-shown) if name in self.tag_model.names()]
        self.tag_panel.set_items(items, self.tag_panel.selected())
        self.tag_panel.set_active_filters(self.active_tags)

    def _on_tags_changed(self, changed_ids):
        """Update affected rows, or just the tag panel for order-only changes."""
        previous_filters = self.active_tags.copy()
        self.active_tags.intersection_update(self.tag_model.names())
        if changed_ids or previous_filters != self.active_tags:
            self.refresh_content_incremental(reason='tag_panel', paths=changed_ids, parents=set())
        else:
            self._rebuild_tag_panel()

    def _commit_resource_tags(self, resources, tags, reason):
        if not tags:
            return DropReceipt.REJECTED, ()
        if not resources:
            return DropReceipt.UNCHANGED, ()
        try:
            changed_ids = self.storage.apply_tags(resources, tags, 'add')
        except (KeyError, OSError, sqlite3.Error) as error:
            self.show_error(t('操作未完成'), str(error))
            return DropReceipt.FAILED, ()
        if not changed_ids:
            return DropReceipt.UNCHANGED, ()
        self.refresh_content_incremental(reason=reason, paths=changed_ids, parents=set())
        return DropReceipt.COMMITTED, changed_ids

    def _apply_resource_tags(self, resources, tags, reason):
        return self._commit_resource_tags(resources, tags, reason)[1]

    def _on_tag_panel_message(self, title, content, is_error):
        if is_error:
            self.show_error(title, content)
        else:
            self.show_success(title, content)

    def apply_tag_to_paths(self, paths, tag):
        """A resource dropped onto a tag: add the relation, then refresh."""
        def report(changed_ids):
            self.show_success(t('标签已更新'),
                              t('已为 {value_0} 项表情添加标签「{value_1}」').format(
                                  value_0=len(changed_ids), value_1=tag), quiet=True)

        tags = [tag] if tag in self.tag_model.names() else []
        return self._submit_tag_drop(paths, tags, 'apply_tag', report=report)

    def _submit_tag_drop(self, resources, tags, reason, *, subtree=None, report=None):
        operation = current_drop_operation()
        if operation is None:
            receipt, ids = self._commit_resource_tags(resources, tags, reason)
            if report and ids:
                report(ids)
            return receipt
        if not tags:
            return DropReceipt.REJECTED
        if not resources:
            return DropReceipt.UNCHANGED

        from services.interactive_write import interactive_writes
        from services.library_index import StaleTagDrop

        storage = self.storage
        try:
            identities = tuple(resources if subtree is not None else storage.index.resource_ids(resources))
        except (OSError, sqlite3.Error) as error:
            self.show_error(t('操作未完成'), str(error))
            return DropReceipt.FAILED
        if not all(identities):
            return DropReceipt.REJECTED
        tags = tuple(tags)

        def work(index, cancelled):
            return storage.write_queued_tag_drop(index, cancelled, identities, tags, subtree=subtree)

        def finished(value, error):
            if isinstance(error, CancelledError):
                operation.complete(lambda: DropReceipt.CANCELLED)
                return
            if isinstance(error, StaleTagDrop):
                operation.complete(lambda: DropReceipt.REJECTED)
                self.show_error(t('操作未完成'), t('来源已改变，无法安全继续'))
                return
            if error is not None:
                operation.complete(lambda: DropReceipt.FAILED)
                self.show_error(t('操作未完成'), str(error))
                return
            changed_ids, changed_names = value
            if not changed_ids:
                operation.complete(lambda: DropReceipt.UNCHANGED)
                return
            operation.complete(lambda: DropReceipt.COMMITTED)
            storage.publish_tag_edit(changed_ids, changed_names)
            try:
                self.refresh_content_incremental(reason=reason, paths=changed_ids, parents=set())
            except (OSError, sqlite3.Error) as error:
                # The database already committed; a failing projection cannot
                # change that receipt or invite the user to re-apply the edit.
                self.show_error(t('操作未完成'), str(error))
            if report:
                report(changed_ids)

        cancel = interactive_writes(storage).submit(work, finished)
        if cancel is None:
            return DropReceipt.REJECTED
        operation.defer_write(cancel)
        return True

    def _commit_tag_selection(self, resource_ids, tag_ids):
        names = set(self.tag_model.names())
        tags = [name for name in dict.fromkeys(tag_ids) if name in names]
        return self._commit_resource_tags(resource_ids, tags, 'apply_tag')

    def apply_tags(self, resource_ids, tag_ids):
        return self._commit_tag_selection(resource_ids, tag_ids)[1]

    def apply_tags_to_category(self, node_id, tags):
        tags = list(dict.fromkeys(tag for tag in tags if tag in self.tag_model.names()))
        if not tags or node_id == ROOT:
            return DropReceipt.REJECTED
        try:
            node = self.storage.node(node_id)
            if not node:
                return DropReceipt.REJECTED
            # Scope/count is resolved only at commit, never dragMove.
            records = self.storage.resources_in_subtree(node_id)
        except (KeyError, OSError, sqlite3.Error) as error:
            self.show_error(t('操作未完成'), str(error))
            return DropReceipt.FAILED
        if not records:
            return DropReceipt.UNCHANGED
        question = t('将 {tags} 个标签添加到「{category}」中的 {resources} 个表情？').format(
            tags=len(tags), category=node['name'], resources=len(records))
        if not dialogs.confirm(self.window(), t('添加标签到分类'), question,
                               hint=t('已存在的标签关系会跳过，不会修改或删除任何表情文件。')):
            return DropReceipt.CANCELLED
        # A nested dialog event loop can destroy the receiver while prompting.
        operation = current_drop_operation()
        if operation is not None and operation.state != 'committing':
            return DropReceipt.CANCELLED
        return self._submit_tag_drop([record['id'] for record in records], tags,
                                     'category_tags', subtree=node_id)

    def _commit_tag_drop(self, target, tags):
        if target.effect == APPLY_TAG_TO_SUBTREE:
            return self.apply_tags_to_category(target.container_id, tags)
        entry = next((entry for entry in self._entries if entry['kind'] == 'resource' and entry['id'] == target.target_id), None)
        if entry is None:
            return DropReceipt.REJECTED
        if self._entry_key(entry) in self.selected_keys:
            resources = [row['id'] for row in self._selected_entries() if row['kind'] == 'resource']
        else:
            resources = [entry['id']]
        names = set(self.tag_model.names())
        tags = [name for name in dict.fromkeys(tags) if name in names]
        return self._submit_tag_drop(resources, tags, 'apply_tag')

    def _rebuild_category_tabs(self, title, *, nodes=None):
        self.tab_row.setVisible(True)
        self.category_tabs.setVisible(self.current_node != ROOT)
        self.content_pane.setProperty('standalone', self.current_node == ROOT)
        self.content_pane.update()
        children = ((self.storage.child_nodes(self.current_node) if nodes is None else
                     [n for n in nodes.values() if n['parent_id']==self.current_node]) if self.current_node != ROOT else [])
        tab_nodes = [self.current_node]+[node['id'] for node in children]
        labels = [title]+[node['name'] for node in children]
        if hasattr(self, '_tab_hover_timer') and (tab_nodes != getattr(self, '_tab_nodes', []) or
                labels != [self.category_tabs.tabText(i) for i in range(self.category_tabs.count())]):
            self._cancel_tab_hover()
        self._tab_nodes = tab_nodes
        # The tabs already enumerate the valid children of the current location.
        active = self.active_view_node if self.active_view_node in tab_nodes else self.current_node
        self.category_tabs.set_tabs(labels, tab_nodes.index(active))

    def _on_category_tab(self, index):
        if 0 <= index < len(self._tab_nodes):
            if self._resource_lens:self._set_resource_lens(None)
            self.set_relative_view(self._tab_nodes[index])

    def _enter_category_tab(self,index):
        if 0<=index<len(self._tab_nodes):
            node=self._tab_nodes[index]
            if node!=ROOT and self.storage.node(node) and node!=self.current_node:
                self.set_node(node)

    def refresh_texts(self, *_):
        self.sidebar.tree.refresh(select=self.current_node)
        self._rebuild_context_strip()
        self._sync_command_bar()
        self._update_placeholder()
        self._update_resource_sort_label()
        self._update_search_scope_button()

    def refresh_theme(self):
        self.sidebar.update_theme()
        c=visual.colors()
        from PySide6.QtGui import QPalette,QColor
        for widget in (self.scroll_area.viewport(),self.grid_container):
            palette=widget.palette();palette.setColor(QPalette.Window,QColor(c['surface']));widget.setPalette(palette)
            widget.setAutoFillBackground(True)
        self._apply_splitter_style()
        self.context_strip.setStyleSheet(visual.strip_style())
        self.command_bar.setStyleSheet(visual.command_bar_style())
        if hasattr(self, 'tag_panel'):
            self.tag_panel.refresh_theme()
        for chip in self.chip_container.findChildren(QLabel):
            chip.setStyleSheet(self._chip_style(True))

    def _make_chip(self, text, on_click, parent, active=False):
        chip = QLabel(text, parent)
        chip.setProperty("role", "chip")
        chip.setCursor(Qt.PointingHandCursor)
        chip.setStyleSheet(self._chip_style(active))
        chip.mousePressEvent = lambda _e: on_click()
        return chip

    def _chip_style(self, active):
        c = visual.colors()
        return (f"QLabel {{ color: {c['text']}; border: 1px solid "
                f"{visual.accent() if active else c['border']}; border-radius: {visual.RADIUS}px;"
                f" padding: 2px 8px; background: {c['surface'] if active else 'transparent'}; }}")

    def _toggle_tag(self, tag):
        if tag in self.active_tags:
            self.active_tags.discard(tag)
        else:
            self.active_tags.add(tag)
        self.refresh_content()


    # ==================================================================
    # Modes and selection
    # ==================================================================
    def set_mode(self, mode):
        mode = "manage" if mode == "manage" else "normal"
        self.mode = mode
        self.is_selection_mode = (mode == "manage")
        self.btn_manage.setChecked(mode == "manage")
        if mode == "normal":
            self._drop_selection_only()
            return
        if hasattr(self, 'preview_controller'):
            self.preview_controller.cancel()
        self._commit_selection_visuals()

    def toggle_manage_mode(self):
        self.set_mode("normal" if self.mode == "manage" else "manage")

    def finish_selection(self):
        self.set_mode('normal')

    def keyPressEvent(self, event):
        # Let menus/popovers/editors consume Esc before it bubbles here.
        if event.key() == Qt.Key_Escape and self.consume_escape():
            event.accept()
            return
        if event.key() in (Qt.Key_PageUp, Qt.Key_PageDown) and QApplication.focusWidget() is self:
            QApplication.sendEvent(self.scroll_area.verticalScrollBar(), event)
            if event.isAccepted():
                return
        super().keyPressEvent(event)

    def install_navigation_shortcuts(self):
        self._view_shortcuts={}
        for key in (Qt.Key_Home,Qt.Key_End,Qt.Key_Return,Qt.Key_Enter):
            shortcut=QShortcut(QKeySequence(key),self)
            shortcut.setContext(Qt.WidgetWithChildrenShortcut)
            if key in (Qt.Key_Return,Qt.Key_Enter):
                shortcut.setAutoRepeat(False)
            shortcut.activated.connect(lambda k=key:self._view_key(k))
            self._view_shortcuts[key]=shortcut
        QApplication.instance().focusChanged.connect(self._sync_view_shortcuts)
        self._sync_view_shortcuts()

    def _sync_view_shortcuts(self,*_):
        from PySide6.QtWidgets import (QLineEdit, QTextEdit, QPlainTextEdit, QAbstractSpinBox,
                                       QAbstractButton, QComboBox, QKeySequenceEdit, QAbstractSlider)
        focus=QApplication.focusWidget()
        editing=isinstance(focus,(QLineEdit,QTextEdit,QPlainTextEdit,QAbstractSpinBox,
                                   QComboBox,QKeySequenceEdit,QAbstractSlider))
        in_content=focus is self or (focus is not None and self.scroll_area.isAncestorOf(focus))
        can_send=(in_content and self.mode=='normal'
                  and len(self.selected_keys)==1 and len(self.get_selected_paths())==1)
        for key,shortcut in self._view_shortcuts.items():
            shortcut.setEnabled(not editing and (key not in (Qt.Key_Return,Qt.Key_Enter)
                                or (can_send and not isinstance(focus,QAbstractButton))))

    def _view_key(self,key):
        bar=self.scroll_area.verticalScrollBar()
        if key==Qt.Key_Home:bar.setValue(bar.minimum())
        elif key==Qt.Key_End:bar.setValue(bar.maximum())
        elif self.mode=='normal' and len(self.selected_keys)==1:
            entries = self._selected_entries()
            if len(entries) == 1 and entries[0]['kind'] == 'resource':
                self._activate_resource_entry(entries[0])

    def consume_escape(self):
        if self.mode == 'manage' or self.selected_keys or self.tag_panel.flow.selected():
            self.finish_selection()
            self.tag_panel.flow._set_selection([])
            return True
        return False

    def set_selection_mode(self, enabled):
        """Compatibility with callers that used the old boolean flag."""
        self.set_mode("manage" if enabled else "normal")

    def _sync_command_bar(self):
        sticky=getattr(getattr(self,'renderer',None),'sticky',None)
        if sticky is not None:
            sticky.set_selected(sticky.node_id in self.selected_keys)
        if hasattr(self,'_view_shortcuts'):self._sync_view_shortcuts()
        self._selection_parents = {key: parent for key, parent in self._selection_parents.items()
                                   if key in self.selected_keys}
        entries=self._selected_entries()
        resources = [e for e in entries if e['kind'] == 'resource']
        nodes=[e for e in entries if e['kind']=='node']
        count = len(entries)
        resource_only=bool(resources) and not nodes
        node_only=bool(nodes) and not resources
        contextual = self.mode == 'manage' or count >= 2
        manage_label = '退出管理模式' if self.mode == 'manage' else '进入管理模式'
        bind_text(self.btn_manage, manage_label, 'setToolTip')
        self.btn_manage.setAccessibleName(self.btn_manage.toolTip())
        self.command_bar.setVisible(contextual)
        bind_text(self.selected_count_label,
            t('已选 {value_0} 项（{value_1} 张表情，{value_2} 个节点）').format(value_0=count,value_1=len(resources),value_2=len(nodes))
            if nodes else t('已选 {value_0} 项').format(value_0=count), 'setText')
        direct = {e['id'] for e in resources if e['_parent']==self.content_scope_node()}
        context = ActionContext.from_entries(resources, direct, self.content_scope_node())
        self.btn_add_to.setEnabled(resource_only and ActionPolicy.enabled('category_membership', context))
        self.btn_tags.setEnabled(resource_only and ActionPolicy.enabled('tag_edit', context))
        self.btn_delete.setEnabled(resource_only and ActionPolicy.enabled('delete', context))
        missing_only = bool(resources) and not context.existing
        bind_text(self.btn_delete, '移除记录' if missing_only else '删除资源', 'setText')
        if getattr(self, '_delete_missing_icon', None) != missing_only:
            self._delete_missing_icon = missing_only
            self.btn_delete.setIcon(FIF.REMOVE if missing_only else FIF.DELETE)
        self.btn_more.setEnabled(resource_only)
        self.btn_move_to.setEnabled(node_only or (resource_only and ActionPolicy.enabled('category_membership', context)
                                    and any(e['_parent'] != ROOT for e in resources)))
        self.btn_arrange.setEnabled(bool(entries) and self._exact_placement_available())
        for button, source in (
            (self.btn_add_to, '将所选表情加入目标分类，保留原有分类关系和文件。'),
            (self.btn_tags, '编辑所选表情的标签'),
            (self.btn_delete, ActionPolicy.delete_label(context)),
            (self.btn_more, '更多'),
        ):
            bind_text(button, '此操作仅支持表情；请先取消所选分类节点。' if nodes else source, 'setToolTip')
        move_hint = ('混合选择不能一次移动到分类；请分别选择节点或表情。' if nodes and resources else
                     '移动到分类' if nodes or not resources else
                     '将所选表情从来源分类移到目标分类，其他分类关系保持不变。')
        bind_text(self.btn_move_to, move_hint, 'setToolTip')
        visible = self.entry_model.projected
        self.btn_select_all.setEnabled(bool(visible))
        select_label = '取消全选' if visible and len(visible)==len(self.selected_keys) else '全选当前结果'
        bind_text(self.btn_select_all, select_label, 'setText')
        bind_text(self.btn_select_all, select_label, 'setToolTip')
        self.btn_select_all.setAccessibleName(self.btn_select_all.toolTip())
        exit_label = '退出管理' if self.mode == 'manage' else '清除选择'
        bind_text(self.btn_exit_mode, exit_label, 'setText')
        bind_text(self.btn_exit_mode, exit_label, 'setToolTip')
        self.btn_exit_mode.setVisible(contextual)
        self.filter_flyout.sync(self.filter_state)
        if contextual:
            self._layout_selection_actions()

    def _reconcile_selection(self):
        self.entry_model.bind_projection(self._entries)
        visible=self.entry_model.projected
        self.selected_keys.intersection_update(visible)
        self._selection_parents={self._entry_key(e):e['_parent'] for e in self._selected_entries()}
        self._shift_touched.intersection_update(self.selected_keys)
        if hasattr(self,'_shift_base'):self._shift_base.intersection_update(self.selected_keys)
        if self._shift_anchor not in visible:self._shift_anchor=None
        if self._last_clicked_key not in visible:self._last_clicked_key=None

    def update_selection_count(self):
        self._sync_command_bar()

    def _selected_entries(self):
        return self.entry_model.selected_entries(self.selected_keys,self._selection_parents)

    def get_selected_paths(self):
        return [e["path"] for e in self._selected_entries() if e["kind"] == "resource"]

    def _structural_selection(self,entries):
        """A selected ancestor carries its subtree; never detach selected children."""
        nodes={e['id'] for e in entries if e['kind']=='node'}
        result=[]
        for entry in entries:
            parent=entry['_parent']
            while parent and parent not in nodes:
                rows=self.entry_model.projected.get(parent)
                if not rows:break
                parent=rows[0][1]['_parent']
            if parent not in nodes:result.append(entry)
        return result

    def _selection_drag_block(self,key,kind):
        entries=(self._selected_entries() if key in self.selected_keys else
                 [self.entry_model.projected[key][0][1]])
        entries=self._structural_selection(entries)
        if any(e['kind']!=kind for e in entries):
            self.feedback_host.toast(t('此拖放不能同时处理表情和分类，请分别选择后拖动。'))
            return None
        return [e['path'] if kind=='resource' else e['id'] for e in entries]

    def _drag_payload(self,path):
        return self._selection_drag_block(path,'resource')

    def _resource_command_entries(self):
        entries=self._selected_entries()
        if any(e['kind']!='resource' for e in entries):
            self.feedback_host.toast(t('此操作仅支持表情，请先取消所选分类节点。'))
            return None
        return entries

    def on_selection_changed(self, key, selected):
        if selected:self.selected_keys.add(key)
        else:self.selected_keys.discard(key)
        self._commit_selection_visuals({key})

    def select_all_cards(self):
        everything=set(self.entry_model.projected)
        changed=self.selected_keys ^ everything
        if everything and self.selected_keys==everything:
            self._drop_selection_only()
        else:
            self.selected_keys=everything
            self._commit_selection_visuals(changed)

    def clear_gallery(self):
        self.renderer.sticky.hide()
        self.renderer._batch_timer.stop()
        self.renderer._pending.clear()
        for card in list(self.renderer.active.values()):
            self.renderer.retire(card)
        self.renderer.active.clear()
        self._all_card_widgets = []

    def _load_next_batch(self):
        self.renderer.sync()


    def _create_widget(self, entry, size):
        if entry['kind'] == 'node':
            card = NodeCard(entry, self.storage, size=size)
            card.set_expanded(entry['id'] in self._expanded_nodes)
            card.clicked.connect(lambda key, mods, w=card: self._entry_clicked(w.content_entry, mods))
            card.activated.connect(self.set_node)
            card.disclosure_toggled.connect(self.toggle_node_expansion)
            card.context_requested.connect(self.show_node_context_menu)
            # Every drag that ends inside the gallery is resolved by the view
            # against one contract, so a node card is a drag source and nothing
            # else -- it no longer decides placements or paints its own hint.
            card.drag_payload_provider = lambda node_id: self._drag_node_payload(node_id)
            card._drag_cleanup=self._hide_drag_cancel
            card.drag_finished.connect(self._hide_drag_cancel)
        else:
            frame = self.storage.representative_frame(entry.get('resource') or entry['path'])
            card = EmojiCard(entry['path'], size=size, frame=frame, load_image=False,
                             availability=self.storage.availability,status=entry.get('status'))
            card.entry_id = entry['id']
            card.entry_index = self.storage.index
            card._trace_source = 'gallery'
            self._pointer_projection.watch(card)
            card.drag_payload_provider = lambda path, w=card: self._drag_from_entry(w.content_entry, path)
            card.drag_sources_provider = self._resource_sources
            card.drag_identity_provider = self._resource_drag_snapshot
            card.drag_usage_provider = lambda paths, snapshot, w=card: self._capture_drag_usage(w, paths, snapshot)
            card.recycle_requested.connect(self._recycle_drag_completed)
            card.customContextMenuRequested.connect(lambda pos, w=card: self.show_context_menu(w, pos))
            card.clicked.connect(lambda key, mods, w=card: self._entry_clicked(
                w.content_entry, mods, index=w.entry_index, pointer_target=w.pointer_send_target(),
                expected_binding=w.pointer_send_binding(), trace=w.take_pointer_send_trace()))
            card.double_clicked.connect(lambda key, mods, w=card: self._resource_double_clicked(
                w.content_entry, mods, w.entry_index, pointer_target=w.pointer_send_target(),
                expected_binding=w.pointer_send_binding(), trace=w.take_pointer_send_trace()))
            card.activated.connect(lambda key, w=card: self._activate_resource_entry(w.content_entry, index=w.entry_index))
            card.drag_started.connect(self._show_drag_cancel)
            card._drag_cleanup=self._hide_drag_cancel
            card.drag_finished.connect(self._hide_drag_cancel)
            card.hover_started.connect(lambda path, w=card: self.on_hover_started(w, path))
            card.hover_ended.connect(lambda w=card: self.on_hover_ended(w))
        card.content_entry = entry
        card.set_selectable(False)
        card.selection_changed.connect(self.on_selection_changed)
        if self._entry_key(entry) in self.selected_keys:
            card.set_selected(True)
        return card

    GRID_SIDE_MARGIN = 20

    def _columns_for_width(self):
        step = self.config.get("thumbnail_size", 120) + self.LAYOUT_SPACING
        return max(1, (self.scroll_area.viewport().width() - self.GRID_SIDE_MARGIN * 2) // step)



    def _trigger_responsive_layout(self, force=False):
        self._responsive_layout_timer.stop()
        if self._view_signature_at_build is None:
            return
        if hasattr(self, 'renderer'):
            index=self.renderer.index
            geometry=(max(60,self.scroll_area.viewport().width()),self.config.get('thumbnail_size',120),
                      max(14,min(48,int(self.config.get('gallery_node_icon_size',22)))))
            if self._pending_position is None and not force and geometry==(index.width,index.size,index.node_icon_size):
                # Command-bar visibility changes only viewport height. The
                # mixed flow has not changed; update realization, not all rows.
                # Height-only changes preserve Qt's current value. A cached
                # live anchor may predate a wheel/selection event in this turn.
                self.renderer.sync()
            else:
                self._layout_position(self._pending_position or self._position())
            self._update_back_top()

    def _schedule_responsive_layout(self):
        if not self._responsive_layout_timer.isActive():
            self._responsive_layout_timer.start(0)

    # Cards outside the viewport keep their pixmap for this many screens: the
    # process-wide thumbnail cache still holds the result, so a card that comes
    # back only has to re-attach, not re-decode, and scrolling up and down does
    # not flicker through empty cards.
    LAZY_PREFETCH_SCREENS = 2
    # Beyond this the widget is released, but only into the shared cache.
    LAZY_RELEASE_SCREENS = 6

    def _apply_lazy_loading(self):
        self.renderer.sync()

    def _on_scroll(self, value):
        if not self.renderer.updating:
            self._pointer_projection.cancel()
            self.renderer.loader.animation_backfill.yield_to_foreground()
            self.renderer.sync(scroll_only=True)
            self._update_back_top()

    def available_gallery_rect(self):
        return self.tag_panel_host.available_rect(self.scroll_area.viewport()).intersected(self.scroll_area.viewport().rect())

    def preview_container_rect(self,pane):
        return self.tag_panel_host.available_rect(pane).intersected(pane.rect())

    def _tag_overlay_changed(self):
        if hasattr(self,'preview_controller'):self.preview_controller.cancel()
        self._sync_hover_card()
        if hasattr(self,'renderer'):self.renderer.sticky.sync()
        if hasattr(self,'drop_cancel_zone') and self.drop_cancel_zone.isVisible():self.drop_cancel_zone._place()
        self._update_back_top()

    def _update_back_top(self):
        if not hasattr(self,'btn_back_top'):return
        bar=self.scroll_area.verticalScrollBar();viewport=self.scroll_area.viewport()
        available=self.available_gallery_rect()
        button=self.btn_back_top
        button.move(max(available.left(),available.right()-41),max(available.top(),available.bottom()-41))
        visible=bar.maximum()>0 and bar.value()>max(120,viewport.height())
        if visible:
            origin=self.grid_container.mapTo(viewport,QPoint())
            # Keep the existing node-disclosure safety, preferring a nearby
            # free lane before hiding. Only the visible flow index is read.
            candidates=list(self.renderer.index.between(bar.value(),bar.value()+viewport.height()))
            for index in reversed(candidates):
                if self._entries[index]['kind']!='node':continue
                rect=self.renderer.index.rects[index].translated(origin)
                if rect.intersects(button.geometry()):button.move(button.x(),rect.top()-button.height()-4)
            visible=available.contains(button.geometry())
        button.setVisible(visible)
        if visible:button.raise_()

    def _refresh_visible_thumbnails(self):
        self.renderer.sync()

    def _apply_thumbnail_size(self, size):
        if hasattr(self,'size_slider'):
            self.size_slider.blockSignals(True);self.size_slider.setValue(size);self.size_slider.blockSignals(False)
        self._trigger_responsive_layout(force=True)

    def _commit_thumbnail_size(self, size):
        """Main-panel controls commit; Settings preview remains an unsaved overlay."""
        self.config.set('thumbnail_size', size)
        center = getattr(getattr(self.window(), 'settings_window', None), 'center', None)
        if center is not None:
            center.sync_external_preference('thumbnail_size', size)
        self._apply_thumbnail_size(size)

    def _on_splitter_moved(self, pos, index):
        sizes = self.splitter.sizes()
        if sizes and not self._defer_background:
            self.config.set("sidebar_width_list", sizes[0])
        self._schedule_responsive_layout()

    def hideEvent(self, event):
        self._send_visibility_epoch += 1
        if hasattr(self, 'renderer') and self._pending_position is None:
            self._pending_position = self._position()
        super().hideEvent(event)

    def showEvent(self, event):
        super().showEvent(event)
        self._trigger_responsive_layout()
        # Session restore attributes belong to a fully constructed view; a
        # handler that can fire on a partially built one must not crash.
        if getattr(self, '_saved_sidebar_scroll', None) is not None:
            # The tree only has a scroll range once the viewport has a size.
            self._restore_sidebar_scroll()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._schedule_responsive_layout()

    def eventFilter(self, obj, event):
        if obj is getattr(self, 'category_tabs', None):
            kind = event.type()
            if kind in (QEvent.DragEnter, QEvent.DragMove, QEvent.Drop):
                if kind == QEvent.DragEnter:
                    self._clear_tab_drop()
                    tree = self.sidebar.tree
                    tree.begin_drag_session(event.mimeData())
                    self._tab_drag_session = tree._drag_session
                    session = self._tab_drag_session
                    if session.kind == RESOURCE_MIME and not session.sources:
                        session.sources = self._resource_sources(session.payload)
                self._track_tab_drop(event, commit=kind == QEvent.Drop)
                return True
            if kind == QEvent.DragLeave:
                self._clear_tab_drop()
                event.accept()
                return True
            if kind in (QEvent.Resize, QEvent.Wheel):
                self._cancel_tab_hover()
            elif kind == QEvent.Hide:
                self._clear_tab_drop()
        if (obj in (self.scroll_area.viewport(),self.grid_container)
                and event.type()==QEvent.MouseButtonPress and event.button()==Qt.LeftButton
                and not getattr(self,'_gallery_drag_session',None)):
            hit=obj.childAt(event.position().toPoint())
            if hit is None or hit is self.grid_container:
                self._drop_selection_only()
                return True
        if obj == getattr(self, 'command_bar', None) and event.type() in (QEvent.Resize, QEvent.Show):
            self._layout_selection_actions()
        if obj in (self.scroll_area.viewport(), self.grid_container) or obj.property("galleryDropSurface"):
            kind = event.type()
            if kind in (QEvent.DragEnter, QEvent.DragMove, QEvent.Drop):
                position = obj.mapTo(self, event.position().toPoint())
                if kind == QEvent.Drop:
                    self._complete_drop(event, position)
                elif kind == QEvent.DragEnter:
                    self._begin_drop(event, position)
                else:
                    self._track_drop(event, position)
                return True
            if kind == QEvent.DragLeave:
                self._clear_drop()
                return True
        if obj == self.scroll_area.viewport() and event.type() == event.Type.Resize:
            if hasattr(self, 'btn_back_top'):
                self._update_back_top()
            self._schedule_responsive_layout()
        if event.type() == QEvent.Wheel and (obj == self.scroll_area.viewport()
                or getattr(obj, 'property', lambda *_: False)('galleryDropSurface')):
            for card in self.renderer.active.values():
                if isinstance(card, EmojiCard):
                    card.cancel_pointer_press()
            if obj == self.scroll_area.viewport() and QApplication.keyboardModifiers() & Qt.ControlModifier:
                delta = event.angleDelta().y()
                step = 10 if delta > 0 else -10
                current = self.config.get("thumbnail_size", 120)
                new_size = max(60, min(300, current + step))
                if new_size != current:
                    self._commit_thumbnail_size(new_size)
                return True
        return super().eventFilter(obj, event)

    # ==================================================================
    # Activation
    # ==================================================================
    def on_image_clicked(self, image_path, modifiers=Qt.NoModifier, *, expected=None, trace=None):
        self.setFocus(Qt.MouseFocusReason)
        if (self.mode != 'manage' and len(self.selected_keys) <= 1
                and modifiers == Qt.NoModifier
                and self._quick_click_mode()):
            # A resource context menu selects its target. A leftover single
            # selection must not silently disable the configured send action.
            # Modifiers, management and multiple selections still select only.
            if self.selected_keys:
                self._drop_selection_only()
            self._selection_parents.pop(image_path,None)
            self.use_resource(image_path, expected=expected, **({'trace': trace} if trace is not None else {}))
            return
        if trace is not None:
            trace.discard()
        self._select_key(image_path,modifiers)

    def _quick_click_mode(self):
        from services.send_intent import SendIntent, configured_intent
        intent = configured_intent(self.config)
        return intent is SendIntent.QUICK_SEND

    def _activate_resource_entry(self, entry, *, index=None, pointer_target=None, expected_binding=None, trace=None):
        if len(self.selected_keys) <= 1:
            expected = (entry['id'], self.storage.index if index is None else index)
            if pointer_target is not None or expected_binding is not None:
                expected += (pointer_target, expected_binding)
            self.use_resource(entry['path'], expected=expected, **({'trace': trace} if trace is not None else {}))
        elif trace is not None:
            trace.discard()

    def _resource_double_clicked(self, entry, modifiers, index, *, pointer_target=None, expected_binding=None, trace=None):
        if self.mode == 'manage':
            if trace is not None:
                trace.discard()
            return
        if self._quick_click_mode() or modifiers:
            self._entry_clicked(entry, modifiers, index=index, pointer_target=pointer_target,
                                expected_binding=expected_binding, trace=trace)
        else:
            # Select mode: first release selected the card, second release sends once.
            self._activate_resource_entry(entry, index=index, pointer_target=pointer_target,
                                          expected_binding=expected_binding, trace=trace)

    def _select_key(self,key,modifiers):
        self._explicit_selection=bool(modifiers & (Qt.ControlModifier|Qt.ShiftModifier)) or self.mode=='manage'
        if modifiers & Qt.ShiftModifier:
            if self._shift_anchor:
                self._extend_shift_selection(key)
            else:
                self._select_single(key)
        elif self.mode=='manage' or modifiers & Qt.ControlModifier:
            self._toggle_selection(key)
            self._shift_anchor=key
            self._shift_touched.clear()
        else:
            self._select_single(key)
        self._last_clicked_key=key

    def _send_to_clipboard(self, image_path, *, expected=None, intent=None):
        epoch = self._send_visibility_epoch
        def completed(result):
            outcome = getattr(self.send_target_service, 'last_outcome', None)
            if result == SendResult.COPY_FAILED and getattr(outcome, 'reason', None) == 'resource_missing':
                self._handle_missing_click(image_path)
            else:
                self._on_send_finished(result, allow_hide=epoch == self._send_visibility_epoch)
        guard = {} if expected is None else dict(expected_resource_id=expected[0], expected_library=expected[1])
        if expected is not None and len(expected) > 2 and expected[2] is not None:
            guard['pointer_target'] = expected[2]
        if expected is not None and len(expected) > 3 and expected[3] is not None:
            guard['expected_binding'] = expected[3]
        if intent is not None:
            guard['intent'] = intent
            guard['source_hwnd'] = int(self.window().winId())
        self.send_target_service.send(image_path, self.clipboard, self.storage,
                                      completed, self.config.get('recent_limit', 30), **guard)

    def _on_send_finished(self, result, *, allow_hide=True):
        self.last_send_outcome=getattr(self.send_target_service,'last_outcome',None)
        self.last_send_result = result
        self.send_finished.emit(result)
        from fluent_ui.components.send_feedback import show_send_feedback
        show_send_feedback(self.feedback_host,result,self.last_send_outcome)
        if allow_hide and result == SendResult.SENT and self.config.get('hide_main_after_paste', False):
            self.hide_after_paste_requested.emit()

    def _handle_missing_click(self, image_path):
        if dialogs.confirm(self.window(), t("表情已失效"),
                           t('该表情在磁盘上的位置已失效：\n{value_0}\n\n索引记录、分类关系、排序和标签 均已保留。').format(value_0=image_path),
                           ok_text=t("重新绑定文件…"), code="MISSING"):
            self.rebind_resource(image_path)

    def _toggle_selection(self, key):
        self.selected_keys.symmetric_difference_update({key})
        self._commit_selection_visuals({key})

    def _extend_shift_selection(self, end_key):
        keys = [self._entry_key(e) for e in self._entries]
        if self._shift_anchor not in keys or end_key not in keys:
            return
        start, end = keys.index(self._shift_anchor), keys.index(end_key)
        low, high = min(start, end), max(start, end)
        wanted = set(keys[low:high + 1])
        if not self._shift_touched:
            self._shift_base = set(self.selected_keys)
        self.selected_keys = getattr(self, '_shift_base', set()) | wanted
        self._shift_touched = wanted
        self._commit_selection_visuals()

    def _commit_selection_visuals(self,changed=None):
        """One selection commit, bounded by the virtual renderer's active cards."""
        from PySide6.QtCore import QSignalBlocker
        for card in self._all_card_widgets:
            key=self._entry_key(card.content_entry)
            if changed is not None and key not in changed:continue
            selected = key in self.selected_keys
            if card.is_selected != selected:
                with QSignalBlocker(card):
                    card.set_selected(selected)
        self._sync_command_bar()


    # ==================================================================
    # Assignment and batch operations
    # ==================================================================
    def assign_resources(self, paths, node_id, copy=True, position=None, source_node=None, sources=None):
        paths = tuple(paths)
        visible_sources = {e['path']: e['_parent'] for e in self._selected_entries() if e['kind'] == 'resource'}
        origins = {}
        for path in paths:
            origins[path] = (sources.get(path) if sources else source_node) or visible_sources.get(
                path, self._selection_parents.get(path, self.content_scope_node()))
        try:
            added, completed, changed_parents, icon_changed = self.storage.move_resources_to(
                paths, node_id, copy=copy, sources=origins, position=position, detailed=True)
        except Exception as error:
            from fluent_ui.components.drop_contract import current_drop_operation
            if current_drop_operation() is not None:
                raise  # A chosen deferred drop must record failure, not successful completion.
            self.show_error(t('分类操作未完成'), str(error))
            return False
        self.selected_keys.difference_update(completed)
        self._shift_touched.difference_update(completed)
        if hasattr(self, '_shift_base'):
            self._shift_base.difference_update(completed)
        if self._shift_anchor in completed:
            self._shift_anchor = None
        if self._last_clicked_key in completed:
            self._last_clicked_key = None
        if changed_parents or icon_changed:
            nodes = self.storage.index.nodes()
            counts = self.storage.node_counts() if changed_parents else None
            if counts is not None:
                self.sidebar.sync_nodes(nodes, counts)
            else:
                self.sidebar.refresh_list(node_id=self.current_node)
            self.refresh_content_incremental(reason='assign_resources', parents=changed_parents,
                                             nodes=nodes, counts=counts)
        self._commit_selection_visuals()
        if completed:
            self.show_success(t('分类已更新'), t('{value_0} 项').format(value_0=added), quiet=True)
        return bool(completed)

    def _drag_from_entry(self, entry, path):
        self._selection_parents[path]=entry['_parent']
        return self._drag_payload(path)

    def _drag_node_payload(self,node_id):
        return self._selection_drag_block(node_id,'node')

    def _node_choice_items(self, exclude=None):
        return [item for item in self.storage.node_choices() if item[0] != exclude]

    def choose_target_node(self, title, copy, exclude=None):
        """Searchable, hierarchy-aware target picker; returns a node id or None."""
        rows = [row for row in self.storage.node_choice_rows() if row["id"] != exclude]
        if not rows:
            self.show_error(t("没有目标分类"), t("请先创建分类"))
            return None
        items = [(row["id"], "    " * row["depth"] + row["name"]) for row in rows]
        paths = {row["id"]: row["path"] for row in rows}
        from fluent_ui.components.node_card import render_node_icon
        icons = {node['id']: QIcon(render_node_icon(self.storage, node, 16))
                 for node in self.storage.index.nodes() if node.get('icon')}
        node_id, ok = dialogs.choose_item(
            self.window(), title, t("选择目标分类") + '\n' + self._assignment_hint(copy), items, code="CATEGORY",
            searchable=len(rows) > 8, paths=paths, icons=icons)
        return node_id if ok else None

    def _assignment_hint(self, copy):
        if copy:
            return t('复用已有资源加入目标分类；不复制文件，保留原分类关系。')
        entries = [e for e in self._selected_entries() if e['kind'] == 'resource']
        root_count = sum(e['_parent'] == ROOT for e in entries)
        hint = t('移动所选来源的分类关系；资源的其它分类关系保留。')
        if root_count:
            hint += '\n' + t('其中 {value_0} 项来自全部表情，仅加入目标分类，不移除其它关系。').format(value_0=root_count)
        return hint

    def _assign_to_chosen(self, paths, title, copy, source_parent):
        node_id = self.choose_target_node(t(title), copy, exclude=source_parent)
        if node_id is None:
            return
        self.assign_resources(paths, node_id, copy=copy, source_node=source_parent)

    def _batch_assign(self, copy):
        entries=self._selected_entries()
        kinds={e['kind'] for e in entries}
        if kinds=={'node'} and not copy:
            target=self.choose_target_node(t('移动到分类'),False,exclude=self.content_scope_node())
            if target is not None:
                normalized=self._structural_selection(entries)
                if self._apply_node_drop([e['id'] for e in normalized],DropTarget(INTO,MOVE,target,target)):
                    self._drop_selection_only()
            return
        entries=self._resource_command_entries()
        if not entries:return
        node_id=self.choose_target_node(t('加入分类') if copy else t('移动到分类'),copy,
                                       exclude=self.content_scope_node() if not copy else None)
        if node_id is not None:
            self.assign_resources([e['path'] for e in entries],node_id,copy=copy)

    def _batch_remove_membership(self):
        entries = self._resource_command_entries()
        scope = self.content_scope_node()
        if not entries or scope == ROOT:
            return
        index = self.storage.index
        ids = tuple(entry['id'] for entry in entries)
        if not index.has_memberships(ids, scope):
            return
        if not dialogs.confirm(self.window(), t('移出分类'), t('移出选中表情的当前分类关系？'),
            ok_text=t('移出'), hint=t('只删除分类关系，表情文件仍保留在表情库中。')):
            return
        # A modal confirmation can run a nested event loop: never retarget a
        # confirmed operation to a newer view or library.
        if (index is not self.storage.index or self.content_scope_node() != scope
                or getattr(self.storage, '_library_switching', False)):
            return
        import sqlite3
        try:
            changed = self.storage.remove_resource_memberships(ids, scope)
        except sqlite3.Error as exc:
            self.show_error(t('无法执行'), str(exc))
            return
        if not changed:
            return
        counts = self.storage.node_counts((scope,))
        self.sidebar.tree.patch_direct_counts(counts)
        self.refresh_content_incremental(reason='remove_membership', parents={scope},
                                         counts=counts, partial_counts=True)

    def _batch_tags(self):
        if self._resource_command_entries() is None:return
        entries = self._selected_entries()
        paths = [e["path"] for e in entries if e["kind"] == "resource"]
        if not ActionPolicy.enabled('tag_edit', self._action_context(paths)):
            self.show_error(t("无法执行"), t("请先选择表情"))
            return
        from fluent_ui.components import browse_focus
        with browse_focus.modal_edit(self.window()):
            dialog = dialogs.TagEditorDialog(self.window(), self.storage, paths)
            accepted = dialog.exec()
        if accepted and dialog.changed_resource_ids:
            self.refresh_content_incremental(
                reason="batch_tags", paths=dialog.changed_resource_ids, parents=set())
            self.show_success(t("标签已更新"), quiet=True)

    def _batch_delete(self):
        if self._resource_command_entries() is None:return
        entries = [e for e in self._selected_entries() if e["kind"] == "resource"]
        if not entries:
            self.show_error(t("无法执行"), t("请选择要删除的表情"))
            return
        self._delete_resource_ids([e['id'] for e in entries])

    def _delete_resource_ids(self, resource_ids, *, recycle_drop=False):
        if self._delete_worker is not None:
            return
        resource_ids = tuple(dict.fromkeys(resource_ids))
        storage = self.storage
        try:
            reviews = storage.review_resource_deletion(resource_ids)
        except (OSError, sqlite3.Error) as error:
            self.show_error(t('删除失败'), str(error))
            return
        if not reviews:
            return
        paths = [review.path for review in reviews]
        existing = [review.path for review in reviews if review.stamp is not None]
        context = ActionContext(tuple(paths), tuple(existing), self.content_scope_node(), False)
        missing_only = not existing
        hint = ('只删除索引记录，磁盘文件不会被改动。' if missing_only else
                '文件会进入 Windows 系统回收站，索引记录同时移除。' if len(context.existing) == len(paths) else
                '现有文件进入 Windows 回收站；失效表情只移除索引记录。')
        hint = t(hint) + '\n' + t('此操作会删除表情及其全部分类关联，并非仅从当前分类移除。')
        if recycle_drop:
            hint += '\n' + t('Windows 回收站可能已接收拖放副本。此处确认是否删除图库原件；取消会保留原件，但不会移除回收站中的副本。')
        if not dialogs.confirm(self.window(), t(ActionPolicy.delete_label(context)),
                               t('删除选中的 {value_0} 个表情？').format(value_0=len(paths)),
                               ok_text=t('移除记录' if missing_only else '删除'), danger=True, code="DELETE",
                               hint=hint):
            return
        # A modal still allows changes in the old catalogue and on disk.
        # Keep the reviewed paths and the original per-item permission.
        if self._delete_worker is not None:
            return
        from fluent_ui.components.exchange_task_dialog import ExchangeWorker
        title = t('正在删除所选表情…')
        worker = ExchangeWorker(lambda progress: storage.delete_images_batch(
            paths, progress_callback=lambda done, total: progress(done, total, title),
            reviews=reviews), self)
        self._delete_worker = worker
        self._deletion_progress(0, len(paths), title)
        worker.progress.connect(self._deletion_progress)
        worker.finished.connect(self._deletion_finished)
        worker.start()

    def _deletion_progress(self, done, total, title):
        self.feedback_host.upsert_task('delete_resources', title, current=done, total=total, kind='delete')

    def _wait_for_deletion(self):
        if self._delete_worker is not None:
            self._delete_worker.wait()

    def _deletion_finished(self):
        worker = self._delete_worker
        worker.wait()
        self._delete_worker = None
        self.feedback_host.remove_task('delete_resources')
        worker.deleteLater()
        if worker.error is not None:
            self.show_error(t('删除失败'), str(worker.error))
            return
        result = worker.result
        if result['removed_paths']:
            self._queued_resources_committed(result['removed_paths'], result['affected_parents'])
        if result['failed']:
            self.feedback_host.notice(t('部分删除失败'),
                t('{count} 项删除未完成，图库记录已保留。').format(count=result['failed']),
                error=True, details='\n'.join(result['failure_details'].values()))

    def _resource_drag_snapshot(self, paths):
        resource_ids = self.storage.index.resource_ids(paths)
        if not resource_ids or any(key is None for key in resource_ids):
            return None
        return (str(self.storage.index.root), tuple(dict.fromkeys(resource_ids)))

    def _capture_drag_usage(self, card, paths, snapshot):
        from services.resource_usage import capture_drag_completion
        if card.entry_id not in snapshot[1]:
            return None
        return capture_drag_completion(self.storage, self.send_target_service, snapshot[1],
                                       self.config.get('recent_limit', 30), card.entry_index, paths=paths)

    def _recycle_drag_completed(self, snapshot):
        library, resource_ids = snapshot
        if library != str(self.storage.index.root):
            return
        # The OLE call and card/feedback cleanup have finished before showing
        # the existing modal confirmation. QObject context cancels on disposal.
        QTimer.singleShot(0, self, lambda: self._delete_resource_ids(resource_ids, recycle_drop=True)
                          if library == str(self.storage.index.root) else None)

    def _show_more_menu(self):
        if self._resource_command_entries() is None:return
        self._build_selection_more_menu().exec(self.btn_more.mapToGlobal(self.btn_more.rect().bottomLeft()))

    def _build_selection_more_menu(self):
        menu = RoundMenu(parent=self)
        if any(e['kind']=='node' for e in self._selected_entries()):
            item=translated(Action,FIF.INFO,'此菜单仅支持表情，请取消所选节点',parent=menu)
            item.setEnabled(False);menu.addAction(item)
            return menu
        paths = self.get_selected_paths()
        context = self._action_context(paths, revalidate=True)
        def action(icon, label, callback, enabled):
            item = translated(Action, icon, label, parent=menu)
            item.setEnabled(enabled)
            item.triggered.connect(callback)
            menu.addAction(item)
            return item
        if self._selection_overflow:
            for button, icon, label, callback in (
                (self.btn_add_to, FIF.COPY, '加入分类', lambda: self._batch_assign(copy=True)),
                (self.btn_move_to, FIF.MOVE, '移动到分类', lambda: self._batch_assign(copy=False)),
                (self.btn_tags, FIF.TAG, '编辑标签', self._batch_tags),
            ):
                if button in self._overflow_buttons:
                    action(icon, label, callback, button.isEnabled())
            if self.btn_arrange in self._overflow_buttons:
                for label, front in (('移到最前', True), ('移到最后', False)):
                    action(FIF.SORT, label, lambda checked=False, front=front: self._move_selection_extreme(front), self.btn_arrange.isEnabled())
            menu.addSeparator()
        self._add_ocr_actions(menu,paths)
        menu.addSeparator()
        export = translated(Action, FIF.SHARE, '导出所选表情', parent=menu)
        export.setEnabled(ActionPolicy.enabled('export', context))
        export.triggered.connect(self._execute_batch_export)
        menu.addAction(export)
        copy = translated(Action, FIF.COPY, '复制文件路径', parent=menu)
        copy.setEnabled(ActionPolicy.enabled('copy_path', context))
        copy.triggered.connect(lambda: self._copy_paths(paths))
        menu.addAction(copy)
        if ActionPolicy.enabled('show_in_explorer', context):
            action(FIF.FOLDER, '在资源管理器中显示', lambda: self.reveal_in_explorer(paths[0]), True)
        if context.active_view != ROOT:
            menu.addSeparator()
            action(FIF.REMOVE, '从当前分类移除', self._batch_remove_membership,
                   ActionPolicy.enabled('remove_from_category', context))
        return menu

    def _move_selection_extreme(self, front):
        if not self._manual_order_available():
            return False
        grouped = {}
        for entry in self._structural_selection(self._selected_entries()):
            grouped.setdefault(entry['_parent'], set()).add((entry['kind'], entry['id']))
        if not grouped:
            return False
        return self._submit_sort(lambda index, cancel: index.move_content_blocks_to_edge(
            grouped, front=front, cancelled=cancel),
            lambda parents: self._project_edge_order(grouped, parents), t('无法排序'))

    def _project_edge_order(self, grouped, parents):
        if parents:
            sidebar_changed = False
            for parent in parents:
                node_ids = [identity for kind, identity in grouped[parent] if kind == 'node']
                if node_ids:
                    sidebar_changed |= self.sidebar.tree.sync_arranged_children(parent, node_ids)
            if sidebar_changed:
                self.sidebar.icons.refresh()
                self.sidebar._update_section_index()
            self.refresh_content_incremental(reason='move_extreme', parents=parents,
                                             counts={}, partial_counts=True)
        return bool(parents)

    def _execute_batch_export(self):
        paths = self.get_selected_paths()
        if not ActionPolicy.enabled('export', self._action_context(paths, revalidate=True)):
            self.show_error(t("无法导出"), t("请先选择表情"))
            return
        import shutil
        directory = QFileDialog.getExistingDirectory(self, t("选择导出目标文件夹"), "")
        if not directory:
            return
        count = 0
        for path in dict.fromkeys(paths):
            if not self.storage.availability.exists(path, revalidate=True):
                continue
            record = self.storage.resource_of(path)
            original = record["display_name"] if record else os.path.basename(path)
            try:
                shutil.copy2(path, self._unique_path(directory, original))
                count += 1
            except OSError as exc:
                self.show_error(t("导出失败"), str(exc))
                return
        self.show_success(t("导出完成"), t('{value_0} 项 → {value_1}').format(value_0=count, value_1=directory))

    @staticmethod
    def _unique_path(directory, original_name):
        base, ext = os.path.splitext(original_name)
        target = os.path.join(directory, original_name)
        counter = 1
        while os.path.exists(target):
            target = os.path.join(directory, f"{base}({counter}){ext}")
            counter += 1
        return target

    # ==================================================================
    # Menus
    # ==================================================================
    def _show_filter_menu(self):
        self.filter_flyout.toggle(self.filter_state)

    def _update_filter(self, key, value):
        setattr(self.filter_state, key, value)
        self.filter_flyout.sync(self.filter_state)
        self.refresh_content()

    def _clear_filter(self):
        self.filter_state = FilterState()
        self.active_tags.clear()
        self.search_keyword = ""
        self.search_box.blockSignals(True)
        self.search_box.setText("")
        self.search_box.blockSignals(False)
        self._search_timer.stop()
        self.refresh_content()

    def show_context_menu(self, widget, position):
        self.preview_controller.cancel()
        entry = widget.content_entry
        self._selection_parents[entry['path']] = entry['_parent']
        mixed=any(e['kind']=='node' for e in self._selected_entries())
        if entry['path'] not in self.selected_keys or mixed:
            self._select_single(entry['path'])
            if mixed:self.feedback_host.toast(t('右键菜单仅操作当前表情。'))
        from fluent_ui.components import browse_focus
        menu = self._build_resource_menu(widget)
        browse_focus.prepare_pointer_menu(menu, self.window())
        menu.exec(widget.mapToGlobal(position))

    def show_node_context_menu(self, widget, position):
        self._build_node_context_menu(widget).exec(widget.mapToGlobal(position))

    def _build_node_context_menu(self, widget):
        menu = RoundMenu(parent=self)
        for icon, label, callback in (
            (FIF.FOLDER, '打开', lambda: self.set_node(widget.node_id)),
            (FIF.DOWN, '展开 / 折叠内容', lambda: self.toggle_node_expansion(widget.node_id)),
        ):
            item = translated(Action, icon, label, parent=menu)
            item.triggered.connect(callback)
            menu.addAction(item)
        return menu

    def _add_ocr_actions(self,menu,paths):
        from fluent_ui.components.ocr_controls import request_recognition,edit_text
        from services.ocr_service import ocr_service
        service=ocr_service(self.storage)
        for title,force in [('识别文字',False),('重新识别文字',True)]:
            item=translated(Action,FIF.SCAN_TEXT,title,parent=menu)
            item.setEnabled(bool(paths) and service.available)
            item.triggered.connect(lambda checked=False,force=force:request_recognition(self,self.storage,paths,force))
            menu.addAction(item)
        if len(paths)==1:
            item=translated(Action,FIF.DOCUMENT,'查看与编辑文字',parent=menu)
            item.triggered.connect(lambda:edit_text(self,self.storage,paths[0]));menu.addAction(item)

    def _build_resource_menu(self, widget):
        path = widget.image_path
        paths = self.get_selected_paths() if path in self.selected_keys else [path]
        paths = paths or [path]
        parent = widget.content_entry['_parent']
        menu = RoundMenu(parent=self)
        def action(icon, title, callback, enabled=True):
            item = translated(Action, icon, title, parent=menu)
            item.setEnabled(enabled)
            item.triggered.connect(callback)
            menu.addAction(item)
            return item
        single = len(paths) == 1
        context = self._action_context(paths, revalidate=True)
        if self.mode == 'normal' and ActionPolicy.enabled('send', context):
            from services.send_intent import SendIntent, configured_intent
            mode = configured_intent(self.config)
            index = self.storage.index
            resource_id = widget.entry_id
            watch = index.watch_resource_binding(resource_id)
            binding = (watch, watch.state)
            # Only quick browsing observes the pointer target before opening this
            # menu. Copy-only mode never proactively inspects an input target.
            target = (self.send_target_service.capture_quick_gesture(int(self.window().winId()))
                      if mode is SendIntent.QUICK_SEND else None)
            expected = (resource_id, index, target, binding)
            action(FIF.COPY, '复制表情',
                   lambda: self.use_resource(path, expected=(resource_id,index,None,binding),
                                             intent=SendIntent.COPY_ONLY))
            action(FIF.SEND, '发送表情',
                   lambda: self.use_resource(path, expected=expected,
                                             intent=SendIntent.QUICK_SEND))
            menu.addSeparator()
        from fluent_ui.components.category_menu import CategoryTargetMenu
        nodes = self.storage.index.nodes()
        category_records = {node['id']: node for node in nodes}
        category_rows = self.storage.node_choice_rows(nodes=nodes)
        for copy, title, icon in ((True, '加入分类', FIF.COPY), (False, '移动到分类', FIF.MOVE)):
            can_move = any(self._selection_parents.get(p, parent) != ROOT for p in paths)
            branch=CategoryTargetMenu(title,self.storage,lambda target,c=copy:self.assign_resources(paths,target,copy=c),menu,
                                      snapshot=category_rows,records=category_records)
            branch.setIcon(icon);menu.addMenu(branch)
            if not (ActionPolicy.enabled('category_membership', context) and (copy or can_move)):
                branch.menuItem.setFlags(branch.menuItem.flags()&~Qt.ItemIsEnabled)
        if context.active_view != ROOT:
            action(FIF.REMOVE, '从当前分类移除', self._batch_remove_membership,
                   ActionPolicy.enabled('remove_from_category', context))
        action(FIF.TAG, '编辑标签', lambda: self._open_tag_editor(paths), ActionPolicy.enabled('tag_edit', context))
        self._add_ocr_actions(menu,paths)
        menu.addSeparator()
        # Revealing the file replaces the path tooltip the cards used to show.
        action(FIF.FOLDER, '在文件资源管理器中显示', lambda: self.reveal_in_explorer(path),
               ActionPolicy.enabled('show_in_explorer', context))
        action(FIF.COPY, '复制文件路径', lambda: self._copy_paths(paths), ActionPolicy.enabled('copy_path', context))
        action(FIF.SHARE, '导出所选表情', self._execute_batch_export, ActionPolicy.enabled('export', context))
        if ActionPolicy.enabled('thumbnail_frame', context) or (single and not context.existing):
            menu.addSeparator()
        if single and not context.existing:
            action(FIF.LINK, '重新绑定文件…', lambda: self.rebind_resource(path))
        if ActionPolicy.enabled('thumbnail_frame', context):
            action(FIF.PHOTO, '选择缩略图…', lambda: self._choose_thumbnail_frame(path))
        menu.addSeparator()
        action(FIF.CATEGORY_ICON, '设为当前分类图标', lambda: self._set_category_icon(path, context.active_view),
               context.active_view != ROOT and ActionPolicy.enabled('set_icon', context))
        action(FIF.APPLICATION_ICON, '设为软件图标', lambda: self._set_application_icon(path),
               ActionPolicy.enabled('set_icon', context))
        menu.addSeparator()
        action(FIF.DELETE, ActionPolicy.delete_label(context), self._batch_delete,
               ActionPolicy.enabled('delete', context))
        return menu

    # -- resource operations -------------------------------------------
    def _action_context(self, paths=None, *, revalidate=False):
        return ActionContext.build(self.storage, self.get_selected_paths() if paths is None else paths,
                                   self.content_scope_node(), revalidate=revalidate)

    def _availability_changed(self, changes):
        self.renderer.loader.invalidate([path for _, path, _ in changes])
        if getattr(self.storage,'_library_switching',False):
            self._deferred_library_read=True
            return
        # The model accepts resource IDs as well as paths; IDs avoid path scans.
        self.refresh_content_incremental(
            reason='availability', paths=[identity for identity, _, _ in changes], parents=set())

    def _copy_paths(self, paths):
        if ActionPolicy.enabled('copy_path', self._action_context(paths)):
            QApplication.clipboard().setText('\n'.join(paths))
            self.feedback_host.toast(t('已复制文件路径'))

    def _quick_tag(self, path, tag):
        if self._apply_resource_tags([path], [tag], 'quick_tag'):
            self.show_success(t("标签已更新"), tag, quiet=True)

    def _open_tag_editor(self, paths):
        if not ActionPolicy.enabled('tag_edit', self._action_context(paths)):
            return
        from fluent_ui.components import browse_focus
        with browse_focus.modal_edit(self.window()):
            dialog = dialogs.TagEditorDialog(self.window(), self.storage, paths)
            accepted = dialog.exec()
        if accepted and dialog.changed_resource_ids:
            self.refresh_content_incremental(
                reason='tag_editor', paths=dialog.changed_resource_ids, parents=set())

    def _reload_resource_thumbnail(self, path):
        self.renderer.loader.invalidate([path])
        self.refresh_content_incremental(reason='thumbnail', paths=[path], parents=set())
        self.representative_changed.emit(path)

    def _choose_thumbnail_frame(self, path):
        if not ActionPolicy.enabled('thumbnail_frame', self._action_context([path], revalidate=True)):
            return
        dialog = dialogs.FramePickerDialog(self.window(), self.storage, path)
        if not dialog.exec() or not getattr(dialog, 'changed', True):
            return
        # One resource mutation, one projection/cache refresh, irrespective of
        # how many category occurrences currently display this resource.
        self._reload_resource_thumbnail(path)
        self.show_success(t("缩略图帧已更新"), quiet=True)

    def _set_category_icon(self, path, node_id):
        if not ActionPolicy.enabled('set_icon', self._action_context([path], revalidate=True)):
            return
        self.storage.set_node_icon(node_id, path)
        self.sidebar._refresh_node_icon(node_id)
        self.show_success(t("分类图标已更新"), quiet=True)

    def _delete_single(self, path):
        self._select_single(path)
        self._batch_delete()

    def _set_application_icon(self, path):
        if not ActionPolicy.enabled('set_icon', self._action_context([path], revalidate=True)):
            return
        if not dialogs.confirm(self.window(), t('设置软件图标'), t('将此表情设为 NekoriEmojy 软件图标？'), ok_text=t('确认')):
            return
        if not ActionPolicy.enabled('set_icon', self._action_context([path], revalidate=True)):
            return
        from services.app_icon import ApplicationIconService
        try:
            ApplicationIconService(self.config, storage=self.storage).set_from_image(path)
        except Exception as exc:
            self.show_error(t("设置软件图标失败"), str(exc))
            return
        self.reload_application_icon()
        self.show_success(t("软件图标已更新"), quiet=True)

    def reload_application_icon(self):
        window = self.window()
        if hasattr(window, "reload_application_icon"):
            window.reload_application_icon()

    # ==================================================================
    # Missing handling
    # ==================================================================
    def rebind_resource(self, path):
        record = self.storage.resource_of(path)
        if not record:
            self.show_error(t("重新绑定失败"), t("表情记录不存在"))
            return
        chosen, _ = QFileDialog.getOpenFileName(self.window(), t("重新绑定文件"), "", t("所有文件 (*.*)"))
        if not chosen:
            return
        try:
            target = self.storage.rebind_resource(record["id"], chosen)
        except Exception as exc:
            self.show_error(t("重新绑定失败"), str(exc))
            return
        self.renderer.loader.invalidate([path, target])
        self.refresh_content_incremental(reason='rebind', paths=[record['id']], parents=set())
        self._request_recent_read()
        self.show_success(t("重新绑定成功"), t("分类、排序、标签与已有元数据均已保留"), quiet=True)

    def forget_resource(self, path):
        if not ActionPolicy.enabled('forget', self._action_context([path], revalidate=True)):
            return
        record = self.storage.resource_of(path)
        if not record:
            return
        if not dialogs.confirm(self.window(), t("删除表情记录"), t("删除这条表情记录？"),
                               ok_text=t("删除记录"), danger=True, code="FORGET",
                               hint=t("只删除索引记录，磁盘文件不会被改动。")):
            return
        if not ActionPolicy.enabled('forget', self._action_context([path], revalidate=True)):
            return
        self.storage.forget_resource(record["id"])
        self.sidebar.refresh_list(self.current_node)
        self.refresh_content_incremental(reason="forget")
        self.show_success(t("记录已删除"), quiet=True)

    # ==================================================================
    # Import
    # ==================================================================
    def import_paths_to(self, paths, node_id, position=None, *, source_kind=None):
        """Import into a category; without a placement the new items go first.

        An import with no explicit insertion point (clipboard paste, toolbar
        import, a folder dropped on the category as a whole) lands at the front
        of the canonical stream so the user immediately sees what arrived.
        Only a Placement Context or a precise drop point passes an index.
        """
        if not paths:
            return
        insert_position = 0 if position is None else position
        from services.resource_import import ImportTarget
        return self.imports.submit(paths,ImportTarget(node_id or ALL_RESOURCES,insert_position),self,source_kind=source_kind)

    def _queued_resources_committed(self,paths,parents):
        # The queue flushes committed resources at one boundary, including
        # terminal-only and replacement results. Task completion is not another refresh.
        self.renderer.loader.invalidate(paths)
        nodes=self.storage.index.nodes();counts=self.storage.node_counts()
        self.sidebar.sync_nodes(nodes,counts)
        self.refresh_content_incremental(reason='queued_import',paths=set(paths),parents=parents,nodes=nodes,counts=counts)

    def _sync_background_tasks(self):
        host=self.feedback_host
        deferred=[]
        for key,request in tuple(self.imports.requests.items()):
            if key in self._dismissed_recovery_notices and request.state in {'interrupted','waiting_source'}:
                deferred.append(key)
                if key in host.named_tasks:host.remove_task(key)
                continue
            job=self.ocr.jobs.get(key,{})
            state=request.state;details='\n'.join(request.errors)
            caption=None
            summary=t('新增 {saved} 张，已处理重复 {duplicates} 张，跳过 {skipped} 张，失败 {failed} 张').format(
                saved=request.saved,duplicates=request.duplicates,skipped=request.skipped,failed=request.failed)
            if state=='waiting':title=t('等待导入表情');outcome='waiting';done=0;total=request.total
            elif state in {'interrupted','waiting_source','ocr_interrupted'}:
                title=t('发现未完成导入任务');outcome='interrupted';done=request.done;total=request.total
                summary=t(request.phase)
                if state=='ocr_interrupted':title=t('发现未完成 OCR 任务');summary=str(job.get('error',''))
            elif state=='decision':
                title=t('等待处理重复表情（{count}）').format(count=request.conflicts)
                outcome='waiting';done=0;total=0
            elif state=='stopping':title=t('正在取消…');outcome='waiting';done=0;total=0
            elif state=='stop_failed':title=t('导入失败');outcome='error';done=request.done;total=request.total
            elif state=='finalizing':title=t('正在更新图库');outcome='running';done=0;total=0
            elif state=='running':title=t('正在导入表情');outcome='running';done=request.done;total=request.total
            elif state=='recognizing':
                title=t('正在识别新表情文字');outcome='running'
                done=sum(job.get(k,0) for k in ('done','failed','skipped'));total=job.get('total',0)
            else:
                title=(t('导入部分完成') if request.failed else t('导入处理完成')) if state=='completed' else t('导入失败') if state=='failed' else t('导入处理已停止')
                outcome='error' if state=='failed' else 'cancelled' if state=='cancelled' else 'partial' if request.failed else 'success'
                done=request.done;total=request.total
            if getattr(request,'kept',0):summary+=' · '+t('其中保留独立条目 {count} 张').format(count=request.kept)
            if request.kind=='migration' and state not in {'recognizing','decision','finalizing','interrupted','waiting_source','ocr_interrupted'}:
                title=t('等待 Suzu 迁移') if state=='waiting' else t('正在 Suzu 迁移') if state=='running' else (t('Suzu 迁移部分完成') if request.failed else t('Suzu 迁移完成')) if state=='completed' else t('Suzu 迁移失败') if state=='failed' else t('Suzu 迁移已停止')
                if state in {'waiting','running'}:
                    # The task title is the only persistent text bound to this
                    # job; the content stays as its tooltip/summary. Both are
                    # cleared by the normal terminal states below.
                    title=t('等待迁移，勿动数据') if state=='waiting' else t('迁移中，勿动源数据')
                    phase=getattr(request,'phase','')
                    if phase in {'恢复分类关系','整理资源顺序','完成迁移收尾'}:title+=' · '+t(phase)
                    summary+='\n'+t('迁移期间请保持源数据可用，不要移动或删除源文件；Nekori 只读取源数据，不会修改它。')
            if job.get('failed') and state!='failed':
                summary+=' · '+t('文字识别失败 {count} 张').format(count=job['failed'])
                details+='\n'+job.get('error','')
                if outcome=='success':outcome='partial'
            if state=='completed' and request.kind!='migration' and not request.failed and not job.get('failed') and not getattr(request,'kept',0):
                if request.saved and not (request.duplicates or request.skipped):
                    caption=t('导入完成 · 新增 {added} 张').format(added=request.saved)
                elif request.skipped and not (request.saved or request.duplicates):
                    caption=t('处理完成 · 跳过 {skipped} 张').format(skipped=request.skipped)
            host.upsert_task(key,title,current=done,total=total,state=outcome,content=summary,kind='import',caption=caption,
                cancel=lambda k=key:self.imports.cancel(k),details=details.strip(),
                resume=(lambda k=key,kind='ocr' if state=='ocr_interrupted' else 'import':self._recovery_options(k,kind)) if state in {'interrupted','waiting_source','ocr_interrupted'} else (lambda k=key:self.imports.cancel(k)) if state=='stop_failed' else None,
                action_text=t('查看恢复选项') if state in {'interrupted','waiting_source','ocr_interrupted'} else t('重试') if state=='stop_failed' else None,
                abandon=(lambda k=key,kind='ocr' if state=='ocr_interrupted' else 'import':self._confirm_abandon_recovery(k,kind)) if state in {'interrupted','waiting_source','ocr_interrupted'} else None,
                dismiss=(lambda k=key:self._dismiss_import_recovery(k)) if state in {'interrupted','waiting_source'} else None,
                phase=request.phase if request.phase in {'恢复分类关系','整理资源顺序','完成迁移收尾'} else state)
        group='deferred_import_recovery'
        if deferred:
            host.upsert_task(group,t('未完成任务'),content=str(len(deferred)),state='info',
                kind='import',resume=self._deferred_import_recovery,action_text=t('查看恢复选项'),
                announce=False,dismissible=False)
        elif group in host.named_tasks:
            host.remove_task(group)
        for key,job in tuple(self.ocr.jobs.items()):
            request=self.imports.requests.get(key)
            if request is not None and not (request.state=='failed' and job.get('origin')=='import'):continue
            # A partial QQ import can fail to attach resources and still hand
            # off valid images. Preserve both outcomes under separate UI keys.
            notice_key='ocr:'+key if request is not None else key
            if job['state'] in {'completed','cancelled'} and key not in self.ocr.session_jobs:continue
            done=sum(job.get(k,0) for k in ('done','failed','skipped'));state=job['state']
            outcome=state if state in {'cancelled','interrupted'} else 'running' if state=='running' else ('partial' if job.get('done') or job.get('skipped') else 'error') if job.get('failed') else 'success' if state=='completed' else state
            title=t('重新识别全部表情') if job.get('force') and job.get('origin')=='library' else t('补充识别') if job.get('origin')=='library' else t('识别表情文字')
            content=t('表情 {done}/{total} 张，失败 {failed} 张，跳过 {skipped} 张').format(done=done,total=job.get('total',0),failed=job.get('failed',0),skipped=job.get('skipped',0))
            if state in {'cancelled','interrupted','waiting_source'}:title=t('文字识别已停止')
            resume=(lambda k=key,f=job.get('force',False):self.ocr.supplement(force=f,job_id=k)) if job.get('origin')=='library' and state in {'cancelled','interrupted'} else None
            if state in {'interrupted','waiting_source'}:
                title=t('发现未完成 OCR 任务');outcome='interrupted'
                resume=lambda k=key:self._recovery_options(k,'ocr')
                if job.get('error'):content+='\n'+str(job['error'])
            host.upsert_task(notice_key,title,current=done,total=job.get('total',0),state=outcome,content=content,kind='ocr',
                cancel=lambda k=key:self.ocr.cancel(job_id=k),resume=resume,details=job.get('error',''),phase=state,
                abandon=(lambda k=key:self._confirm_abandon_recovery(k,'ocr')) if state in {'interrupted','waiting_source'} else None)

    def _dismiss_import_recovery(self,key):
        import sqlite3
        from services.task_recovery import ImportCheckpoint
        try:
            ImportCheckpoint(self.storage,key).dismiss_notification()
        except (OSError,sqlite3.Error,ValueError):
            self.show_error(t('保存设置失败'))
            return False
        self._dismissed_recovery_notices.add(key)
        self._schedule_task_refresh()
        return True

    def _deferred_import_recovery(self):
        from fluent_ui.components.dialogs import NekoriDialog
        from PySide6.QtWidgets import QListWidget
        from pathlib import Path
        keys=[key for key,request in self.imports.requests.items()
              if key in self._dismissed_recovery_notices and request.state in {'interrupted','waiting_source'}]
        if not keys:return
        dialog=NekoriDialog(self.window(),t('未完成任务'))
        listing=QListWidget(dialog)
        listing.setMinimumHeight(126)
        for index,key in enumerate(keys,1):
            request=self.imports.requests[key]
            filename=Path(request.sources[0]).name if request.sources else t('发现未完成导入任务')
            listing.addItem(f'{index}. {filename} · {request.done}/{request.total}')
        listing.setCurrentRow(0)
        dialog.add_widget(listing)
        def open_task(*_):
            row=listing.currentRow()
            if 0<=row<len(keys):
                dialog.accept()
                self._recovery_options(keys[row],'import')
        listing.itemDoubleClicked.connect(open_task)
        dialog.add_button('查看恢复选项',on_click=open_task)
        def abandon_selected():
            row=listing.currentRow()
            if not 0<=row<len(keys) or not self._confirm_abandon_recovery(keys[row],'import',dialog):return
            keys.pop(row);listing.takeItem(row)
            for index in range(listing.count()):
                item=listing.item(index)
                item.setText(f'{index+1}. '+item.text().split('. ',1)[1])
            if not keys:dialog.accept()
        dialog.add_button('放弃任务',role='danger',on_click=abandon_selected)
        dialog.add_button('关闭',on_click=dialog.reject)
        dialog.setModal(False)
        dialog.show()
        self._deferred_recovery_dialog=dialog

    def _confirm_abandon_recovery(self,key,kind,parent=None):
        import sqlite3
        from fluent_ui.components.dialogs import NekoriDialog
        service=self.imports if kind=='import' else self.ocr
        def pending():
            if kind=='import':
                request=self.imports.requests.get(key)
                state=request.state if request else None
            else:
                state=self.ocr.jobs.get(key,{}).get('state')
            return state in {'interrupted','waiting_source'}
        if not pending():return False
        dialog=NekoriDialog(parent or self.window(),t('放弃任务'))
        dialog.add_hint('放弃后将不再继续此任务，已完成的内容和源文件会保留。')
        keep=dialog.add_button('保留任务',on_click=dialog.reject)
        drop=dialog.add_button('放弃任务',role='danger',on_click=dialog.accept)
        drop.setAutoDefault(False)
        keep.setDefault(True);keep.setFocus()
        confirmed=dialog.exec()==dialog.DialogCode.Accepted
        dialog.deleteLater()
        if not confirmed or not pending():return False
        try:
            receipt=service.abandon(key)
            if kind=='import' and receipt is None:return False
            if receipt is not None:
                from fluent_ui.components.ocr_controls import on_ocr_commit
                request=self.imports.requests.get(key)
                notice_key='ocr:'+key if kind=='ocr' and request is not None and request.state=='failed' else key
                on_ocr_commit(receipt,self,lambda err:self._forget_abandoned_notice(notice_key) if err is None else None)
                return True
        except (RuntimeError,OSError,sqlite3.Error,ValueError) as exc:
            self.show_error(t(str(exc)))
            return False
        self._forget_abandoned_notice(key)
        return True

    def _forget_abandoned_notice(self,key):
        self._dismissed_recovery_notices.discard(key)
        self._sync_background_tasks()
        if key in self.feedback_host.named_tasks:self.feedback_host.remove_task(key)

    def _recovery_options(self,key,kind):
        from fluent_ui.components.dialogs import NekoriDialog
        from PySide6.QtWidgets import QLabel
        service=self.imports if kind=='import' else self.ocr
        dialog=NekoriDialog(self.window(),t('未完成任务'))
        label=QLabel(t('继续仅处理未完成部分；放弃不会删除已完成成果。'),dialog)
        reason=self.imports.recovery_block_reason(key) if kind=='import' else '' if self.ocr.has_checkpoints(key) else '此任务没有可靠的恢复清单'
        if reason:label.setText(t(reason)+'\n'+label.text())
        label.setWordWrap(True);dialog.add_widget(label)
        def resume():
            try:
                receipt=service.resume(key)
                if kind=='ocr' and receipt is not None:
                    from fluent_ui.components.ocr_controls import on_ocr_commit
                    dialog.setEnabled(False)
                    def committed(error):
                        dialog.setEnabled(True)
                        if error is None:dialog.accept()
                        else:label.setText(str(error))
                    on_ocr_commit(receipt,dialog,committed)
                    return
            except RuntimeError as exc:
                label.setText(t(str(exc)));return
            if kind=='import' and key in self._dismissed_recovery_notices:
                self._dismissed_recovery_notices.discard(key)
            dialog.accept()
        dialog.add_button('继续任务',on_click=resume,enabled=not reason)
        dialog.add_button('暂不继续',on_click=dialog.reject)
        def abandon():
            if self._confirm_abandon_recovery(key,kind,dialog):dialog.accept()
        dialog.add_button('放弃任务',role='danger',on_click=abandon)
        dialog.setModal(False);dialog.setWindowModality(Qt.NonModal)
        dialog.show();self._recovery_dialog=dialog

    def _on_import_progress(self, current, total):
        self.task_status.update(t('正在处理: {value_0} / {value_1}').format(value_0=current, value_1=total), current=current, total=total)

    def _on_import_finished(self, saved_count, skipped_count, failed_count, silent=False, folder_stats=None):
        if self._import_info_bar:
            self._import_info_bar.close()
            self._import_info_bar = None
        # The sidebar only gains counts; the gallery inserts just the new cards
        # instead of reloading the page the user is looking at.
        self.sidebar.refresh_list(self.current_node)
        self.refresh_content_incremental(reason='import')
        parts = []
        if saved_count:
            parts.append(t("导入 {count} 项").format(count=saved_count))
        if skipped_count:
            parts.append(t("跳过重复 {count} 项").format(count=skipped_count))
        if failed_count:
            parts.append(t("失败 {count} 项").format(count=failed_count))
        self.task_status.finish(t('导入完成'), '，'.join(parts),
                                outcome=('partial' if saved_count or skipped_count else 'error') if failed_count else 'success')

    def _start_background_import(self, filepaths, delete_after=False, silent=False,
                                 target_category=None, folder_stats=None, file_categories=None):
        """Legacy signature kept for the inbox and clipboard paths."""
        node_id = ALL_RESOURCES
        if target_category and target_category not in ("全部表情", "未分类", "全部资源"):
            try:
                node_id = self.storage.resolve_category(target_category)
            except KeyError:
                node_id = ALL_RESOURCES
        from services.resource_import import ImportTarget
        return self.imports.submit(filepaths,ImportTarget(node_id),self,delete_after=delete_after)

    def _import_dropped_folders(self, folders, local_files):
        self._start_background_import([*folders, *local_files], target_category=self.content_scope_node())

    def handle_global_paste(self):
        """Ctrl+V: paste into the current category, appended."""
        self.paste_into(Placement(self.content_scope_node(), None, None, False,
                                  self._exact_placement_available()))

    def paste_into(self, placement):
        """Paste using a placement resolved from where the user clicked."""
        parent = placement.parent or self.content_scope_node()
        position = placement.resolved_position()
        return self.paste_clipboard_to(parent, position)

    def paste_clipboard_to(self, parent, position=None, *, background=False, notify=None):
        """One clipboard command, with an explicit target even while hidden."""
        data_type, data = self.clipboard.get_data_from_clipboard()
        return self._import_clipboard_payload(parent,data_type,data,position,background=background,notify=notify)

    def paste_mime_to(self,parent,mime,position=None):
        from services.clipboard import ClipboardService
        kind,data=ClipboardService.importable_payload(mime,self.storage.SUPPORTED_FORMATS)
        return self._import_clipboard_payload(parent,kind,data,position)

    def _import_clipboard_payload(self,parent,data_type,data,position=None,*,background=False,notify=None,source_kind=None):
        notify = notify or self.feedback_host.toast
        source_kind=source_kind or {'file':'local_file','image':'clipboard_image','image_bytes':'ole_image','network_url':'clipboard_url'}.get(data_type,'unknown')
        if data_type == 'file':
            data=[p for p in data if p.lower().endswith(self.storage.SUPPORTED_FORMATS) or os.path.isdir(p)]
            if not data:
                from services.crash_evidence import record_import
                record_import('', 'receive', 'unsupported_source')
                notify(t('剪贴板中没有可导入的表情'));return
            from services.resource_import import ImportTarget
            return self.imports.submit(data,ImportTarget(parent,position if background or position is not None else 0),self,background=background,source_kind=source_kind)
        elif data_type == 'image':
            from services.resource_import import ImportTarget
            return self.imports.submit([data.copy()],ImportTarget(parent,position),self,background=background,source_kind=source_kind)
        elif data_type == 'image_bytes':
            from services.resource_import import ImportTarget
            return self.imports.submit([data],ImportTarget(parent,position),self,background=background,source_kind=source_kind)
        elif data_type == 'network_url':
            # A download finishes later, so an index captured now could point
            # into a stream that changed meanwhile; it appends by design.
            from services.resource_import import ImportTarget
            return self.imports.submit([data],ImportTarget(parent,position),self,background=background,source_kind=source_kind)
        else:
            from services.crash_evidence import record_import
            record_import('', 'receive', 'unsupported_source')
            notify(t('剪贴板中没有可导入的表情'))

    # ==================================================================
    # Exchange packages (Suzu share format, kept for compatibility)
    # ==================================================================
    def _import_exchange_package(self):
        from services.exchange_import import ExchangeImportService
        from fluent_ui.components.exchange_task_dialog import run_exchange_task
        if self.import_thread is not None and self.import_thread.isRunning():
            self.show_error(t("导入中"), t("请等待当前导入任务完成"))
            return
        path, _ = QFileDialog.getOpenFileName(self.window(), t("导入表情合集"), "", t("表情合集 (*.zip)"))
        if not path:
            return
        service = ExchangeImportService(storage=self.storage)
        try:
            saved, skipped = run_exchange_task(
                self.window(), "正在导入表情合集", lambda progress: service.import_zip(path, progress))
            self.storage.force_reload()
            self.sidebar.refresh_list(self.current_node)
            self.on_images_changed()
            message = t('新增 {value_0} 个，未新增 {value_1} 个；重复项仍可能合并分类关系或标签。').format(value_0=saved, value_1=skipped)
            if service.warnings:
                message += "\n" + "\n".join(map(str, service.warnings))
            self.show_success(t("导入完成"), message)
        except Exception as exc:
            self.show_error(t("导入失败"), str(exc))

    def _export_all_exchange_package(self, owner=None):
        self._export_exchange_package(owner=owner)

    def _export_selected_categories_exchange_package(self, owner=None):
        owner = owner or self.window()
        from fluent_ui.components.feedback import feedback_for
        from PySide6.QtWidgets import QDialog, QListWidget, QListWidgetItem
        categories = self.storage.get_all_categories()
        if not categories:
            feedback_for(owner).notice(t("无法导出"), t("请先创建分类"), error=True)
            return
        dialog = dialogs.NekoriDialog(owner, t("选择要导出的分类"))
        layout = dialog.body
        scope_hint = translated(QLabel, '仅导出所选分类直接包含的表情；子分类需要单独选择。', dialog)
        scope_hint.setWordWrap(True)
        layout.addWidget(scope_hint)
        choices = QListWidget(dialog)
        for name in categories:
            item = QListWidgetItem(name, choices)
            item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
            item.setCheckState(Qt.Unchecked)
        layout.addWidget(choices)
        dialog.add_button(t("取消"), on_click=dialog.reject)
        accept_button = dialog.add_button(t("确定"), role="primary", on_click=dialog.accept, enabled=False)
        choices.itemChanged.connect(lambda _: accept_button.setEnabled(
            any(choices.item(i).checkState() == Qt.Checked for i in range(choices.count()))))
        dialog.resize(360, 420)
        if dialog.exec() == QDialog.Accepted:
            selected = [choices.item(i).text() for i in range(choices.count())
                        if choices.item(i).checkState() == Qt.Checked]
            self._export_exchange_package(selected, owner=owner)

    def _export_exchange_package(self, selected_categories=None, owner=None):
        owner = owner or self.window()
        from fluent_ui.components.feedback import feedback_for
        from services.exchange_export import ExchangeExportService
        from services.export_control import ExportCancelled
        from fluent_ui.components.exchange_task_dialog import run_exchange_task
        path, _ = QFileDialog.getSaveFileName(
            owner, t("导出表情合集"), "SuzuEmojy.zip", t("表情合集 (*.zip)"))
        if not path:
            return
        if not path.lower().endswith(".zip"):
            path += ".zip"
        try:
            service = ExchangeExportService(storage=self.storage)
            manifest = run_exchange_task(owner, "正在导出表情合集", lambda progress, cancel:
                service.export_zip(path, selected_categories, progress, cancel_check=cancel), cancellable=True)
            message = t('表情合集已保存到\n{value_0}').format(value_0=path)
            if manifest.get("skipped"):
                message += "\n" + t("有 {count} 个文件未能导出（如格式不支持或读取失败）。").format(count=len(manifest['skipped']))
            feedback_for(owner).notice(t("导出完成"), message) if manifest.get("skipped") else feedback_for(owner).toast(t("导出完成"), message)
        except ExportCancelled:
            feedback_for(owner).notice(t('导出已停止'), t('未完成的临时文件已清理，原有目标文件保持不变。'))
        except Exception as exc:
            feedback_for(owner).notice(t("导出失败"), str(exc), error=True)

    # ==================================================================
    # Drag & drop in the content area
    # ==================================================================
    def _cancel_tab_hover(self):
        self._tab_hover_timer.stop()
        self._tab_hover_node = None
        self._tab_drop_feedback.clear()

    def _clear_tab_drop(self):
        self._cancel_tab_hover()
        if self._tab_drag_session is not None and self.sidebar.tree._drag_session is self._tab_drag_session:
            self.sidebar.tree.end_drag_session()
        self._tab_drag_session = None

    def _tab_drop_target(self, point, mime):
        tabs = self.category_tabs
        index = tabs.tabAt(point)
        if (not tabs._tab_viewport().contains(point) or not 0 <= index < len(self._tab_nodes)
                or not tabs.content_tab_rect(index).contains(point)
                or self._dragged_kind(mime)[0] not in (RESOURCE_MIME, NODE_MIME)):
            return INVALID_TARGET, None
        node_id = self._tab_nodes[index]
        # Use the tree's existing category identity, order-mode and whole-block
        # ancestry checks. An invalid node target cannot navigate on dwell.
        target = self.sidebar.tree.resolve_category_target(node_id, .5, mime)
        return target, tabs.content_tab_rect(index)

    def _track_tab_drop(self, event, *, commit=False):
        session = self._tab_drag_session
        target, rect = self._tab_drop_target(event.position().toPoint(), event.mimeData())
        if session is None or not session.supported or not target.valid:
            self._cancel_tab_hover()
            event.ignore()
            if commit:
                self._clear_tab_drop()
            return
        self.preview_controller.cancel()
        if commit:
            try:
                if self.sidebar.tree.commit_target(target, event.mimeData(),
                        self.category_tabs.mapToGlobal(event.position().toPoint())):
                    event.acceptProposedAction()
                else:
                    event.ignore()
            finally:
                self._clear_tab_drop()
            return
        self._tab_drop_feedback.show_target(INTO, rect)
        if self._tab_hover_node != target.container_id:
            self._tab_hover_timer.stop()
            self._tab_hover_node = target.container_id
            if target.container_id != self.content_scope_node():
                self._tab_hover_timer.start()
        event.acceptProposedAction()

    def _activate_drag_tab(self):
        session = self._tab_drag_session
        node_id = self._tab_hover_node
        if session is None or session.operation.state != 'dragging' or node_id not in self._tab_nodes:
            return
        from PySide6.QtCore import QMimeData
        mime = QMimeData()
        mime.setData(session.kind, json.dumps(session.payload).encode('utf-8'))
        target = self.sidebar.tree.resolve_category_target(node_id, .5, mime)
        if target.valid:
            self._on_category_tab(self._tab_nodes.index(node_id))

    def _over_content(self, position):
        """Whether a GalleryInterface point is inside the gallery itself.

        The sidebar, the tag panel and the context strip are siblings inside
        this widget: a drag that none of them accepts must not silently become
        a gallery drop measured from a point in another panel.
        """
        # A cold location change deliberately leaves the old projection
        # visible but inert. Drag events can still reach its viewport or
        # bubble to this widget; the old rows must not name a drop target.
        return (self.scroll_area.isEnabled()
                and viewport_rect(self.scroll_area, self).contains(position))

    def _dragged_kind(self, mime):
        """What is travelling, in the contract's terms."""
        for mime_type, effect in ((RESOURCE_MIME, MOVE), (NODE_MIME, MOVE),
                                  (TAG_MIME, None)):
            if mime.hasFormat(mime_type):
                return mime_type, effect
        from services.clipboard import ClipboardService
        if ClipboardService.advertises_import(mime):
            return 'urls', IMPORT
        return None, None

    def _hit_test(self, position):
        """Nearest rendered entry, its index, its rect and which side was hit.

        Measured against the flow index, which already holds one rectangle per
        entry, instead of every realized card: it is both cheaper and complete,
        because the pointer can only be over a place the layout knows about.
        """
        point = self.grid_container.mapFrom(self, position)
        # The whole visible gap before a full-width category belongs to its
        # sibling boundary, including the half nearest an expanded child's
        # final resource row. Horizontal proximity must not change the parent.
        next_row = bisect_right(self.renderer.index.tops, point.y())
        if next_row < len(self._entries):
            rect = self.renderer.index.rects[next_row]
            entry = self._entries[next_row]
            if entry['kind'] == 'node' and 0 < rect.top()-point.y() <= 4:
                return entry, next_row, rect, False
        index=self.renderer.index.nearest(point)
        if index is None:return None,-1,None,False
        best,rect=self._entries[index],self.renderer.index.rects[index]
        # A vertical row gap denotes the boundary between rows regardless of
        # which column is nearest. Paste and drop must name the same slot.
        if best['kind']=='resource' and not rect.top()<=point.y()<=rect.bottom():
            if point.y()<rect.top():
                index=bisect_right(self.renderer.index.tops,rect.top()-1)
                best,rect=self._entries[index],self.renderer.index.rects[index]
                return best,index,rect,False
            end=bisect_right(self.renderer.index.tops,rect.top())
            index=end-1
            best,rect=self._entries[index],self.renderer.index.rects[index]
            return best,index,rect,True
        after=(point.y()>rect.center().y() if best['kind']=='node' else point.x()>rect.center().x())
        return best,index,rect,after

    def _nearest_entry(self, pos):
        entry, _index, _rect, after = self._hit_test(pos)
        return entry, after

    def _node_insert_index(self, parent, target_node, placement, moving):
        """Canonical slot next to `target_node` once the moving block is out."""
        session = getattr(self, '_gallery_drag_session', None)
        streams = session.streams if session is not None else {}
        if parent not in streams:
            streams[parent] = tuple(row['id'] for row in self.storage.index.content(parent))
        from services.manual_order import insertion_position
        return insertion_position(streams[parent], moving, target_node,
                                  placement in (INSERT_AFTER, APPEND))

    def _category_insertion_rect(self, index, placement, rect):
        """Keep the existing line painter at the actual mixed-flow boundary."""
        rect = QRect(rect)
        rects = self.renderer.index.rects
        if placement == INSERT_BEFORE:
            previous = rects[index-1].bottom() if index else rect.top()-5
            line = (previous+rect.top())//2
            rect.moveTop(line+5)  # shared indicator_rect draws at top-5
        else:
            end = index+1
            depth = self._entries[index].get('_depth', 0)
            while end < len(self._entries) and self._entries[end].get('_depth', 0) > depth:
                end += 1
            bottom = rects[end-1].bottom()
            line = (bottom+rects[end].top())//2 if end < len(rects) else bottom+3
            rect.setBottom(line-3)  # shared indicator_rect draws at bottom+3
        return rect

    def _resolve_drop(self, position, mime):
        """One contract for every drag that reaches the gallery.

        Returns `(target, rect, vertical)`; `rect` is what the shared indicator
        is measured from and `vertical` says whether the insertion runs between
        two cards in a row or between two full-width rows.
        """
        kind, effect = self._dragged_kind(mime)
        if kind == TAG_MIME:
            entry, _index, rect, _after = self._hit_test(position)
            point = self.grid_container.mapFrom(self, position)
            if entry is None or not rect.contains(point):
                return INVALID_TARGET, None, False
            return tag_drop_target(entry['id'], category=entry['kind'] == 'node'), rect, False
        if kind is None:
            # Tags reorder against tags; the gallery is not a tag target.
            return INVALID_TARGET, None, False
        plain_order = not self.search_keyword.strip() and self.content_sort == 'manual'
        if kind == NODE_MIME and not plain_order:
            return INVALID_TARGET, None, False

        moving_nodes = set(parse_node_payload(mime.data(NODE_MIME))) if kind == NODE_MIME else set()
        entry, _index, rect, after = self._hit_test(position)
        if not plain_order:
            parent = entry['id'] if entry and entry['kind']=='node' else (entry['_parent'] if entry else self.content_scope_node())
            if kind == RESOURCE_MIME:
                from fluent_ui.components.drop_contract import parse_resource_sources
                paths=parse_list_payload(mime.data(RESOURCE_MIME))
                sources=parse_resource_sources(mime,paths) or self._resource_sources(paths)
                if not self._resource_drop_available(paths,parent,sources):
                    return INVALID_TARGET,None,False
            feedback = rect if entry and entry['kind']=='node' else QRect(
                self.grid_container.mapFrom(self.scroll_area.viewport(),self.available_gallery_rect().topLeft()),
                self.available_gallery_rect().size())
            return DropTarget(INTO,effect,parent,parent),feedback,False
        if entry is None or self._below_last_card(position):
            # The empty area under the last row means "at the end of this
            # location", not "next to whichever card happens to be closest".
            last = self.renderer.index.rects[-1] if self.renderer.index.rects else None
            if (not moving_nodes and self._entries and self._entries[-1]['kind']=='resource'
                    and self._entries[-1]['_parent']==self.content_scope_node()):
                return self._resource_slot(len(self._entries)-1, APPEND, effect)
            if any(self.sidebar.tree._is_descendant(self.content_scope_node(), source) for source in moving_nodes):
                return INVALID_TARGET, None, False
            return (DropTarget(APPEND, effect, None, self.content_scope_node(),
                               len(self.entry_model.entries_of(self.content_scope_node()))), last, False)

        if entry['kind'] == 'node':
            point = self.grid_container.mapFrom(self, position)
            placement = edge_placement(axis_ratio(rect, point, horizontal=False))
            parent = entry['id'] if placement == INTO else entry['_parent']
            if (entry['id'] in moving_nodes or
                    any(self.sidebar.tree._is_descendant(parent, source) for source in moving_nodes)):
                return INVALID_TARGET, None, False
            if placement == INTO:
                return DropTarget(INTO, effect, entry['id'], entry['id']), rect, False
            parent = entry['_parent']
            index = self._node_insert_index(parent, entry['id'], placement, moving_nodes)
            rect = self._category_insertion_rect(_index, placement, rect)
            return DropTarget(placement, effect, entry['id'], parent, index), rect, False

        parent = entry['_parent']
        if any(self.sidebar.tree._is_descendant(parent, source) for source in moving_nodes):
            return INVALID_TARGET, None, False
        point = self.grid_container.mapFrom(self, position)
        outside_row = point.y() < rect.top() or point.y() > rect.bottom()
        if outside_row:
            after = point.y() > rect.bottom()
        placement = INSERT_AFTER if after else INSERT_BEFORE
        if not moving_nodes:
            return self._resource_slot(_index, placement, effect)
        index = (self._node_insert_index(parent, entry['id'], placement, moving_nodes)
                 if moving_nodes else entry['position']+bool(after))
        return (DropTarget(placement, effect, entry['id'], parent,
                           index), rect, not outside_row)

    def _resource_slot(self, _index, placement, effect):
        entry = self._entries[_index]
        parent = entry["_parent"]
        rect = self.renderer.index.rects[_index]
        # Equivalent A-after/B-before share B's stable identity, including
        # a wrapped row. Never merge across a category/depth boundary.
        entries, rects = self._entries, self.renderer.index.rects
        if (placement == INSERT_AFTER and _index == len(entries)-1
                and parent == self.content_scope_node()):
            placement = APPEND
        if placement == INSERT_AFTER and _index+1 < len(entries):
            following = entries[_index+1]
            if (following['kind']=='resource' and following['_parent']==parent
                        and following.get('_depth',0)==entry.get('_depth',0)
                        and following['position']==entry['position']+1):
                _index += 1
                entry, rect, placement = following, rects[_index], INSERT_BEFORE
        target = DropTarget(placement, effect, entry['id'], parent,
                            entry['position']+(placement in (INSERT_AFTER, APPEND)))
        previous = entries[_index-1] if _index else None
        prior_rect = rects[_index-1] if _index else None
        same_row = (placement==INSERT_BEFORE and previous is not None
                    and previous['kind']=='resource' and previous['_parent']==parent
                    and previous.get('_depth',0)==entry.get('_depth',0)
                    and previous['position']+1==entry['position']
                    and prior_rect.top()==rect.top())
        x = ((prior_rect.right()+1+rect.left())/2 if same_row else
             rect.left()-2 if placement==INSERT_BEFORE else rect.right()+3)
        size = min(rect.width(), rect.height())
        height = round(size*.82)
        target.feedback_rect = QRect(round(x-1), rect.top()+(size-height)//2, 2, height)
        return target, rect, True

    def _track_drop(self, event, position=None):
        position = position if position is not None else event.position().toPoint()
        target, rect, vertical = (INVALID_TARGET, None, False)
        if self._over_content(position):
            target, rect, vertical = self._resolve_drop(position, event.mimeData())
        self._drop_target = target
        if not target.valid:
            self.drop_feedback.clear()
            self.drop_scroller.stop()
            if event.mimeData().hasFormat(RESOURCE_MIME) and not self._exact_placement_available() and not getattr(self,'_sort_drop_hint_shown',False):
                self._sort_drop_hint_shown=True
                self._manual_order_available()
            event.ignore()
            return None
        event.acceptProposedAction()
        self.drop_scroller.track(self.scroll_area.viewport().mapFrom(self, position))
        self.preview_controller.cancel()
        self.feedback_host.set_overlays_suppressed(True)
        self.drop_feedback.show_target(target.placement, rect, vertical=vertical,
                                       geometry=getattr(target,'feedback_rect',None))
        return target

    def _begin_drop(self, event, position=None):
        self._sort_drop_hint_shown=False
        from fluent_ui.components.drop_contract import DragSession
        self._clear_drop()
        position = position if position is not None else event.position().toPoint()
        if not self._over_content(position):
            # A rejected tab/tree drop can propagate to this parent. Admit
            # gaps inside the gallery, never claim a sibling navigation area.
            event.ignore()
            return
        self._gallery_drag_session = DragSession(event.mimeData())
        self.renderer.sticky.hide()
        if not self._gallery_drag_session.supported:
            event.ignore()
            return
        self._track_drop(event, position)
        # Accept the receive surface even over a gap: Qt will otherwise never
        # deliver the subsequent move onto the first resource card.
        event.acceptProposedAction()

    def _show_drag_cancel(self):
        self.new_markers.cancel()
        self.renderer.sticky.hide()
        self.preview_controller.cancel()
        self.drop_cancel_zone.begin()

    def _hide_drag_cancel(self):
        self._clear_tab_drop()
        self.drop_cancel_zone.end()
        self._clear_drop()
        previous=getattr(self,'_hover_card',None)
        if previous is not None:previous.set_hovered(False)
        self._hover_card=None
        self.preview_controller.cancel()
        self.renderer.sync()
        QTimer.singleShot(0,self._sync_hover_card)

    def dragEnterEvent(self, event):
        self._begin_drop(event)

    def _clear_drop(self):
        self._drop_target = INVALID_TARGET
        self._gallery_drag_session = None
        self.feedback_host.set_overlays_suppressed(False)
        self.drop_feedback.clear()
        self.drop_scroller.stop()
        self.renderer.sticky.sync()

    def dragLeaveEvent(self, event):
        self._clear_drop()
        super().dragLeaveEvent(event)

    def dragMoveEvent(self, event):
        self._track_drop(event)

    def dropEvent(self, event):
        self._complete_drop(event, event.position().toPoint())

    def _complete_drop(self, event, position):
        session=getattr(self, '_gallery_drag_session', None)
        try:
            if not session or not self._over_content(position):
                event.ignore()
                return
            target,_rect,_vertical=self._resolve_drop(position,event.mimeData())
            if session.commit(target,
                    lambda resolved,block:self._commit_drop_payload(
                        resolved,event.mimeData(),block,self.mapToGlobal(position), sources=session.sources)):
                event.acceptProposedAction()
            else:
                event.ignore()
        finally:
            self._clear_drop()

    def _commit_drop_payload(self, target, mime, block, global_pos=None, sources=None):
        if mime.hasFormat(TAG_MIME):
            return self._commit_tag_drop(target, block)
        elif target.effect == IMPORT:
            return self._import_urls(mime, target)
        elif mime.hasFormat(NODE_MIME):
            return self._apply_node_drop(block, target)
        elif mime.hasFormat(RESOURCE_MIME):
            return self._reorder_by_drop(block, target, global_pos=global_pos, sources=sources)

    def _apply_node_drop(self, node_ids, target):
        """Category blocks keep their internal order wherever they land."""
        if not node_ids:
            return False
        parent = target.container_id
        return self.sidebar._on_nodes_dropped(node_ids, parent, target.index, target=target)

    def _submit_sort(self, write, project, error_title, *, is_change=bool):
        from concurrent.futures import CancelledError
        from fluent_ui.components.drop_contract import current_drop_operation, DropReceipt
        from services.interactive_write import interactive_writes
        from services.library_index import SortTargetChanged
        from shiboken6 import isValid
        operation = current_drop_operation()
        def finished(value, error):
            def deliver():
                if isinstance(error, CancelledError):
                    return DropReceipt.CANCELLED
                if error is not None:
                    if isValid(self):
                        self.show_error(error_title, t('目标分类已改变，无法安全继续')
                                        if isinstance(error, SortTargetChanged) else str(error))
                    if isinstance(error, (KeyError, ValueError)):
                        return DropReceipt.REJECTED
                    if operation is not None:
                        raise error  # preserve the error and failed state in the drag diagnostic
                    return DropReceipt.FAILED
                receipt = DropReceipt.COMMITTED if is_change(value) else DropReceipt.UNCHANGED
                if isValid(self):
                    try:
                        project(value)
                    except Exception:
                        # SQL already committed. Recover the view from SQLite;
                        # never re-run the write or turn a paint failure into a false failure receipt.
                        import logging
                        logging.getLogger(__name__).exception('Could not project committed library order')
                        QTimer.singleShot(0, self, self.on_images_changed)
                return receipt
            if operation is not None:
                operation.complete(deliver)
            else:
                deliver()
        cancel = interactive_writes(self.storage).submit(write, finished)
        if cancel is None:
            return False
        if operation is not None:
            operation.defer_write(cancel)
        return True  # drop admission, not a commit receipt

    def _reorder_by_drop(self, paths, target, global_pos=None, sources=None):
        if not paths:
            return False
        parent = target.container_id or self.content_scope_node()
        sources = sources or self._resource_sources(paths)
        if not self._resource_drop_available(paths,parent,sources):return False
        if not self._drop_order_exact(parent):
            return self.request_resource_drop(paths,parent,global_pos=global_pos,sources=sources)
        if any(source != parent for source in sources.values()):
            return self.request_resource_drop(paths, parent, position=target.index, global_pos=global_pos, sources=sources,
                                       anchor=(target.target_id,target.placement) if target.target_id else None)
        keys = set(paths)
        identities = {entry['path']: entry['id'] for entry in self._entries
                      if entry['kind'] == 'resource' and entry['path'] in keys}
        missing = keys - identities.keys()
        for row in self.storage.index.resource_records(missing) if missing else ():
            identities[self.storage.index.absolute_path(row)] = row['id']
        if not keys <= identities.keys():
            return False
        selection_context = self._view_signature()
        resource_ids = tuple(identities[path] for path in paths)
        paths = tuple(paths)
        anchor = target.target_id if target.placement in (INSERT_BEFORE, INSERT_AFTER) else None
        after = target.placement == INSERT_AFTER
        fallback = None if target.placement == APPEND else target.index
        return self._submit_sort(lambda index, cancel: index.move_resource_block(
            parent, resource_ids, anchor=anchor, after=after, fallback=fallback, cancelled=cancel),
            lambda changed: self._project_resource_order(paths, parent, changed, selection_context), t('无法排序'))

    def _project_resource_order(self, paths, parent, changed, selection_context):
        self.storage._drag_order_completed(changed, 'resource')
        if (self._view_signature() == selection_context and len(paths)==1 and self.selected_keys==set(paths)
                and not getattr(self,'_explicit_selection',False)):
            self._drop_selection_only()
        if changed:
            self.refresh_content_incremental(reason='drop_order', parents={parent},
                                             counts={}, partial_counts=True)
        return changed

    def _import_urls(self, mime, target):
        from services.clipboard import ClipboardService
        if not self._drop_order_exact(target.container_id or self.content_scope_node()):
            target=DropTarget(INTO,IMPORT,target.container_id,target.container_id)
        rendered=ClipboardService.rendered_image(mime)
        if rendered is not None:
            return self._import_clipboard_payload(target.container_id or self.content_scope_node(),'image_bytes',rendered,target.index)
        folders, files, remote = [], [], []
        library = os.path.normcase(os.path.abspath(self.storage.images_dir))
        for url in mime.urls():
            if not url.isLocalFile():
                if url.scheme() in ("http", "https"):
                    remote.append(url.toString())
                continue
            local = url.toLocalFile()
            if os.path.isdir(local):
                folders.append(local)
            else:
                try:managed=os.path.commonpath((library,os.path.normcase(os.path.abspath(local))))==library
                except ValueError:managed=False
                if not managed and os.path.isfile(local) and local.lower().endswith(self.storage.SUPPORTED_FORMATS):files.append(local)
        if not folders and not files and not remote:
            from services.clipboard import ClipboardService
            kind,payload=ClipboardService.importable_payload(mime,self.storage.SUPPORTED_FORMATS,rendered_checked=True)
            if kind in {'image','network_url'}:
                return self._import_clipboard_payload(target.container_id or self.content_scope_node(),kind,payload,target.index,source_kind='url_drop' if kind=='network_url' else 'image_drop')
            return False
        return self.import_paths_to([*folders, *files, *remote], target.container_id or self.content_scope_node(),
                             position=target.index,source_kind='mixed' if remote and (files or folders) else 'url_drop' if remote else 'local_file')

    # ==================================================================
    # Hover preview, focus tracking, inbox
    # ==================================================================
    def on_hover_started(self, card, image_path):
        previous = getattr(self, '_hover_card', None)
        self._hover_card = card
        if previous is not None and previous is not card:
            previous.set_hovered(False)
        if self.feedback_host.toasts or self.feedback_host.hint_label.isVisible():
            return
        self.preview_controller.set_delay(self.config.get("preview_delay", 500))
        self.preview_controller.enter(card, image_path)

    def on_hover_ended(self, card):
        if getattr(self, '_hover_card', None) is card:
            self._hover_card = None
        self.preview_controller.leave(card)

    def _sync_hover_card(self):
        """Scrolling moves cards under a stationary pointer without Qt Leave."""
        previous = getattr(self, '_hover_card', None)
        if previous is not None and previous._is_dragging:
            return
        viewport = self.scroll_area.viewport()
        hit = QApplication.widgetAt(QCursor.pos())
        while hit is not None and hit is not viewport and not isinstance(hit, EmojiCard):
            hit = hit.parentWidget()
        if not isinstance(hit, EmojiCard) or not viewport.isAncestorOf(hit):
            hit = None
        if previous is not None and previous is not hit:
            previous.set_hovered(False)
        if hit is not None:
            hit.set_hovered(True)

    def get_preview_size(self):
        return self.config.get("preview_size", 320)

    def reveal_in_explorer(self, path):
        """Open the containing folder with this file selected."""
        import subprocess
        if not ActionPolicy.enabled('show_in_explorer', self._action_context([path], revalidate=True)):
            self.show_error(t('无法定位文件'), t('表情文件已不存在，可尝试重新绑定。'))
            return
        try:
            subprocess.Popen(['explorer', f'/select,{os.path.normpath(path)}'])
        except OSError as exc:
            self.show_error(t('无法定位文件'), str(exc))

    def get_preview_metadata(self, image_path):
        categories = self.storage.get_categories_by_image(image_path)
        keywords = self.storage.get_image_keywords(image_path)
        return ", ".join(categories), keywords or ""

    def apply_preview_position(self):
        """Fixed preview overlays the gallery workspace; floating stays a tool window.

        The workspace, not the whole pane: the pane also holds Search and the
        docked TagPanel now, and a fixed preview must never sit on those.
        """
        fixed = str(self.config.get('preview_position', 'floating')) == 'fixed'
        self.preview_popup.apply_presentation(self.workspace if fixed else None)

    def track_active_window(self):
        self._check_inbox()

    def _check_inbox(self):
        if self._inbox_scanning or getattr(self.storage, '_library_switching', False):
            return
        import time
        from services.inbox_source import inbox_stamp
        current_time = time.time()
        if current_time - self._last_cleanup_time > CLEANUP_THROTTLE_HOURS * 3600:
            self._last_cleanup_time = current_time
            self._cleanup_failed_inbox()
        pending = {}
        present = set()
        try:
            with os.scandir(self.storage.inbox_dir) as entries:
                for entry in entries:
                    if not entry.name.lower().endswith(self.storage.SUPPORTED_FORMATS):
                        continue
                    present.add(entry.path)
                    if entry.path in self.imports._inbox_claims:
                        continue
                    stamp = inbox_stamp(entry.path)
                    if self.imports.inbox_candidate(entry.path, stamp):
                        pending[entry.path] = stamp
        except OSError:
            return
        self.imports.prune_inbox_skips(present)
        if pending:
            self._inbox_scanning = True
            QTimer.singleShot(1000, self, lambda: self._verify_and_import_inbox(pending))

    def _verify_and_import_inbox(self, pending):
        from services.inbox_source import inbox_stamp
        self._inbox_scanning = False
        if getattr(self.storage, '_library_switching', False) or self.imports._closing:
            return
        ready = {path:stamp for path,stamp in pending.items() if inbox_stamp(path) == stamp}
        if ready:
            self.imports.submit_inbox(ready, self)

    def _cleanup_failed_inbox(self):
        if not os.path.exists(self.storage.inbox_failed_dir):
            return
        import time
        current_time = time.time()
        retention = FAILED_RETENTION_DAYS * 24 * 3600
        for filename in os.listdir(self.storage.inbox_failed_dir):
            filepath = os.path.join(self.storage.inbox_failed_dir, filename)
            if not os.path.isfile(filepath):
                continue
            try:
                if current_time - os.path.getmtime(filepath) > retention:
                    os.remove(filepath)
            except Exception as exc:
                print(f"[ERROR] 清理失败文件 {filename} 报错: {exc}")

    # ==================================================================
    # Status surfaces and settings hooks
    # ==================================================================
    def show_success(self, title, content='',*,quiet=False):
        if not quiet:self.feedback_host.toast(title, content,kind='success')

    def show_error(self, title, content=''):
        details=str(content) if content and not hasattr(content,'source') else ''
        self.feedback_host.notice(title,t('操作未完成，请查看详情后重试。') if details else content,error=True,details=details)

    def force_refresh_sidebar_icons(self):
        self.sidebar.refresh_list(self.current_node)

    def on_settings_changed(self, key=""):
        if key in {'show_animation_badges', 'animation_badge_opacity', 'animation_badge_position'}:
            if key == 'show_animation_badges':
                self.renderer.loader.animation_backfill.update_preference()
            for card in self._all_card_widgets:card.update()
        elif key == 'auto_category_icons':
            self.sidebar.refresh_list(self.current_node)
            self.refresh_content_incremental(reason='node_icon', parents=set())
        if key == 'show_new_resource_markers':
            self.new_markers.cancel()
            self.new_markers.refresh()
        if key in ('sidebar_icon_size', 'sidebar_show_labels', 'sidebar_mode'):
            self.sidebar.apply_presentation()
        elif key == 'gallery_node_icon_size':
            position = self._pending_position or self._position()
            for card in self._all_card_widgets:
                if isinstance(card, NodeCard):
                    card.refresh_icon()
            self._layout_position(position)
        elif key in ("appearance_mode", "light_theme_key", "dark_theme_key"):
            self.sidebar.update_theme()
            self.context_strip.setStyleSheet(visual.strip_style())
            self.command_bar.setStyleSheet(visual.command_bar_style())
            self._rebuild_context_strip()
            for card in self._all_card_widgets:
                if isinstance(card, EmojiCard):
                    card.update_style()
                elif isinstance(card, NodeCard):
                    card.refresh_icon()
        elif key == "preview_delay":
            self.preview_controller.set_delay(self.config.get("preview_delay", 500))
        elif key == "thumbnail_size":
            self._apply_thumbnail_size(self.config.get("thumbnail_size", 120))

    def _show_tools_menu(self):
        menu = RoundMenu(parent=self)
        from fluent_ui.components.user_feedback import open_feedback
        from fluent_ui.components.ocr_controls import recognize_all,offer_install
        from services.ocr_service import ocr_service
        service=ocr_service(self.storage)
        ocr_menu=RoundMenu(t('文字识别'),menu);ocr_menu.setIcon(FIF.SCAN_TEXT)
        supplement=translated(Action,'补充识别',parent=ocr_menu)
        supplement.setEnabled(not service.library_busy)
        supplement.triggered.connect(lambda:service.supplement() if service.available else offer_install(self))
        ocr_menu.addAction(supplement)
        all_action=translated(Action,'重新识别全部表情…',parent=ocr_menu);all_action.setEnabled(not service.library_busy)
        all_action.triggered.connect(lambda:recognize_all(self,self.storage));ocr_menu.addAction(all_action)
        if service.library_busy:
            status=translated(Action,'正在识别',parent=ocr_menu);status.setEnabled(False);ocr_menu.addAction(status)
        menu.addMenu(ocr_menu)
        for icon, label, callback in (
            (FIF.SEARCH, '相似表情', self.similarity_requested.emit),
            (FIF.APPLICATION, 'QQ 导入', self.qq_requested.emit),
            (FIF.DOWNLOAD, 'Telegram 导入', self.tg_requested.emit),
            (FIF.INFO, '关于', self.about_requested.emit),
            (FIF.CHAT, '反馈与建议', lambda:open_feedback(self)),
        ):
            action = translated(Action, icon, label, parent=menu)
            action.triggered.connect(callback)
            menu.addAction(action)
        menu.popup_at(self.btn_tools,prefer_up=True)

    def _change_thumbnail(self, step):
        size = max(60, min(300, self.config.get('thumbnail_size', 120)+step))
        self._commit_thumbnail_size(size)



    def toggle_node_expansion(self, node_id, *, anchor=None):
        # Expanding a node only changes the content at and below it, so the
        # viewport is anchored to the entry it is already showing: laying the
        # grid out at scroll 0 and correcting it on the next frame is what made
        # expand / collapse flash a blank, jumpy layout.
        #
        # Everything after this node's own row shifts, and nothing before it
        # does, so the flow index resumes at that row instead of walking the
        # whole library again on every disclosure click.
        anchor = self.renderer.anchor() if anchor is None else anchor
        if node_id in self._expanded_nodes:
            self._expanded_nodes.remove(node_id)
        else:
            self._expanded_nodes.add(node_id)
        self.refresh_content(anchor=anchor, first_key=node_id)
        self._save_view_state()

    def _entry_clicked(self, entry, modifiers, *, index=None, pointer_target=None, expected_binding=None, trace=None):
        if index is not None and index is not self.storage.index:
            if trace is not None:
                trace.finish('cancelled', 'library_changed')
            return
        key = self._entry_key(entry)
        self._selection_parents[key] = entry['_parent']
        if entry['kind'] == 'node':
            if trace is not None:
                trace.discard()
            self._select_key(key, modifiers)
        else:
            expected = (entry['id'], self.storage.index)
            if pointer_target is not None or expected_binding is not None:
                expected += (pointer_target, expected_binding)
            self.on_image_clicked(key, modifiers, expected=expected, trace=trace)

    def _select_single(self, key):
        changed=self.selected_keys ^ {key}
        self.selected_keys={key}
        self._shift_anchor=key
        self._shift_touched.clear()
        self._last_clicked_key=key
        self._commit_selection_visuals(changed)

    def use_resource(self, path, *, expected=None, intent=None, trace=None):
        from services.send_trace import SendTrace, handoff
        if trace is None:
            trace = SendTrace('gallery')
            trace.mark('activation')
        if (self.mode == 'manage' or getattr(self.storage, '_library_switching', False)
                or expected is not None and (expected[1] is not self.storage.index
                                              or self._view_signature_at_build != self._view_signature())):
            if self.mode == 'manage':
                trace.discard()
            else:
                trace.finish('cancelled', 'view_changed')
            return
        # The first ambiguous legacy gesture only opens the mode selector.
        if self.config.get('send_mode_needs_choice', False):
            from fluent_ui.components.send_mode_prompt import ensure_send_mode
            if not ensure_send_mode(self.window()):
                trace.finish('cancelled', 'mode_choice_cancelled')
                return
        from services.send_intent import SendIntent, configured_intent
        intent = (configured_intent(self.config) or SendIntent.COPY_ONLY) if intent is None else intent
        # Preserve the resource identity and press-time binding across the worker.
        with handoff(trace):
            self._send_to_clipboard(path, expected=expected, intent=intent)

    def _sort_for_node(self, node_id):
        return self._content_sorts.get(node_id, 'recent_added' if node_id == ROOT else 'manual')

    def _load_content_sort(self):
        self.content_sort = self._sort_for_node(self.content_scope_node())
        self._update_resource_sort_label()

    def toggle_search_scope(self):
        scope = 'all' if self.search_scope == 'here' else 'here'
        try:
            self.config.update({'gallery_search_scope': scope})
        except RuntimeError as exc:
            self.config.config['gallery_search_scope'] = self.search_scope
            self.show_error(t('设置保存失败'), str(exc))
            return
        self.search_scope = scope
        self._update_search_scope_button()
        if self.search_keyword.strip():
            self._search_timer.stop()
            self._execute_search()

    def _update_search_scope_button(self):
        all_library = self.search_scope == 'all'
        self.btn_search_scope.setIcon(FIF.SEARCH_ALL if all_library else FIF.SEARCH_HERE)
        text = ('搜索范围：全库。点击切换为当前分类及其子分类。' if all_library else
                '搜索范围：当前分类及其子分类。点击切换为全库。')
        self.btn_search_scope.setToolTip(t(text))
        self.btn_search_scope.setAccessibleName(t(text))

    def set_content_sort(self, mode):
        mode = ResourceSort(mode).value
        if mode == self.content_sort:
            self._update_resource_sort_label()
            return
        anchor = self.renderer.anchor()
        self.content_sort = mode
        if not self._resource_lens:
            self._content_sorts[self.content_scope_node()] = mode
        self._update_resource_sort_label()
        self.refresh_content(anchor=anchor)
        self._save_view_state()

    def _update_resource_sort_label(self):
        label = {ResourceSort.MANUAL: '表情排序：手动', ResourceSort.RECENT_ADDED: '表情排序：最近添加',
                 ResourceSort.OLDEST_ADDED: '表情排序：最早添加'}[ResourceSort(self.content_sort)]
        self.btn_content_sort.setIcon({ResourceSort.MANUAL:FIF.MANUAL_ORDER,ResourceSort.RECENT_ADDED:FIF.RECENT_ADDED,ResourceSort.OLDEST_ADDED:FIF.OLDEST_ADDED}[ResourceSort(self.content_sort)])
        self.btn_content_sort.setToolTip(t(label))
        self.btn_content_sort.setAccessibleName(self.btn_content_sort.toolTip())
        for mode, action in getattr(self, 'resource_sort_actions', {}).items():
            action.setChecked(mode == self.content_sort)

    def _build_resource_sort_menu(self):
        menu = RoundMenu(parent=self.btn_content_sort)
        self.resource_sort_actions = {}
        for mode, label in ((ResourceSort.MANUAL, '自定义顺序'),
                            (ResourceSort.RECENT_ADDED, '最近添加'),
                            (ResourceSort.OLDEST_ADDED, '最早添加')):
            action = translated(Action, label, parent=menu)
            action.setCheckable(True)
            action.setChecked(mode == self.content_sort)
            action.triggered.connect(lambda checked=False, mode=mode: self.set_content_sort(mode))
            menu.addAction(action)
            self.resource_sort_actions[mode.value] = action
        self.btn_content_sort.setMenu(menu)

    def _drop_order_exact(self, parent):
        if parent == self.content_scope_node():return self._exact_placement_available()
        return self._sort_for_node(parent) == 'manual'

    def _resource_drop_available(self, paths, parent, sources):
        if self._drop_order_exact(parent) or any(sources.get(path)!=parent for path in paths):return True
        return False

    def _manual_order_available(self):
        if self.search_keyword.strip():
            self.feedback_host.hint(t('请先清空搜索再调整手动顺序'), self.btn_arrange)
            return False
        if self.content_sort != 'manual':
            return False
        return True

    def _apply_quick_tags(self, paths, tag):
        self._apply_resource_tags(paths, [tag], 'apply_tags')


    def navigate_up(self):
        if self.current_node != ROOT:
            self.set_node(self.storage.node(self.current_node).get('parent_id') or ROOT)

    # -- session working position --------------------------------------
    # What a session restores: where the user was, and how the surface was
    # arranged. What it never restores: search, filter, management mode and
    # selection -- those belong to one sitting, not to the library.
    @staticmethod
    def _decode_anchor(value):
        if not isinstance(value, (list, tuple)) or len(value) != 3:
            return None
        entry_id, parent, offset = value
        try:
            return (str(entry_id), str(parent)), int(offset)
        except (TypeError, ValueError):
            return None

    def _current_anchor(self):
        anchor, _ = self._pending_position or self._position()
        if not anchor:
            return None
        (entry_id, parent), offset = anchor
        return [entry_id, parent, offset]

    def _remember_sidebar_scroll(self, value):
        self._sidebar_scroll = int(value)

    def save_session_state(self):
        """Persist the working position; called when the window goes away."""
        if self._content_sorts:
            nodes = {node['id'] for node in self.storage.index.nodes()}
            self._content_sorts = {key: mode for key, mode in self._content_sorts.items()
                                   if key == ROOT or key in nodes}
        self._save_view_state()

    def _save_view_state(self):
        if self._defer_background or self._resource_lens:return
        states = self.library_view_states()
        if states != self.config.config.get('library_view_states', {}):
            self.config.set('library_view_states', states)

    def library_view_states(self):
        self._remember_location_anchor()
        states = dict(self.config.config.get('library_view_states', {}))
        state = {'location': self.current_node,
                 'sidebar_expanded': sorted(self.sidebar.tree._expanded_ids()-{ROOT}),
                 'sidebar_icons_collapsed': sorted(self.sidebar.icons.canvas.collapsed),
                 'inline_expanded_by_scope': {key: sorted(value) for key, value in self._expanded_by_scope.items()},
                 'active_relative_view_node_id': self.content_scope_node(),
                 'sidebar_scroll': int(self._sidebar_scroll or 0),
                 'gallery_anchor': self._location_anchors.get(self.content_scope_node()),
                 'gallery_anchors': dict(self._location_anchors),
                 'content_sorts': {key:value for key,value in self._content_sorts.items()
                                   if key == ROOT or key in self.sidebar.tree._node_records}}
        states[self._view_state_key] = state
        return states

    def _restore_sidebar_scroll(self):
        """Put the sidebar back where it was, once it has a scroll range."""
        if self._saved_sidebar_scroll is None:
            return
        self._saved_sidebar_scroll = None
        self.sidebar.tree.verticalScrollBar().setValue(int(self._sidebar_scroll or 0))

    def _resource_sources(self, paths):
        visible = {e['path']: e['_parent'] for e in self._selected_entries() if e['kind']=='resource'}
        return {path: visible.get(path, self._selection_parents.get(path, self.content_scope_node())) for path in paths}

    def request_resource_drop(self, paths, target, position=None, global_pos=None, sources=None, anchor=None):
        """After dropping, ask for the membership action before writing data."""
        sources = sources or self._resource_sources(paths)
        if not self._resource_drop_available(paths,target,sources):return False
        if not self._drop_order_exact(target):position=anchor=None
        paths=tuple(paths);sources=dict(sources)
        from fluent_ui.components.drop_contract import current_drop_operation
        operation=current_drop_operation()
        if operation is not None:
            operation.defer()
            operation.watch_receiver(self)
        pos = global_pos if global_pos is not None else self.top_bar.mapToGlobal(self.top_bar.rect().center())
        pos=QPoint(pos)
        def apply(copy):
            callback=lambda:self._apply_drop_action(paths,target,copy,sources,position,anchor)
            if operation is None:callback()
            elif not operation.complete(callback) and operation.error:
                self.show_error(t('拖放未完成'),operation.error)
        def show_menu():
            if operation is not None and operation.state!='awaiting_choice':return
            node=self.storage.node(target)
            if target!=ROOT and not node:
                if operation is not None:operation.cancel('target_removed')
                return
            menu = RoundMenu(parent=self)
            self._drop_action_menu = menu
            title = node['name'] if target != ROOT else t('全部表情')
            if target != ROOT:
                if any(parent != ROOT for parent in sources.values()):
                    move = Action(t('移动到「{name}」').format(name=title), parent=menu)
                    move.triggered.connect(lambda:apply(False))
                    menu.addAction(move)
                    if any(parent == ROOT for parent in sources.values()):
                        hint = Action(t('从“全部表情”拖入时，只加入目标分类，保留原有分类关系。'), parent=menu)
                        hint.setEnabled(False)
                        menu.addAction(hint)
                label = t('加入分类「{name}」').format(name=title)
                add = Action(label, parent=menu)
                add.triggered.connect(lambda:apply(True))
                menu.addAction(add)
            else:
                info = translated(Action, '全部表情已包含这些表情', parent=menu)
                info.setEnabled(False)
                menu.addAction(info)
            cancel = translated(Action, '取消', parent=menu)
            cancel.triggered.connect(menu.close)
            menu.addAction(cancel)
            if operation is not None:
                # SafeRoundMenu.exec shows asynchronously. Its close signal
                # precedes QAction.triggered, so decide dismissal after that
                # action dispatch, never immediately after exec returns.
                def dismissed():
                    if operation.state=='awaiting_choice':operation.cancel('choice_dismissed')
                menu.closedSignal.connect(lambda:QTimer.singleShot(0,self,dismissed))
            menu.exec(pos)
        from services.drag_activity import drag_activity
        activity=drag_activity()
        if operation is not None and activity.operation is operation:
            def source_finished():
                activity.idle.disconnect(source_finished)
                from shiboken6 import isValid
                if isValid(self):QTimer.singleShot(0,self,show_menu)
            activity.idle.connect(source_finished)
        else:QTimer.singleShot(0,self,show_menu)

    def _apply_drop_action(self, paths, target, copy, sources, position, anchor=None):
        if not self._resource_drop_available(paths,target,sources):return False
        if not self._drop_order_exact(target):position=anchor=None
        try:
            with self.storage.lock:
                if anchor and anchor[1] in (INSERT_BEFORE,INSERT_AFTER,APPEND):
                    position = self._node_insert_index(target,anchor[0],anchor[1],set())
                return self.assign_resources(paths, target, copy=copy, position=position, sources=sources)
        finally:
            if hasattr(self, '_drop_action_menu'):
                self._drop_action_menu.close()
