"""Settings Center.

Independent window-level page with its own structure: major categories on the
left, second-level tabs on top, grouped sections below with a sticky section
header, and an explicit Save / Discard / Defaults footer. Settings behave here;
this page is not a launcher for other main-window pages.
"""
from services.i18n import t, bind_text, translated
import json
import os

from PySide6.QtCore import Qt, Signal, QTimer, QPoint, QSize
from PySide6.QtWidgets import (
    QFileDialog, QFrame, QHBoxLayout, QLabel, QListWidget, QListWidgetItem,
    QScrollArea, QVBoxLayout, QWidget, QStackedWidget,
)
from fluent_ui.icons import Icon as FIF
from qfluentwidgets import InfoBar, InfoBarPosition
from fluent_ui.components.controls import PushButton, SwitchButton, TransparentToolButton, MetaButton

from fluent_ui import visual
from fluent_ui.components.navigation import NavigationItem, TabStrip, ContentPane
from fluent_ui.components import dialogs
from fluent_ui.components.setting_rows import (
    SettingRow, ActionRow, SuzuExportRow, AccentRow, ChoiceRow, InfoRow, HotkeyRow, RangeRow, SettingSection, SwitchRow,
    apply_row_theme, ModeRow, SpatialRow, FullPathRow, SoundEventRow, BackupPathRow, BackupStatusRow, AnimationBadgeExample,
)
from fluent_ui.theme import THEMES
from services.autostart import AutostartService
from services.send_format import FORMAT_KEY, MODES, configured_send_format, send_format_changes
from services.send_mode_preferences import DELIVERY_MODE, NEEDS_CHOICE, PRESENTATION, migrated_send_preferences
from services.i18n import SUPPORTED_LANGUAGES, i18n_engine, t, bind_text, translated

MODE_CHOICES = {
    'appearance_mode': [("system", "跟随系统"), ("light", "浅色"), ("dark", "深色")],
    'sidebar_mode': [('tree', '分类树'), ('categorized_icons', '分类图标')],
    DELIVERY_MODE: [('copy_only', '仅复制'), ('quick_send', '快速发送')],
    PRESENTATION: [('temporary', '临时使用'), ('persistent', '保持展开')],
    'preview_position': [("fixed", "固定"), ("floating", "浮动")],
}
TRAY_IMPORT_KEYS = {
    'tray_left_click': 'tray_single_click',
    'tray_left_double_click': 'tray_double_click',
    'tray_middle_click': None,
}


def _normalize_import_choices(values, payload):
    """Validate persisted choices before staging an import, including lazy rows."""
    from fluent_ui.components.section_index import SortProjection
    from fluent_ui.components.tray_activation import TrayAction
    from fluent_ui.presentation.dock_picker import CORNER_POSITIONS, EDGE_POSITIONS
    from services.resource_sort import ResourceSort

    if "gallery_click_action" in payload and payload["gallery_click_action"] not in ("select", "send"):
        raise ValueError("gallery_click_action")
    if "nonactivating_browse" in payload and type(payload["nonactivating_browse"]) is not bool:
        raise ValueError("nonactivating_browse")
    if DELIVERY_MODE in payload and payload[DELIVERY_MODE] not in ("copy_only", "quick_send"):
        raise ValueError(DELIVERY_MODE)
    if PRESENTATION in payload and payload[PRESENTATION] not in ("temporary", "persistent"):
        raise ValueError(PRESENTATION)
    if NEEDS_CHOICE in payload and type(payload[NEEDS_CHOICE]) is not bool:
        raise ValueError(NEEDS_CHOICE)

    # A standalone internal pending flag is not an instruction to pick a mode.
    values.pop(NEEDS_CHOICE, None)
    values.update(migrated_send_preferences(payload))
    options = {key: {value for value, _ in choices} for key, choices in MODE_CHOICES.items()}
    options.update(animation_badge_position={key for key, _ in CORNER_POSITIONS},
                   tag_panel_placement={key for key, _ in EDGE_POSITIONS},
                   gallery_search_scope={'here', 'all'},
                   language={key for key, _ in SUPPORTED_LANGUAGES},
                   tag_sort={mode.value for mode in SortProjection},
                   resource_sort={mode.value for mode in ResourceSort})
    for key, allowed in options.items():
        if key in values and values[key] not in allowed:
            raise ValueError(key)
    if 'sidebar_sort' in values:
        try:
            values['sidebar_sort'] = SortProjection.from_display(values['sidebar_sort']).value
        except ValueError:
            raise ValueError('sidebar_sort') from None

    for key, legacy in TRAY_IMPORT_KEYS.items():
        if key not in values and legacy in payload and isinstance(payload[legacy], str):
            values[key] = payload[legacy]
        if key in values:
            action = TrayAction.try_parse(values[key])
            if action is None:
                raise ValueError(key)
            values[key] = action.value


PREVIEW_KEYS = {"show_new_resource_markers", "show_animation_badges", "appearance_mode", "light_theme_key", "dark_theme_key",
                "thumbnail_size", "sidebar_icon_size", "gallery_node_icon_size", "accent_color", "sidebar_mode", "sidebar_show_labels",
                "quick_panel_thumbnail_size", "tag_panel_placement", "animation_badge_opacity", "animation_badge_position"}
APPEARANCE_KEYS = ("appearance_mode", "accent_color")


class SettingsCenter(QWidget):
    settings_changed = Signal(str)
    back_requested = Signal()
    about_requested = Signal()

    def __init__(self, config_service, storage_service=None, parent=None):
        super().__init__(parent)
        self.setObjectName("SettingsCenter")
        self.config = config_service
        self.storage = storage_service
        self.autostart = AutostartService()
        self.pending = {}
        self._preview_backup = {}
        self.preview_enabled = bool(self.config.get("settings_preview", True))
        self._rows = {}
        self._all_rows = {}
        self._accent_commit_timer = QTimer(self)
        self._accent_commit_timer.setSingleShot(True)
        self._accent_commit_timer.setInterval(160)
        self._accent_commit_timer.timeout.connect(lambda: self.settings_changed.emit("accent_color"))
        self._pages = []
        self._page_widgets = {}
        self._build()
        self._select_page(0)
        visual.theme.changed.connect(self.refresh_theme)
        i18n_engine.language_changed.connect(self.refresh_texts)

    # ==================================================================
    # Construction
    # ==================================================================
    def _build(self):
        from fluent_ui.presentation.settings import build_settings
        build_settings(self)

    def _build_footer(self):
        from fluent_ui.presentation.settings import DecisionBar
        footer=DecisionBar(self);footer.setObjectName('SettingsFooter')
        preview=QWidget(footer);preview_layout=QHBoxLayout(preview);preview_layout.setContentsMargins(0,0,0,0);preview_layout.setSpacing(6)
        self.preview_switch=translated(PushButton,'实时预览',preview);self.preview_switch.setCheckable(True);self.preview_switch.setChecked(self.preview_enabled)
        self.preview_switch.setProperty('outline_toggle', True);self.preview_switch.setFixedHeight(32);self.preview_switch.setIconSize(QSize(16,16))
        from fluent_ui.icons import Icon
        self.preview_switch.setIcon(Icon.EYE if self.preview_enabled else Icon.EYE_OFF)
        self.preview_switch.toggled.connect(self._on_preview_toggled)
        self.preview_switch.toggled.connect(lambda checked:self.preview_switch.setIcon(Icon.EYE if checked else Icon.EYE_OFF))
        preview_layout.addWidget(self.preview_switch)
        actions=QWidget(footer);action_layout=QHBoxLayout(actions);action_layout.setContentsMargins(0,0,0,0);action_layout.setSpacing(8)
        self.btn_defaults=translated(MetaButton,'本页默认',actions);self.btn_defaults.clicked.connect(self._restore_page_defaults)
        self.btn_discard=translated(MetaButton,'放弃修改',actions);self.btn_discard.setProperty('command','discard');self.btn_discard.clicked.connect(self.discard)
        self.btn_save=translated(MetaButton,'保存',actions);self.btn_save.setProperty('command','save');self.btn_save.clicked.connect(self.save)
        for button in (self.btn_defaults,self.btn_discard,self.btn_save):action_layout.addWidget(button)
        self.btn_import=translated(PushButton,'导入设置',footer);self.btn_import.clicked.connect(self._import_settings);self.btn_import.hide()
        self.btn_export=translated(PushButton,'导出设置',footer);self.btn_export.clicked.connect(self._export_settings);self.btn_export.hide()
        footer.preview=preview;footer.actions=actions
        self._decision_bar=footer
        return footer

    def _apply_style(self):
        if not getattr(self,'_typography_initialized',False):
            visual.apply_typography(self);self._typography_initialized=True
        self.setStyleSheet(visual.settings_style())
        apply_row_theme(self)
        self.sticky.setStyleSheet(f"background: {visual.colors()['surface']}; color: {visual.colors()['text_secondary']}; padding: 6px 12px; border: none; border-radius: 0;")
        if hasattr(self, "_tabs"):
            self._style_tabs()

    # ==================================================================
    # Declarative page content
    # ==================================================================
    def _library_path(self):
        return self.storage.library_root if self.storage else self.config.get("library_path", "")

    def _icon_pages(self):
        return [
            ('常规', [('启动与窗口', self._page_startup), ('托盘', self._page_tray), ('语言', self._page_language), ('配置管理', self._page_settings_file)]),
            ('外观', [('主题', self._page_theme), ('表情库布局', self._page_gallery_display), ('快速面板', self._page_quick_panel), ('软件图标', self._page_app_icon)]),
            ('交互', [('快捷键', self._page_hotkeys), ('发送', self._page_send), ('音效', self._page_sounds), ('悬停预览', self._page_hover_preview)]),
            ('表情与数据', [('表情库管理', self._page_library), ('文字识别', self._page_ocr), ('表情合集', self._page_packages), ('Suzu 迁移', self._page_migration)]),
            ('关于', [('软件信息', self._page_about)]),
        ]

    def _select_page(self, index):
        if index < 0:
            return
        self.nav.blockSignals(True)
        self.nav.setCurrentRow(index)
        self.nav.blockSignals(False)
        self._current_page = index
        self._rebuild_tabs()

    def _rebuild_tabs(self):
        pages = self._icon_pages()
        if not self.nav.count():
            for name, _ in pages:
                self.nav.addItem(QListWidgetItem(t(name)))
        self.nav.setFixedWidth(min(245, max(175, max(self.nav.fontMetrics().horizontalAdvance(t(name)) for name, _ in pages)+44)))
        group_name, tabs = pages[max(0, min(self._current_page, len(pages) - 1))]
        self._set_tab_labels(tabs)
        self._tabs = tabs
        self._show_tab(0)

    def _set_tab_labels(self,tabs,current=0):
        from fluent_ui.icons import Icon
        labels=[]
        for name,builder in tabs:
            label=t(name)
            if builder.__name__=='_page_language' and str(label).casefold()!='language':label=str(label)+' / Language'
            labels.append(label)
        self.tab_bar.set_tabs(labels,current)
        for index,(_,builder) in enumerate(tabs):
            if builder.__name__=='_page_language':self.tab_bar.setTabIcon(index,Icon.LANGUAGE.icon())

    def _show_tab(self, index):
        index = max(0, min(index, len(self._tabs)-1))
        title, builder = self._tabs[index]
        if builder.__name__ != '_page_sounds' and hasattr(self, '_sound_player'):
            self._sound_player.stop_preview()
        key = builder.__name__
        if key not in self._page_widgets:
            if self._page_widgets:
                self.scroll = QScrollArea(self)
                self.scroll.setWidgetResizable(True)
                self.scroll.setFrameShape(QFrame.NoFrame)
                self.scroll.setStyleSheet('QScrollArea { border: none; background: transparent; }')
                self.scroll.viewport().setObjectName('SettingsViewport')
                self.scroll.verticalScrollBar().valueChanged.connect(self._update_sticky_header)
                self.body_widget = QWidget()
                self.body_widget.setObjectName('SettingsBody')
                self.body_layout = QVBoxLayout(self.body_widget)
                self.body_layout.setContentsMargins(10,12,10,10)
                self.body_layout.setSpacing(12)
                self.scroll.setWidget(self.body_widget)
                self.page_stack.addWidget(self.scroll)
                self.sticky = QLabel('', self.scroll.viewport())
                self.sticky.hide()
            self._reset_visible()
            builder()
            visual.apply_typography(self.body_widget)
            self.body_layout.addStretch()
            self._page_widgets[key] = (self.scroll, self.body_widget, self.body_layout, self.sticky, self._rows, self._sections)
        self.scroll, self.body_widget, self.body_layout, self.sticky, self._rows, self._sections = self._page_widgets[key]
        self.page_stack.setCurrentWidget(self.scroll)
        self._page_rows = title
        self._current_tab = index
        for key, (row, default) in self._rows.items():
            row.set_value(self.pending.get(key, self._autostart_enabled() if key == 'autostart' else self.config.get(key, default)))
        self._style_tabs()
        self._apply_style()
        self._update_sticky_header()

    def refresh_texts(self, *_):
        self.nav.blockSignals(True)
        for index, (name, _) in enumerate(self._icon_pages()):
            self.nav.item(index).setText(t(name))
        self.nav.blockSignals(False)
        self._set_tab_labels(self._tabs,self._current_tab)
        # Translated button text changes after this signal handler too. Size
        # the existing footer once all bindings have refreshed, even if the
        # window itself has not resized.
        QTimer.singleShot(0,self._decision_bar.relayout)
        self._set_dirty(bool(self.pending))
        self._update_sticky_header()

    def _style_tabs(self):
        self.tab_bar.blockSignals(True)
        self.tab_bar.setCurrentIndex(getattr(self, '_current_tab', 0))
        self.tab_bar.blockSignals(False)
        self.tab_bar.update()

    def _show_settings_tools(self):
        from fluent_ui.components.safe_round_menu import SafeRoundMenu
        from qfluentwidgets import Action
        menu = SafeRoundMenu(parent=self)
        for title, callback in (("导入设置…", self._import_settings), ("导出设置…", self._export_settings), ("恢复全部默认…", self._restore_all_defaults)):
            action = translated(Action, title, self)
            action.setEnabled(not self.pending or callback == self._export_settings)
            action.triggered.connect(callback)
            menu.addAction(action)
        menu.exec(self.btn_tools.mapToGlobal(self.btn_tools.rect().bottomLeft()))

    def _section(self, title):
        labels = {"STARTUP": "启动", "WINDOW": "窗口", "LANGUAGE": "语言", "TRAY": "托盘", "CURRENT LIBRARY": "当前表情库", "MAINTENANCE": "维护", "APPEARANCE": "外观", "THEME": "主题", "GALLERY": "表情库", "SIDEBAR": "分类栏", "PREVIEW": "悬停预览", "HOVER PREVIEW": "悬停预览", "QUICK PANEL": "快速面板", "GLOBAL HOTKEYS": "全局快捷键", "SENDING": "发送", "APPLICATION ICON": "软件图标", "NEKORI PACKAGE": "Nekori 表情合集", "SUZU SHARE PACKAGE": "Suzu 分享包", "SUZU MIGRATION": "Suzu 单向迁移", "SETTINGS FILE": "设置文件", "APPLICATION": "软件信息"}
        section = SettingSection(labels.get(title, title), self.body_widget)
        self.body_layout.addWidget(section)
        self._sections.append(section)
        return section

    def _track(self, row, key, default, handler=None):
        if isinstance(row, RangeRow):
            row.set_default(self.config.default_config.get(key, default))
        self._rows[key] = (row, default)
        self._all_rows[key] = (row, default)
        row.set_pending(key in self.pending)
        row.changed.connect(handler or (lambda r=row, k=key: self._stage(k, r.value())))
        return row

    def _reset_visible(self):
        """Rows belong to the tab currently built; stale widgets must not be touched."""
        self._rows = {}
        self._sections = []

    # -- pages ---------------------------------------------------------
    def _page_startup(self):
        section = self._section("STARTUP")
        row = SwitchRow("开机自启动", "登录 Windows 后自动启动到托盘；移动程序后请重新开启。",
                        "autostart", self._autostart_enabled())
        self._rows["autostart"] = (row, False)
        self._all_rows["autostart"] = (row, False)
        row.changed.connect(lambda: self._on_autostart_toggled(row))
        section.add_row(row)

        section = self._section("WINDOW")
        for title, hint, key, default in (
            ("主窗口始终置顶", "让 Nekori 始终显示在其他窗口之上。", "always_on_top", True),
            ("在任务栏显示应用图标", "关闭后不再占用任务栏入口，仍驻留托盘；下次显示主窗口或重启后生效。",
             "show_taskbar_icon", True),
        ):
            row = SwitchRow(title, hint, key, self.config.get(key, default), self)
            owner = getattr(self.window(), 'owner', None)
            immediate = (lambda r=row: owner.set_main_topmost(r.value())) if (
                key == 'always_on_top' and hasattr(owner, 'set_main_topmost')) else None
            section.add_row(self._track(row, key, default, immediate))

    def _page_tray(self):
        section = self._section("TRAY")
        # Every rebindable gesture picks from the same action set with the same
        # component; only the trigger differs. The right button is fixed, so it
        # shows a read-only row instead of a selector.
        options = [("toggle_main", "切换主面板"), ("show_main", "显示主面板"),
                   ("toggle_quick", "切换快速面板"), ("show_quick", "显示快速面板"),
                   ("open_settings", "打开设置"), ("none", "无操作")]
        for key, title, hint, default in (
            ("tray_left_click", "左键单击",
             "单击托盘图标时执行此操作。", "toggle_main"),
            ("tray_left_double_click", "左键双击",
             "双击托盘图标时执行此操作。", "toggle_main"),
            ("tray_middle_click", "中键单击",
             "按下鼠标中键时执行此操作。", "none"),
        ):
            row = ChoiceRow(title, hint, key, self.config.get(key, default), options, self)
            section.add_row(self._track(row, key, default))
        section.add_row(InfoRow("右键单击", "右键固定打开托盘菜单，不能重新绑定。", t("打开菜单（固定）")))

    def _autostart_enabled(self):
        try:
            return bool(self.autostart.is_enabled())
        except OSError:
            return False

    def _on_autostart_toggled(self, row):
        self._stage('autostart', row.value())

    def _page_language(self):
        options = [(code, label) for code, label in SUPPORTED_LANGUAGES]
        row = ChoiceRow("界面语言", "更改软件的显示语言。", "language",
                        self.config.get("language", "zh"), options, self)
        self._rows["language"] = (row, "zh")
        self._all_rows['language'] = (row, 'zh')
        row.changed.connect(lambda: self._apply_language(row.value()))
        self.body_layout.addWidget(row)

    def _apply_language(self, code):
        if code:
            self._stage('language', code)

    def _page_ocr(self):
        if self.storage is None:return
        from fluent_ui.components.ocr_controls import OcrSettings
        self.ocr_controls=OcrSettings(self)

    def _page_library(self):
        section = self._section("CURRENT LIBRARY")
        self.library_info = FullPathRow("当前表情库", "表情与分类的保存位置，可选中并复制路径。", self._library_path(), self)
        self._all_rows['library_path']=(self.library_info,'')
        section.add_row(self.library_info)
        section.add_row(ActionRow(
            "选择 / 重新连接表情库",
            "保存后切换到新的表情库；有活动任务时请先等待完成。",
            [("选择文件夹…", self._choose_library, True)], self))
        section.add_row(self._track(RangeRow("最近使用上限", "设置主面板与快速面板显示的最近使用表情数量。", "recent_limit",
                     self.config.get("recent_limit", 30), 1, 999, 1, self, count_only=True), "recent_limit", 30))

        section = self._section("MAINTENANCE")
        section.add_row(ActionRow(
            "检查表情状态", "检查表情文件是否仍然存在。\n找不到的表情会标记为已失效，不会删除记录。",
            [("立即检查", self._check_library, False)], self))
        section.add_row(ActionRow(
            "在文件管理器中打开", "直接查看表情库中的真实表情文件。",
            [("打开表情库目录", self._open_library, False)], self))
        self._build_backup_settings()

    def _build_backup_settings(self):
        if self.storage is None:return
        from services.backup_service import backup_service
        from services.library_backup import output_directory
        self._backup_service=backup_service(self.storage,self)
        section=self._section('自动备份')
        section.add_row(self._track(SwitchRow('自动备份','开启并保存后，按间隔在空闲时备份；首次不会立即运行。',
            'backup_enabled',self.config.get('backup_enabled',False),self),'backup_enabled',False))
        section.add_row(self._track(RangeRow('备份间隔','前台繁忙时暂缓，空闲后继续。','backup_interval_hours',
            self.config.get('backup_interval_hours',24),1,720,1,self,count_only=True,unit='小时'),'backup_interval_hours',24))
        self.backup_path_row=BackupPathRow('备份保存位置','默认放在当前表情库旁的独立目录，也可选择其他磁盘。',
            self.config.get('backup_path',''),output_directory(self.storage.library_root),self._choose_backup_path,self)
        section.add_row(self._track(self.backup_path_row,'backup_path',''))
        section.add_row(self._track(RangeRow('保留备份数量','新备份校验成功后，才清理此表情库超出数量的旧备份。',
            'backup_keep',self.config.get('backup_keep',5),1,100,1,self,count_only=True,unit='份'),'backup_keep',5))
        self.backup_status_row=BackupStatusRow('备份与恢复','',[
            ('立即备份',self._backup_now,False),('取消备份',self._backup_service.cancel,False),
            ('打开备份位置',self._open_backup_location,False),('从备份恢复…',self._restore_backup,False)],self)
        section.add_row(self.backup_status_row)
        self._backup_service.changed.connect(self._refresh_backup_status)
        i18n_engine.language_changed.connect(self._refresh_backup_status)
        self.settings_changed.connect(self._backup_settings_saved)
        self._refresh_backup_status()

    def _backup_settings_saved(self,key):
        if key.startswith('backup_'):self._backup_service.configure()

    def _choose_backup_path(self):
        from services.library_backup import output_directory
        directory=QFileDialog.getExistingDirectory(self,t('选择备份保存位置'),self.backup_path_row.value() or str(output_directory(self.storage.library_root)))
        if not directory:return
        try:output_directory(self.storage.library_root,directory)
        except Exception as exc:self.show_error(t('无法使用此位置'),t(str(exc)));return
        self.backup_path_row.set_value(directory);self._stage('backup_path',directory)

    def _refresh_backup_status(self):
        from services.backup_service import STATUS_TEXT,PHASE_TEXT
        from datetime import datetime
        service=self._backup_service;state=service.state;success=state.get('last_success_at','')
        try:success=datetime.fromisoformat(success).astimezone().strftime('%Y-%m-%d %H:%M:%S') if success else t('尚未备份')
        except ValueError:pass
        status='备份服务启动失败' if service.startup_error else STATUS_TEXT[state['state']]
        if service.active and service.job.get('mode')=='restore':
            status={'running':'正在恢复','paused':'恢复因前台繁忙暂缓','waiting':'等待开始恢复'}.get(state['state'],status)
        lines=[t('当前状态：{state}').format(state=t(status)),t('上次成功备份：{time}').format(time=success)]
        if service.detail:lines.append(t(service.detail))
        if service.active and service.phase:lines.append(t(PHASE_TEXT.get(service.phase,service.phase)))
        if service.active and service.progress[1]>0:lines.append(t('进度：{value}%').format(value=int(service.progress[0]*100/service.progress[1])))
        if state.get('last_error'):lines.append(t('最近失败原因：{reason}').format(reason=t(state['last_error'])))
        if service.operation_error:lines.append(t(service.operation_error))
        if service.startup_error:lines.append(service.startup_error)
        self.backup_status_row.set_hint('\n'.join(lines))
        for button,enabled in zip(self.backup_status_row.findChildren(PushButton),
                (not service.pending,service.pending,bool(state.get('last_valid_location')),not service.pending)):
            button.setEnabled(enabled)

    def _backup_pending(self):
        if any(k.startswith('backup_') for k in self.pending):
            self.show_error(t('请先保存设置'),t('请先保存或放弃备份设置，再开始操作。'));return True
        return False

    def _backup_now(self):
        if self._backup_pending():return
        try:self._backup_service.request_backup()
        except Exception as exc:self.show_error(t('无法开始备份'),t(str(exc)))

    def _restore_backup(self):
        if self._backup_pending():return
        archive,_=QFileDialog.getOpenFileName(self,t('选择表情库备份'),str(self._backup_service.destination),t('表情库备份 (*.nekori-backup.zip)'))
        if not archive:return
        target=QFileDialog.getExistingDirectory(self,t('选择新的空目录'),str(self.storage.index.root.parent))
        if target:self._backup_service.request_restore(archive,target)

    def _open_backup_location(self):
        from PySide6.QtGui import QDesktopServices
        from PySide6.QtCore import QUrl
        from pathlib import Path
        location=self._backup_service.state.get('last_valid_location','')
        if location:QDesktopServices.openUrl(QUrl.fromLocalFile(str(Path(location).parent)))

    def _choose_library(self,mode=None):
        if mode not in ('create','connect'):
            from fluent_ui.components.safe_round_menu import SafeRoundMenu
            from qfluentwidgets import Action
            from PySide6.QtGui import QCursor
            menu=SafeRoundMenu(parent=self)
            for name,value in [('创建新表情库…','create'),('连接已有表情库…','connect')]:
                action=Action(t(name),menu);action.triggered.connect(lambda checked=False,m=value:self._choose_library(m));menu.addAction(action)
            menu.exec(QCursor.pos());return
        directory = QFileDialog.getExistingDirectory(self, t('创建新表情库…' if mode=='create' else '连接已有表情库…'), self._library_path())
        if not directory:
            return
        try:
            from services.library_setup import check_target
            actual=check_target(directory,mode)
        except Exception as exc:
            from services.library_setup import LibraryLocationError
            self.show_error(t("连接失败"), t(str(exc)) if isinstance(exc,LibraryLocationError) else t('无法访问此目录。请检查权限或选择其他位置。'))
            return
        self._stage("library_path", directory)
        self._pending_library_mode=actual
        self.library_info.set_value(directory)
        self.library_info.set_hint(t('保存后，将切换到下面的表情库。'))

    def _check_library(self):
        if not self.storage:
            return
        self.storage.cleanup_dead_links()
        self.settings_changed.emit("library_rescan")
        missing = sum(1 for r in self.storage.index.resources() if r["status"] == "missing")
        self.show_success(t("检查完成"), t('已失效的表情：{value_0} 项').format(value_0=missing))

    def _open_library(self):
        from PySide6.QtGui import QDesktopServices
        from PySide6.QtCore import QUrl
        QDesktopServices.openUrl(QUrl.fromLocalFile(self._library_path()))

    def _page_theme(self):
        section = self._section("APPEARANCE")
        section.add_row(self._track(ModeRow(
            "界面模式", "", "appearance_mode", self.config.get("appearance_mode", "system"),
            MODE_CHOICES['appearance_mode'], self),
            "appearance_mode", "system"))
        row = AccentRow(self.pending.get('accent_color', self.config.get('accent_color', visual.DEFAULT_ACCENT)), self)
        section.add_row(self._track(row, 'accent_color', visual.DEFAULT_ACCENT))
        section.add_row(self._track(SwitchRow(
            '界面动效', '控制窗口和界面的过渡动画。',
            'ui_animations_enabled', self.config.get('ui_animations_enabled', True), self),
            'ui_animations_enabled', True))
        section.add_row(self._track(SwitchRow(
            '窗口毛玻璃', '控制窗口背景的毛玻璃效果；关闭后使用不透明背景。',
            'window_acrylic_enabled', self.config.get('window_acrylic_enabled', True), self),
            'window_acrylic_enabled', self.config.default_config['window_acrylic_enabled']))

    def _page_gallery_display(self):
        section = self._section("图库显示")
        badge = self._track(SwitchRow(
            '动画标记','在动态表情上显示 {animation_badge}。悬停可预览淡化效果。',
            'show_animation_badges',self.config.get('show_animation_badges',True),self),'show_animation_badges',True)
        opacity = self._track(RangeRow('标记不透明度', '', 'animation_badge_opacity',
            self.config.get('animation_badge_opacity',100), 0, 100, 1, self, unit='%'), 'animation_badge_opacity', 100)
        position = self._track(SpatialRow('标记位置', '', 'animation_badge_position',
            self.config.get('animation_badge_position','bottom_left'), self, corners=True), 'animation_badge_position', 'bottom_left')
        self.animation_badge_example = AnimationBadgeExample(lambda key, default: self.pending.get(key, self.config.get(key,default)), badge)
        badge.text_column.addWidget(self.animation_badge_example, 0, Qt.AlignLeft)
        for row in (badge, opacity, position):
            row.changed.connect(self.animation_badge_example.update)
            section.add_row(row)
        section.add_row(self._track(SwitchRow(
            '新表情标记', '新添加的表情显示 {new_resource_icon} 星标，悬停查看后消除。\n关闭并保存将清除现有星标。',
            'show_new_resource_markers', self.config.get('show_new_resource_markers', True), self),
            'show_new_resource_markers', True))
        section.add_row(self._track(
            RangeRow("缩略图大小", "调整图库缩略图大小，也可在主面板按住 Ctrl 滚动滚轮。",
                     "thumbnail_size", self.config.get("thumbnail_size", 120), 60, 300, 10, self),
            "thumbnail_size", 120))

        section.add_row(self._track(
            RangeRow("图库分类图标大小", "调整图库中分类的图标大小。",
                     "gallery_node_icon_size", self.config.get("gallery_node_icon_size", 22), 14, 48, 1, self),
            "gallery_node_icon_size", 22))

        section.add_row(self._track(SwitchRow(
            '自动分类图标','为尚无图标的分类自动生成图标；开启后也会补全已有分类。',
            'auto_category_icons',self.config.get('auto_category_icons',False),self),'auto_category_icons',False))
        section = self._section("SIDEBAR")
        mode = self._track(ModeRow(
            "分类栏显示方式", "在分类树和分类图标视图之间切换，也可使用分类栏顶部按钮。", "sidebar_mode",
            self.config.get('sidebar_mode', 'tree'), MODE_CHOICES['sidebar_mode'], self),
            'sidebar_mode', 'tree')
        section.add_row(mode)
        self.icon_options = self._track(SwitchRow(
            "显示分类名称", "在分类图标视图下显示分类名称。", 'sidebar_show_labels', self.config.get('sidebar_show_labels', True), self),
            'sidebar_show_labels', True)
        section.add_row(self.icon_options)
        mode.changed.connect(lambda: self.icon_options.setEnabled(mode.value() == 'categorized_icons'))
        self.icon_options.setEnabled(mode.value() == 'categorized_icons')
        section.add_row(self._track(
            RangeRow("分类栏图标大小", "调整分类栏中的图标大小。",
                     "sidebar_icon_size", self.config.get("sidebar_icon_size", 20), 14, 48, 1, self),
            "sidebar_icon_size", 20))
        section = self._section('标签面板')
        section.add_row(self._track(SpatialRow(
            "标签面板位置", "点击示意窗口边缘，设置标签面板位置。", 'tag_panel_placement',
            self.config.get('tag_panel_placement', 'bottom'), self),
            'tag_panel_placement', 'bottom'))

    def _page_quick_panel(self):
        section = self._section("QUICK PANEL")
        section.add_row(self._track(ModeRow('快捷面板驻留',
            '临时使用：成功完成操作或点击面板外部时收起。\n保持展开：连续使用，直到主动关闭。',
            PRESENTATION, self.config.get(PRESENTATION, 'temporary'),
            MODE_CHOICES[PRESENTATION], self), PRESENTATION, 'temporary'))
        section.add_row(self._track(RangeRow('快速面板缩略图大小', '', 'quick_panel_thumbnail_size',
            self.config.get('quick_panel_thumbnail_size', 72), 40, 200, 6, self), 'quick_panel_thumbnail_size', 72))
        section.add_row(self._track(
            RangeRow("面板宽度", "", "quick_panel_width",
                     self.config.get("quick_panel_width", 360), 250, 800, 10, self),
            "quick_panel_width", 360))
        section.add_row(self._track(
            RangeRow("面板高度", "", "quick_panel_height",
                     self.config.get("quick_panel_height", 480), 150, 1000, 10, self),
            "quick_panel_height", 480))


    def _page_app_icon(self):
        section = self._section("APPLICATION ICON")
        self.icon_preview = QLabel(self)
        self.icon_preview.setFixedSize(72, 72)
        self.icon_preview.setAlignment(Qt.AlignCenter)
        self.icon_preview.setStyleSheet(
            f"border: 1px solid {visual.colors()['border']};")
        self._refresh_icon_preview()
        from fluent_ui.components.setting_rows import SettingRow
        row = SettingRow("当前软件图标", "用于主窗口、任务栏和托盘。动图使用选定的缩略画面，更换后立即生效。", self)
        row.add_control(self.icon_preview)
        section.add_row(row)
        from fluent_ui.components.interaction_controls import DropDownButton
        from fluent_ui.components.safe_round_menu import SafeRoundMenu
        from qfluentwidgets import Action
        self.icon_change = DropDownButton(self)
        bind_text(self.icon_change, '更改', 'setText')
        menu = SafeRoundMenu(parent=self.icon_change)
        for text, callback in [('从本地文件选择…', self._pick_app_icon_file),
                               ('从表情库选择…', self._pick_app_icon_resource), ('恢复默认', self._reset_app_icon)]:
            action = translated(Action, text, parent=menu)
            action.triggered.connect(callback)
            menu.addAction(action)
        self.icon_change.setMenu(menu)
        row.add_control(self.icon_change)

    def _refresh_icon_preview(self):
        from PySide6.QtGui import QPixmap
        from services.app_icon import ApplicationIconService
        path = ApplicationIconService(self.config).current_path()
        if os.path.exists(path):
            self.icon_preview.setPixmap(
                QPixmap(path).scaled(self.icon_preview.size()-QSize(12,12), Qt.KeepAspectRatio, Qt.SmoothTransformation))

    def _apply_icon_change(self):
        self._refresh_icon_preview()
        self.settings_changed.emit("app_icon")

    def _pick_app_icon_file(self):
        path, _ = QFileDialog.getOpenFileName(
            self, t("选择软件图标"), "", t("图片文件 (*.png *.jpg *.jpeg *.gif *.webp *.bmp *.ico)"))
        if not path:
            return
        self._set_icon(path)

    def _pick_app_icon_resource(self):
        if not self.storage:
            return
        images = self.storage.get_all_images()
        if not images:
            self.show_error(t("表情库为空"), t("请先导入表情"))
            return
        choices = [(p, os.path.basename(p)) for p in images[:400]]
        from fluent_ui.components.dialogs import choose_item
        path, ok = choose_item(self.window(), "选择程序图标", "选择表情", choices, code="ICON")
        if ok:
            self._set_icon(path)

    def _set_icon(self, path):
        from services.app_icon import ApplicationIconService
        try:
            ApplicationIconService(self.config, storage=self.storage).set_from_image(path)
        except Exception as exc:
            self.show_error(t("设置图标失败"), str(exc))
            return
        self._apply_icon_change()
        self.show_success(t("程序图标已更新"), quiet=True)

    def _reset_app_icon(self):
        from services.app_icon import ApplicationIconService
        # Replacing the application icon replaces a visible identity choice, and
        # the previous image is not restored by Discard, so it is confirmed.
        if not dialogs.confirm(self.window(), t("恢复默认图标"),
                               t("恢复为软件自带的默认图标？"),
                               ok_text=t("恢复默认"), danger=True, code="APPICON/RESET"):
            return
        ApplicationIconService(self.config).reset()
        self._apply_icon_change()
        self.show_success(t("已恢复默认图标"), quiet=True)

    def _page_hotkeys(self):
        section = self._section('面板快捷键')
        for title, hint, key, default in (
            ('主面板快捷键', '显示或隐藏主面板。', 'global_hotkey', 'ctrl+shift+e'),
            ('快速面板快捷键', '显示或隐藏快速面板。', 'quick_panel_hotkey', 'alt+2'),
            ('剪贴板搜索快捷键', '读取剪贴板文字，在快速面板中搜索；留空禁用。', 'clipboard_search_hotkey', ''),
        ):
            section.add_row(self._track(HotkeyRow(title, hint, key,
                self.config.get(key, default), self), key, default))
        section = self._section('快捷导入')
        section.add_row(self._track(SwitchRow('启用快捷键导入',
            '复制表情后，使用快捷键添加到表情库，不归入分类。',
            'clipboard_import_enabled', self.config.get('clipboard_import_enabled', True), self),
            'clipboard_import_enabled', True))
        section.add_row(self._track(HotkeyRow('导入表情快捷键', '将剪贴板中的表情添加到表情库。',
            'clipboard_import_hotkey', self.config.get('clipboard_import_hotkey', 'ctrl+alt+v'), self),
            'clipboard_import_hotkey', 'ctrl+alt+v'))
        section = self._section('Esc 隐藏面板')
        for key, title in (('esc_hide_main', '主面板'), ('esc_hide_quick', '快速面板')):
            row = SwitchRow(title, '没有其他需要优先取消的操作时，按 Esc 隐藏主面板。' if key == 'esc_hide_main' else '按 Esc 隐藏快速面板。',
                            key, self.config.get(key, False), self)
            section.add_row(self._track(row, key, False))

    def _page_send(self):
        section = self._section('发送行为')
        mode = ModeRow('发送模式',
            '仅复制：单击选中，双击或按 Enter 复制；快捷面板单击即可复制。\n快速发送：单击表情粘贴至当前输入位置，浏览时保持原有输入焦点；无可用输入目标时仅复制。\n两种方式均支持拖动表情至聊天窗口。',
            DELIVERY_MODE, self.config.get(DELIVERY_MODE, 'copy_only'),
            MODE_CHOICES[DELIVERY_MODE], self)
        section.add_row(self._track(mode, DELIVERY_MODE, 'copy_only',
                                    lambda: self._stage_mode_choice(mode.value())))
        # Clicking the currently displayed safe copy-only value is also an
        # explicit choice for a legacy user who has not chosen yet.
        for item in mode.segment.items.values():
            item.clicked.connect(lambda *_: self._stage_mode_choice(mode.value()))
        section.add_row(self._track(ModeRow('静态图发送格式',
            '仅影响静态图通过剪贴板发送；已有动图保留原格式。接收效果由聊天软件决定。',
            FORMAT_KEY, configured_send_format(self.config),
            [('original', '原图'), ('gif', 'GIF（兼容）'), ('webp', '无损 WebP')], self),
            FORMAT_KEY, 'gif'))
        section.add_row(self._track(SwitchRow('发送后自动隐藏主面板',
            '表情发送成功后隐藏主面板。',
            'hide_main_after_paste', self.config.get('hide_main_after_paste', False), self),
            'hide_main_after_paste', False))

    def _stage_mode_choice(self, value):
        self._stage(DELIVERY_MODE, value)
        self._stage(NEEDS_CHOICE, False)
        # The displayed safe mode might not change, while the migration flag
        # does. Keep its pending indicator aligned to the explicit choice.
        self._set_dirty(bool(self.pending))

    def _page_sounds(self):
        section = self._section('音量')
        section.add_row(self._track(RangeRow('音效音量', '调整操作音效及试听音量。',
            'sound_volume', self.config.get('sound_volume', 85), 0, 100, 1, self, unit='%'), 'sound_volume', 85))
        section = self._section('操作音效')
        self._sound_rows = {}
        for event, title, hint in (
            ('send', '发送提示音', '表情成功发送后播放，复制时不播放。'),
            ('import', '添加提示音', '新表情添加成功后播放，每批提示一次。'),
            ('delete', '删除提示音', '表情删除成功后播放，每批提示一次。'),
            ('reorder', '排序提示音', '拖动排序并改变顺序后播放。'),
            ('category', '添加到分类提示音', '已有表情加入新分类后播放，移动时不播放。'),
        ):
            enabled_key, path_key = event+'_sound_enabled', event+'_sound_path'
            row = SoundEventRow(title, hint, self.config.get(enabled_key, False),
                self.config.get(path_key, ''), lambda checked=False, e=event: self._pick_sound(e),
                lambda checked=False, e=event: self._preview_sound(e),
                lambda checked=False, e=event: self._set_sound(e, ''), self)
            self._track(row.enabled_field, enabled_key, False)
            self._track(row.path_field, path_key, '')
            section.add_row(row)
            self._sound_rows[event] = row
        from services.send_sound import sound_for
        self._sound_player = sound_for(self.config)
        self._sound_player.preview_changed.connect(self._sound_preview_changed)
        self._sound_player.preview_failed.connect(self._sound_preview_failed)
        self._sound_preview_changed(self._sound_player.preview_event)

    def _sound_preview_changed(self, event):
        for name, row in self._sound_rows.items():
            row.set_previewing(name == event)

    def _sound_preview_failed(self, event, message):
        self.show_error(t('试听失败'), t(message))

    def _set_send_sound(self,path):
        self._set_sound('send',path)

    def _set_sound(self,event,path):
        player=getattr(self,'_sound_player',None)
        if player is not None and player.preview_event == event:
            player.stop_preview()
        key=event+'_sound_path'
        self._stage(key,path)
        self._all_rows[key][0].set_value(path)

    def _pick_send_sound(self):
        self._pick_sound('send')

    def _pick_sound(self,event):
        path,_=QFileDialog.getOpenFileName(self,t('选择音效文件'),'',t('WAV 音效 (*.wav)'))
        if path:self._set_sound(event,path)

    def _preview_send_sound(self):
        self._preview_sound('send')

    def _preview_sound(self,event):
        from services.send_sound import sound_for
        player=sound_for(self.config)
        if player.preview_event == event:
            player.stop_preview()
            return
        key=event+'_sound_path'
        player.play(self.config,event=event,preview=True,
            path=self.pending.get(key,self.config.get(key,'')),
            volume=self.pending.get('sound_volume',self.config.get('sound_volume',85)))

    def _page_packages(self):
        section = self._section("NEKORI PACKAGE")
        section.add_row(ActionRow(
            "导出 Nekori 表情合集",
            "保存全部表情，以及分类、图标、标签与排列顺序。",
            [("导出…", self.export_nekori_package, True)], self))
        section.add_row(ActionRow(
            "导入 Nekori 表情合集",
            "恢复表情合集中的内容与排列顺序。\n重复表情由你选择如何处理。",
            [("导入…", self.import_nekori_package, True)], self))

        section = self._section("SUZU SHARE PACKAGE")
        section.add_row(ActionRow(
            "导入 Suzu 兼容表情合集",
            "导入 Suzu 分享的表情与标签。\nSuzu 格式不包含完整分类与排列顺序。",
            [("导入…", self.import_suzu_share, False)], self))

        section.add_row(SuzuExportRow('导出 Suzu 兼容表情合集', '将表情导出为 Suzu 兼容的分享格式。\n不包含 Nekori 的完整分类和排序信息。',
            [('导出全部…', lambda: self._legacy_share('all')), ('选择分类…', lambda: self._legacy_share('categories'))], self))
        section.add_row(ActionRow('拆分表情合集', '将表情 ZIP 拆分为不超过 100MB 的分享包。',
            [('拆分…', lambda: self._legacy_share('split'))], self))

    def export_nekori_package(self):
        from services.nekori_package import NekoriPackageService
        from fluent_ui.components.exchange_task_dialog import run_exchange_task
        path, _ = QFileDialog.getSaveFileName(
            self, t("导出 Nekori 表情合集"), "NekoriEmojy.nkpkg.zip", t("Nekori 表情合集 (*.zip)"))
        if not path:
            return
        if not path.lower().endswith(".zip"):
            path += ".zip"
        from services.export_control import ExportCancelled
        service = NekoriPackageService(self.storage)
        try:
            manifest = run_exchange_task(
                self.window(), "正在导出 Nekori 表情合集",
                lambda progress, cancel: service.export(path, progress, cancel_check=cancel), cancellable=True)
        except ExportCancelled:
            from fluent_ui.components.feedback import feedback_for
            feedback_for(self.window()).notice(t('导出已停止'), t('未完成的临时文件已清理，原有目标文件保持不变。'))
            return
        except Exception as exc:
            self.show_error(t("导出失败"), str(exc))
            return
        if manifest.get('skipped'):
            from fluent_ui.components.feedback import feedback_for
            feedback_for(self.window()).notice(t('导出不完整'),
                t('已导出 {written} 张表情，另有 {skipped} 张未能写入。请检查来源文件后重试。').format(
                    written=manifest['resources'], skipped=manifest['skipped']) + '\n' + path, warning=True)
        else:
            self.show_success(t("导出完成"), t('表情 {value_0} 项，分类 {value_1} 个\n{value_2}').format(value_0=manifest['resources'], value_1=manifest['nodes'], value_2=path))

    def import_nekori_package(self):
        from services.nekori_package import NekoriPackageService
        path, _ = QFileDialog.getOpenFileName(
            self, t("导入 Nekori 表情合集"), "", t("Nekori 表情合集 (*.zip)"))
        if not path:
            return
        service = NekoriPackageService(self.storage)
        self._queue_import(path,lambda progress:service.import_package(path,progress))

    def import_suzu_share(self):
        from services.exchange_import import ExchangeImportService
        path, _ = QFileDialog.getOpenFileName(self, t("导入 Suzu 兼容表情合集"), "", t("表情合集 (*.zip)"))
        if not path:
            return
        service = ExchangeImportService(storage=self.storage)
        self._queue_import(path,lambda progress:service.import_zip(path,progress))

    def _queue_import(self,source,operation,*,kind='import'):
        from fluent_ui.components.import_queue import import_queue
        from services.resource_import import ImportTarget
        return import_queue(self.storage).submit([source],ImportTarget(),self,operation=operation,kind=kind)

    def _page_migration(self):
        section = self._section("Suzu 数据兼容")
        section.add_row(ActionRow(
            "Suzu 迁移",
            "从 Suzu 复制表情、分类与标签。\n迁移前可预览，原有 Suzu 数据不受影响。",
            [("从本机 Suzu 迁移", self.migrate_from_suzu_data, True),
             ("从表情压缩包迁移", self.migrate_from_suzu_package, False)], self))

    def migrate_from_suzu_data(self):
        from services.suzu_migration import SuzuMigrationService
        from fluent_ui.components.exchange_task_dialog import run_exchange_task
        from fluent_ui.components.suzu_instance_dialog import SuzuInstanceDialog
        service = SuzuMigrationService(self.storage)
        dialog = SuzuInstanceDialog(self.window(), service)
        if not dialog.exec() or not dialog.selected_data_dir:
            return
        directory = dialog.selected_data_dir
        self._queue_import(directory,lambda progress:service.migrate_from_data_dir(directory,progress),kind='migration')

    def migrate_from_suzu_package(self):
        path, _ = QFileDialog.getOpenFileName(self, t("选择 Suzu 表情压缩包"), "", t("表情合集 (*.zip)"))
        if not path:
            return
        from services.suzu_migration import SuzuMigrationService
        from fluent_ui.components.exchange_task_dialog import run_exchange_task
        service = SuzuMigrationService(self.storage)
        try:
            preview = run_exchange_task(self.window(), t('迁移预览'), lambda progress: service.preview_package(path, progress))
            if not dialogs.confirm(self.window(), t('迁移预览'),
                t('表情 {value_0} 项，分类 {value_1} 个\n{categories}').format(value_0=preview['resources'],value_1=preview['nodes'],categories='、'.join(preview['categories'])), ok_text=t('开始迁移')):
                return
            self._queue_import(path,lambda progress:service.migrate_from_package(path,progress),kind='migration')
        except Exception as exc:
            self.show_error(t("迁移失败"), str(exc))
            return

    def _page_settings_file(self):
        section = self._section("SETTINGS FILE")
        self.export_hint = ActionRow(
            "导出设置", "将已保存的设置导出为 JSON 文件。",
            [("导出…", self._export_settings, True)], self)
        section.add_row(self.export_hint)
        import_row = ActionRow(
            "导入设置", "从 JSON 文件载入设置，需点击“保存”才能保留这些更改。",
            [("导入…", self._import_settings, False)], self)
        reset_row = ActionRow(
            "恢复全部默认", "将应用设置恢复为默认值。点击“保存”后才会保留修改；不会改动表情库内容。",
            [("恢复全部默认", self._restore_all_defaults, False)], self)
        section.add_row(import_row)
        section.add_row(reset_row)
        self._dirty_blocked_actions = [import_row.controls.itemAt(0).widget(), reset_row.controls.itemAt(0).widget()]
        self._set_dirty(bool(self.pending))

    def _page_about(self):
        from services.update_service import current_version
        section = self._section("APPLICATION")
        self.version_row=SettingRow('版本')
        from fluent_ui.components.update_center import VersionLabel
        self.version_label=VersionLabel('v'+current_version(),self.version_row)
        self.version_label.setFont(visual.font('data'))
        self.version_row.layout().itemAt(0).layout().addWidget(self.version_label)
        from fluent_ui.components.update_center import UpdateCheckButton
        self.btn_update=UpdateCheckButton(self.version_row)
        self.btn_update.clicked.connect(self._open_updates);self.version_row.add_control(self.btn_update)
        section.add_row(self.version_row)
        section.add_row(self._track(SwitchRow(
            '自动检查更新', '每 24 小时在后台检查更新，网络失败后 1 小时重试。下载和安装由你确认。',
            'auto_check_updates', self.config.get('auto_check_updates', True), self),
            'auto_check_updates', True))
        self.diagnostics_row=ActionRow(
            '诊断资料', '查看本地日志，或导出经脱敏处理的日志及版本、系统运行信息；不包含表情文件或应用配置文件，也不会自动上传。',
            [('查看日志',self._open_logs,False),('导出诊断资料…',self._export_diagnostics,False)],self)
        section.add_row(self.diagnostics_row)
        self.update_badge=QLabel(self.version_row)
        self.version_row.layout().itemAt(0).layout().addWidget(self.update_badge)
        self.update_badge.hide()
        from fluent_ui.components.update_center import update_center
        state=update_center();state.changed.connect(self._sync_update_status);self._sync_update_status()
        from fluent_ui.views.about_view import AboutInformation
        self.about_information=AboutInformation(self.body_widget)
        section.add_row(self.about_information)

    def _open_updates(self):
        from fluent_ui.components.update_center import update_center
        update_center().open(self.window())

    def _open_logs(self):
        from services.crash_evidence import install
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QDesktopServices
        directory=install()
        if directory is None or not QDesktopServices.openUrl(QUrl.fromLocalFile(str(directory))):
            self.show_error(t('无法打开日志目录'),'')

    def _export_diagnostics(self):
        from services.diagnostic_export import export_diagnostics
        from services.export_control import ExportCancelled
        from fluent_ui.components.exchange_task_dialog import run_exchange_task
        from fluent_ui.components.feedback import feedback_for
        path,_=QFileDialog.getSaveFileName(self.window(),t('导出诊断资料'),
                                          'NekoriEmojy-diagnostics.zip','ZIP (*.zip)')
        if not path:
            feedback_for(self).notice(t('诊断导出已取消'));return
        try:
            run_exchange_task(self.window(),t('导出诊断资料'),
                              lambda progress,cancel:export_diagnostics(path,progress,cancel),cancellable=True)
            self._show_diagnostic_result(os.path.abspath(path))
        except ExportCancelled:
            feedback_for(self).notice(t('诊断导出已取消'))
        except Exception as exc:
            self.show_error(t('诊断导出失败'),str(exc))

    def _show_diagnostic_result(self, path):
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QDesktopServices
        from PySide6.QtWidgets import QApplication
        dialog = dialogs.NekoriDialog(self.window(), t('诊断导出完成'))
        label = QLabel(path, dialog)
        label.setWordWrap(True)
        label.setTextInteractionFlags(Qt.TextSelectableByMouse | Qt.TextSelectableByKeyboard)
        dialog.add_widget(label)
        dialog.add_button(t('打开所在文件夹'), on_click=lambda:
                          QDesktopServices.openUrl(QUrl.fromLocalFile(os.path.dirname(path))))
        dialog.add_button(t('复制路径'), on_click=lambda: QApplication.clipboard().setText(path))
        dialog.add_button(t('关闭'), role='primary', on_click=dialog.accept)
        dialog.resize(620, dialog.sizeHint().height())
        dialog.exec()

    def _sync_update_status(self):
        if not hasattr(self,'update_badge'):return
        from fluent_ui.components.update_center import update_center
        release=update_center().release
        self.version_label.set_update_available(bool(release))
        self.update_badge.setVisible(bool(release))
        self.update_badge.setText(t('有可用更新')+(' · v'+release['version'] if release else ''))
        color=visual.colors()['warning'] if release else visual.colors()['text_secondary']
        self.version_label.setStyleSheet(f'color:{color};')
        self.update_badge.setStyleSheet(f'color:{color};')
        self.btn_update.set_available(bool(release))

    # ==================================================================
    # Save / discard / defaults / settings file
    # ==================================================================
    def _stage(self, key, value):
        if key=='win10_acrylic_confirmed':return
        if key=='window_acrylic_enabled' and value:
            from services.acrylic_policy import is_windows10
            if is_windows10() and not (self.config.get('win10_acrylic_confirmed',False) or getattr(self,'_win10_consent',False)):
                if not dialogs.confirm(self.window(),t('毛玻璃兼容性提示'),t('Windows 10 环境下启用毛玻璃可能导致窗口拖动延迟、卡顿或显示异常。建议保持关闭。仍要开启吗？'),ok_text=t('仍然开启')):
                    row=self._all_rows.get(key,(None,))[0]
                    if row:row.set_value(False)
                    return
                self._win10_consent=True
        saved = self._autostart_enabled() if key == 'autostart' else self.config.config.get(key, self.config.default_config.get(key))
        if key == 'accent_color':
            from PySide6.QtGui import QColor
            saved, value = QColor(saved).name(), QColor(value).name()
        if value == saved:
            self.pending.pop(key, None)
        else:
            self.pending[key] = value
        if key in PREVIEW_KEYS and self.preview_enabled:
            if value == saved:
                self.config.preview_values.pop(key, None)
                self._preview_backup.pop(key, None)
            else:
                self._preview_backup.setdefault(key, saved)
                self.config.preview_values[key] = value
            if key == 'accent_color':
                self.settings_changed.emit('accent_preview')
                self._accent_commit_timer.start()
            else:
                self.settings_changed.emit(key)
        self._set_dirty(bool(self.pending))

    def sync_external_preference(self, key, value):
        """An explicit main-window shortcut commits its value and refreshes cached controls."""
        self.pending.pop(key, None)
        self._preview_backup.pop(key, None)
        self.config.preview_values.pop(key, None)
        row = self._all_rows.get(key, (None,))[0]
        if row is not None:
            row.set_value(value)
        if key == 'sidebar_mode' and hasattr(self, 'icon_options'):
            self.icon_options.setEnabled(value == 'categorized_icons')
        self._set_dirty(bool(self.pending))

    def _on_row_changed(self, key):
        row = self._rows.get(key, (None, None))[0]
        if row is not None:
            self._stage(key, row.value())

    def _on_preview_toggled(self, enabled):
        self._accent_commit_timer.stop()
        self.preview_enabled = bool(enabled)
        # This is a preference of the editor itself, not an unsaved setting.
        self.config.set('settings_preview',self.preview_enabled)
        self.pending.pop('settings_preview',None)
        for key, value in self._preview_backup.items():
            self.config.preview_values[key] = self.pending.get(key, value) if enabled else value
            if not enabled:
                self.config.preview_values.pop(key, None)
            self.settings_changed.emit(key)
        if enabled:
            for key, value in list(self.pending.items()):
                if key in PREVIEW_KEYS and key not in self._preview_backup:
                    self._stage(key, value)
        self._set_dirty(bool(self.pending))

    def _set_dirty(self, dirty):
        self._dirty = bool(dirty)
        for key,(row,_) in self._all_rows.items():
            row.set_pending(key in self.pending or (key == DELIVERY_MODE and NEEDS_CHOICE in self.pending))
        self.dirty_label.setText(t("未保存的修改") if dirty else "")
        self.dirty_label.setVisible(bool(dirty))
        valid = self._hotkeys_valid(self.pending)
        self.btn_save.setEnabled(dirty and valid)
        self.btn_discard.setEnabled(dirty)
        self.btn_import.setEnabled(not dirty)
        self.btn_defaults.setEnabled(not dirty)
        for button in getattr(self, '_dirty_blocked_actions', []):
            button.setEnabled(not dirty)
        if hasattr(self, 'export_hint'):
            self.export_hint.set_hint(t('未保存修改不会包含在导出文件中。') if dirty else t('将已保存的设置导出为 JSON 文件。'))

    def has_pending_changes(self):
        return bool(self.pending)

    def save(self):
        if getattr(getattr(self.window(), "owner", None), "_library_switching", False):return False
        self._accent_commit_timer.stop()
        keys = dict(self.pending)
        if not keys:
            return True
        switch_owner=getattr(self.window(),'owner',None)
        keys.update(send_format_changes(keys))
        switching = False
        if 'library_path' in keys and hasattr(switch_owner, 'switch_library'):
            from services.library_switch import same_library
            try:
                switching = not same_library(self.storage, keys['library_path'])
            except (OSError, ValueError) as error:
                self.show_error(t('无法切换表情库'), str(error))
                return False
            if not switching:
                keys['library_path'] = self.storage.library_root
            elif reason := switch_owner.library_switch_block_reason():
                self.show_error(t('无法切换表情库'), t(reason))
                return False
        if not self._hotkeys_valid(keys):
            return False
        if switching or any(key.startswith('backup_') for key in keys):
            from services.library_backup import output_directory
            values={**self.config.config,**keys}
            try:
                if not 1<=values['backup_interval_hours']<=720 or not 1<=values['backup_keep']<=100:
                    raise ValueError('备份设置中的数值超出允许范围')
                output_directory(keys.get('library_path', self._library_path()), values.get('backup_path',''))
            except Exception as exc:self.show_error(t('保存失败'),t(str(exc)));return False
        if keys.get('window_acrylic_enabled') and getattr(self,'_win10_consent',False):keys['win10_acrylic_confirmed']=True
        original = dict(self.config.config)
        original.update(self._preview_backup)
        autostart_before = self._autostart_enabled()
        autostart_applied = False
        command = getattr(self.config, 'clipboard_import_command', None)
        hotkey_changed = bool({'clipboard_import_enabled', 'clipboard_import_hotkey'} & keys.keys())
        if command and hotkey_changed and not command.configure(keys):
            self.show_error(t('保存失败'), t(command.hotkey.error))
            return False
        search_command=getattr(self.config,'clipboard_search_command',None)
        search_changed='clipboard_search_hotkey' in keys
        if search_command and search_changed and not search_command.configure(keys):
            if command and hotkey_changed:command.configure(original)
            self.show_error(t('保存失败'),t(search_command.hotkey.error))
            return False
        try:
            from contextlib import nullcontext
            from services.library_setup import prepare_library
            mode = getattr(self, '_pending_library_mode', 'connect')
            if 'autostart' in keys:
                self.autostart.set_enabled(keys['autostart'])
                autostart_applied = True
            values = {**self.config.config, **{k: v for k, v in keys.items() if k != 'autostart'}}
            if switching:
                retired = switch_owner.switch_library(keys['library_path'], mode, values,
                                            clear_markers=keys.get('show_new_resource_markers') is False)
            else:
                preparation = (prepare_library(keys['library_path'], mode, self.config)
                               if 'library_path' in keys and not hasattr(switch_owner, 'switch_library')
                               else nullcontext())
                with preparation:
                    if keys.get('show_new_resource_markers') is False and self.storage is not None:
                        import sqlite3
                        try:
                            with self.storage.lock, self.storage.index.connect(search=False) as db:
                                db.execute('DELETE FROM resource_unseen')
                                self.config._save_config(values)
                        except sqlite3.Error as error:
                            self.config._save_config(original)
                            raise RuntimeError(str(error)) from error
                    else:
                        self.config._save_config(values)
                    self.config.config.update(values)
        except Exception as error:
            if 'library_path' not in keys and not isinstance(error,(OSError,RuntimeError)):raise
            self.config.config.clear()
            self.config.config.update(original)
            if command and hotkey_changed:command.configure(original)
            if search_command and search_changed:search_command.configure(original)
            failure = str(error)
            if 'library_path' in keys:
                from services.library_setup import LibraryLocationError
                failure=t(str(error)) if isinstance(error,LibraryLocationError) else t('无法准备表情库或保存设置。\n请检查目录是否可写，然后重试或选择其他位置。')
            if autostart_applied:
                try:
                    self.autostart.set_enabled(autostart_before)
                except (OSError, RuntimeError):
                    failure = t('开机启动设置未能恢复，请检查后重试。')
            if 'autostart' in keys:
                self.pending.pop('autostart', None)
                self._sync_autostart()
            self._set_dirty(bool(self.pending))
            self.show_error(t('保存失败'), failure)
            return False
        active = switch_owner.setting_interface if switching else self
        errors = []
        try:
            self._finish_save(active, keys, original, errors)
        finally:
            if switching:
                from services.library_switch import retire_library
                errors.extend(retire_library(switch_owner, retired))
        if errors:
            details = '\n'.join(f'{t(title)}：{reason}' for title, reason in dict.fromkeys(errors))
            active.show_error(t('设置已保存'), details)
        else:
            active.show_success(t('设置已保存'), quiet=True)
        return True

    def _finish_save(self, active, keys, original, errors):
        import logging

        def report(title, error):
            logging.getLogger(__name__).error('%s', title,
                                              exc_info=(type(error), error, error.__traceback__))
            errors.append((title, str(error) or type(error).__name__))

        def apply(title, operation):
            try:
                operation()
            except Exception as error:
                if active is self:
                    raise
                report(title, error)

        storage = active.storage
        enabling_icons = keys.get('auto_category_icons') is True and not original.get('auto_category_icons', False)
        if storage is not None and (active is not self or enabling_icons):
            def fill_icons():
                if active is self:
                    storage.fill_missing_category_icons()
                    return
                filled = storage.fill_missing_category_icons(
                    on_error=lambda error: report('分类图标补全失败', error))
                if filled and 'auto_category_icons' not in keys:
                    active.window().owner.gallery_interface.on_settings_changed('auto_category_icons')
            apply('分类图标补全失败', fill_icons)
        if keys.get('show_new_resource_markers') is False and storage is not None:
            apply('新表情标记', storage.unseen_changed.emit)
        self.pending.clear()
        self.config.preview_values.clear()
        self._preview_backup.clear()
        if hasattr(self, 'animation_badge_example'):
            self.animation_badge_example.update()
        if 'ui_animations_enabled' in keys:
            apply('界面动效', visual.finish_ui_animations)
            apply('界面动效', visual.theme.motion_changed.emit)
        for key, value in keys.items():
            title = str(t('应用设置失败：{key}').format(key=key))
            if active is not self:
                apply(title, lambda: active.sync_external_preference(key, value))
            if key == 'language':
                apply(title, lambda: i18n_engine.load_language(value))
            apply(title, lambda: active.settings_changed.emit(key))
        apply('设置已保存', lambda: active._set_dirty(False))
        if 'window_acrylic_enabled' in keys:
            apply('窗口毛玻璃', visual.theme.apply_material_preference)

    def _hotkeys_valid(self, keys):
        from services.import_hotkey import hotkey_parts
        bindings={};errors={}
        for key in ('global_hotkey','quick_panel_hotkey','clipboard_search_hotkey','clipboard_import_hotkey'):
            if key=='clipboard_import_hotkey' and not keys.get('clipboard_import_enabled',self.config.get('clipboard_import_enabled',True)):continue
            text=keys.get(key,self.config.get(key,''))
            if not text:continue
            try:
                binding=hotkey_parts(text)
                if binding in bindings:
                    errors[key]=errors[bindings[binding]]='快捷键不能与其它功能相同。'
                bindings[binding]=key
            except ValueError as exc:errors[key]=str(exc)
        for key in ('global_hotkey','quick_panel_hotkey','clipboard_search_hotkey','clipboard_import_hotkey'):
            row=self._all_rows.get(key,(None,))[0]
            if row is not None:
                row.set_status(t(errors.get(key,'')), error=key in errors)
        if errors:return False
        search_row=self._all_rows.get('clipboard_search_hotkey',(None,))[0]
        search_command=getattr(self.config,'clipboard_search_command',None)
        if search_row is not None and search_command is not None:
            error=search_command.hotkey.error
            search_row.set_status(t(error or ('快捷键已生效' if search_command.hotkey.binding else '快捷键未启用')), error=bool(error))
        main = keys.get("global_hotkey", self.config.get("global_hotkey", ""))
        quick = keys.get("quick_panel_hotkey", self.config.get("quick_panel_hotkey", ""))
        normalize = lambda text: '+'.join(sorted(part.strip().lower() for part in text.split('+')))
        conflict = bool(main and quick and normalize(main) == normalize(quick))
        for key in ('global_hotkey', 'quick_panel_hotkey'):
            row = self._all_rows.get(key, (None,))[0]
            if row is not None:
                row.set_status(t('主面板快捷键与快速面板快捷键不能相同') if conflict else '', error=conflict)
        row = self._all_rows.get('clipboard_import_hotkey', (None,))[0]
        enabled = keys.get('clipboard_import_enabled', self.config.get('clipboard_import_enabled', True))
        text = keys.get('clipboard_import_hotkey', self.config.get('clipboard_import_hotkey', 'ctrl+alt+v'))
        error = ''
        if enabled:
            from services.import_hotkey import hotkey_parts
            try:
                parts = hotkey_parts(text)
                for other in (main, quick):
                    try: same = parts == hotkey_parts(other)
                    except ValueError: same = False
                    if same:error = '导入快捷键不能与主面板或快速面板快捷键相同。'
            except ValueError as exc:error = str(exc)
        command = getattr(self.config, 'clipboard_import_command', None)
        if row is not None:
            status = command.hotkey.error if command else ''
            if not status:
                status = '快捷键已生效' if command and command.hotkey.binding else '快捷键未启用'
            row.set_status(t(error or status), error=bool(error or (command and command.hotkey.error)))
        conflict = conflict or bool(error)
        return not conflict

    def discard(self):
        self._win10_consent=False
        if hasattr(self,'_sound_player'):
            self._sound_player.stop_preview()
        self._accent_commit_timer.stop()
        for key, value in self._preview_backup.items():
            self.config.preview_values.pop(key, None)
            self.settings_changed.emit(key)
        self._preview_backup.clear()
        self.pending.clear()
        if hasattr(self, 'animation_badge_example'):
            self.animation_badge_example.update()
        for key, (row, default) in self._all_rows.items():
            if key == "autostart":
                row.set_value(self._autostart_enabled())
                continue
            value = self.config.get(key, default)
            row.set_value(default if value is None else value)
        self.preview_enabled = bool(self.config.get("settings_preview", True))
        self.preview_switch.blockSignals(True)
        self.preview_switch.setChecked(self.preview_enabled)
        from fluent_ui.icons import Icon
        self.preview_switch.setIcon(Icon.EYE if self.preview_enabled else Icon.EYE_OFF)
        self.preview_switch.blockSignals(False)
        self._set_dirty(False)
        if hasattr(self, 'library_info'):
            self.library_info.set_value(self._library_path())
        if hasattr(self, 'icon_options'):
            self.icon_options.setEnabled(self.config.get('sidebar_mode', 'tree') == 'categorized_icons')
        self.show_success(t("已放弃修改"), quiet=True)

    def _restore_page_defaults(self):
        if self.pending:
            return
        # Overwrites every row on this page at once, so the values the user
        # already changed here would be gone before they notice.
        if not dialogs.confirm(self.window(), t("恢复本页默认"),
                               t("把本页设置恢复为程序默认值？"),
                               ok_text=t("恢复默认"), danger=True, code="SETTINGS/PAGE",
                               hint=t("本页已修改的值会被覆盖；保存前仍可放弃修改。")):
            return
        defaults = self._default_config()
        for key, (row, _default) in list(self._rows.items()):
            if key == "app_icon":
                continue
            if key not in defaults:
                continue
            row.set_value(defaults[key])
            self._stage(key, defaults[key])
            if key == DELIVERY_MODE:
                self._stage(NEEDS_CHOICE, False)
        self._set_dirty(bool(self.pending))
        self.show_success(t("已恢复本页默认值"), t("点击保存后生效"), quiet=True)

    def _restore_all_defaults(self):
        if self.pending:
            return
        if not dialogs.confirm(self.window(), t("恢复全部默认"),
                               t("把所有应用设置恢复为程序默认值？"),
                               ok_text=t("恢复默认"), danger=True, code="SETTINGS",
                               hint=t("表情库内容、分类、标签与排序不会受影响。")):
            return
        defaults = self._default_config()
        for key, value in defaults.items():
            self._stage(key, value)
        for key, (row, _) in self._all_rows.items():
            if key in defaults:
                row.set_value(defaults[key])
        self.show_success(t('默认值已载入'), t('点击保存后生效'), quiet=True)

    def _default_config(self):
        return dict(self.config.default_config, autostart=False)

    def _export_settings(self):
        path, _ = QFileDialog.getSaveFileName(self, t("导出设置"), "NekoriEmojy-settings.json",
                                              "JSON (*.json)")
        if not path:
            return
        snapshot = dict(self.config.config)
        # Window position is machine state, not a preference: exporting it
        # would move the window of whoever imports these settings.
        payload = {k: v for k, v in snapshot.items()
                   if k not in ("window_geometry", "window_screen", "win10_acrylic_confirmed")}
        try:
            with open(path, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, indent=4, ensure_ascii=False)
        except OSError as exc:
            self.show_error(t("导出失败"), str(exc))
            return
        self.show_success(t("设置已导出"), path)

    def _import_settings(self):
        if self.pending:
            return
        path, _ = QFileDialog.getOpenFileName(self, t("导入设置"), "", "JSON (*.json)")
        if not path:
            return
        try:
            with open(path, "r", encoding="utf-8") as handle:
                payload = json.load(handle)
        except (OSError, ValueError) as exc:
            self.show_error(t("导入失败"), str(exc))
            return
        if not isinstance(payload, dict):
            self.show_error(t("导入失败"), t("设置文件格式不正确"))
            return
        defaults = self._default_config()
        values = {k: v for k, v in payload.items() if k in defaults and k!='win10_acrylic_confirmed' and type(v) is type(defaults[k])}
        if FORMAT_KEY in values and values[FORMAT_KEY] not in MODES:
            self.show_error(t('导入失败'), t('静态图发送格式不受支持'))
            return
        try:
            _normalize_import_choices(values, payload)
        except ValueError as error:
            self.show_error(t('\u5bfc\u5165\u5931\u8d25'), f"{t('\u8bbe\u7f6e\u6587\u4ef6\u683c\u5f0f\u4e0d\u6b63\u786e')} ({error})")
            return
        values.update(send_format_changes(values))
        if values.get('appearance_mode', 'system') not in ('system', 'light', 'dark') or any(values.get(k, 'nekori') not in THEMES for k in ('light_theme_key', 'dark_theme_key')):
            self.show_error(t('导入失败'), t('主题设置值不受支持'))
            return
        from PySide6.QtGui import QColor
        if 'accent_color' in values and not QColor(values['accent_color']).isValid():
            self.show_error(t('导入失败'), t('主题色无效'))
            return
        ranges = {'backup_interval_hours':(1,720),'backup_keep':(1,100),'thumbnail_size': (60, 300), 'quick_panel_thumbnail_size': (40, 200), 'sidebar_icon_size': (14, 48), 'gallery_node_icon_size': (14, 48), 'sound_volume': (0, 100), 'quick_panel_width': (250, 800), 'quick_panel_height': (150, 1000), 'recent_limit': (1, 999), 'preview_size': (100, 800), 'preview_delay': (100, 3000)}
        if any(k in values and not low <= values[k] <= high for k, (low, high) in ranges.items()):
            self.show_error(t('导入失败'), t('设置文件中的数值超出界面允许范围'))
            return
        for key, value in values.items():
            self._stage(key, value)
        for key, (row, _) in self._all_rows.items():
            if key in values:
                row.set_value(self.pending.get(key,self.config.get(key)))
        self.show_success(t('设置已载入'), t('{value_0} 项待保存，可放弃修改').format(value_0=len(values)), quiet=True)

    # ==================================================================
    # Sticky header, navigation guard, status
    # ==================================================================
    def _update_sticky_header(self, *_):
        sections = sorted((s for s in self.body_widget.findChildren(SettingSection) if s.isVisible()),key=lambda s:s.header.mapTo(self.body_widget,QPoint()).y())
        if not sections:
            self.sticky.hide()
            return
        offset = self.scroll.verticalScrollBar().value()
        if offset == 0:
            self.sticky.hide()
            return
        current = sections[0]
        for section in sections:
            if section.header.mapTo(self.body_widget,QPoint()).y() <= offset:
                current = section
            else:
                break
        if current.header.mapTo(self.body_widget,QPoint()).y() > offset or current.is_collapsed():
            self.sticky.hide()
            return
        self.sticky.setText(current.sections_key())
        self.sticky.setFixedSize(self.scroll.viewport().width(),32)
        following=[s.header.mapTo(self.body_widget,QPoint()).y()-offset for s in sections if s.header.mapTo(self.body_widget,QPoint()).y()>offset]
        self.sticky.move(0,min(0,min(following)-32) if following else 0)
        self.sticky.show()
        self.sticky.raise_()

    def confirm_close(self):
        if not self.has_pending_changes():
            return True
        dialog = dialogs.NekoriDialog(self.window(), t('有未保存的设置'), code='SETTINGS')
        dialog.add_hint(t('保存这些修改，或放弃修改后关闭设置。'))
        result = {'action': 'cancel'}
        def finish(action):
            result['action'] = action
            dialog.accept()
        dialog.add_button(t('继续编辑'), on_click=dialog.reject)
        dialog.add_button(t('放弃修改'), on_click=lambda: finish('discard'))
        dialog.add_button(t('保存并关闭'), role='primary', on_click=lambda: finish('save'))
        dialog.exec()
        if result['action'] == 'save':
            return self.save()
        if result['action'] == 'discard':
            self.discard()
            return True
        return False

    def _go_back(self):
        self.back_requested.emit()

    def showEvent(self, event):
        super().showEvent(event)
        self._sync_autostart()
        QTimer.singleShot(0, self._update_sticky_header)

    def hideEvent(self, event):
        if hasattr(self, '_sound_player'):
            self._sound_player.stop_preview()
        super().hideEvent(event)

    def _sync_autostart(self):
        row = self._all_rows.get("autostart", (None, None))[0]
        if row is not None and "autostart" not in self.pending:
            row.set_value(self._autostart_enabled())

    def show_success(self, title, content="",*,quiet=False):
        if not quiet:self.feedback_host.toast(title,content,kind='success')

    def show_error(self, title, content=""):
        details=str(content) if content and not hasattr(content,'source') else ''
        self.feedback_host.notice(title,t('操作未完成，请查看详情后重试。') if details else content,error=True,details=details)

    def refresh_theme(self):
        self._apply_style()
        if hasattr(self,'_tabs'):
            from fluent_ui.icons import Icon
            for index,(_,builder) in enumerate(self._tabs):
                if builder.__name__=='_page_language':self.tab_bar.setTabIcon(index,Icon.LANGUAGE.icon())
        self._update_sticky_header()
        self._sync_update_status()

    def _page_hover_preview(self):
            section = self._section("HOVER PREVIEW")
            section.add_row(self._track(
                RangeRow("预览浮窗大小", "鼠标悬停时弹出的大图尺寸。", "preview_size",
                         self.config.get("preview_size", 320), 100, 800, 10, self),
                "preview_size", 320))
            section.add_row(self._track(
                RangeRow("预览延迟", "鼠标停留多久后弹出预览。", "preview_delay",
                         self.config.get("preview_delay", 500), 100, 3000, 50, self, unit="毫秒"),
                "preview_delay", 500))
            section.add_row(self._track(
                ModeRow("表情预览位置", "固定：停靠在表情区右下角，被遮挡时移到左下；浮动：跟随鼠标。",
                          "preview_position", self.config.get("preview_position", "floating"),
                          MODE_CHOICES['preview_position'], self),
                "preview_position", "floating"))

    def _legacy_share(self, action):
        owner = self.window().owner
        if action == 'all':
            owner.gallery_interface._export_all_exchange_package(owner=self.window())
        elif action == 'categories':
            owner.gallery_interface._export_selected_categories_exchange_package(owner=self.window())
        else:
            from fluent_ui.views.exchange_view import split_selected_package
            split_selected_package(self.window())
