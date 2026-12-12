"""Update state and scheduling shared by Settings, About and the wordmark."""
import json
import math
import time
from copy import deepcopy
from PySide6.QtCore import QObject,Signal,Qt,QPoint,QEvent,QTimer
from PySide6.QtWidgets import QApplication,QLabel,QWidget
from services.update_service import UpdateService,current_version,install_root
from fluent_ui.components.controls import TransparentToolButton,PushButton
from fluent_ui.icons import Icon
from services.i18n import t
from services.update_protocol import MANIFEST, version_key


class VersionDot(QWidget):
    def __init__(self,parent):
        super().__init__(parent);self.setFixedSize(5,5);self.setAttribute(Qt.WA_TransparentForMouseEvents);self.hide()
    def paintEvent(self,event):
        from PySide6.QtGui import QPainter,QColor
        from fluent_ui import visual
        p=QPainter(self);p.setRenderHint(QPainter.Antialiasing);p.setPen(Qt.NoPen)
        p.setBrush(QColor(visual.colors()['danger']));p.drawEllipse(self.rect())


class VersionLabel(QLabel):
    """Keep the update dot attached to the actual version text, not its row."""
    dot_visible=False

    def __init__(self,*args,**kwargs):
        super().__init__(*args,**kwargs);self.dot=VersionDot(self.parentWidget())

    def position_dot(self):
        if not hasattr(self,'dot'):return
        fm=self.fontMetrics();ink=fm.tightBoundingRect(self.text())
        y=round((self.height()-fm.height())/2+fm.ascent()+ink.top())-3
        self.dot.move(self.mapTo(self.parentWidget(),QPoint(fm.horizontalAdvance(self.text())+2,y)))
        self.dot.setVisible(self.dot_visible and self.isVisible());self.dot.raise_()

    def set_update_available(self,available):
        self.dot_visible=bool(available);self.position_dot();self.update()

    def sizeHint(self):
        return super().sizeHint()

    def paintEvent(self,event):
        super().paintEvent(event)
        self.position_dot()

    def resizeEvent(self,event):super().resizeEvent(event);self.position_dot()
    def moveEvent(self,event):super().moveEvent(event);self.position_dot()
    def showEvent(self,event):super().showEvent(event);self.position_dot()
    def hideEvent(self,event):super().hideEvent(event);self.dot.hide()


class UpdateBadge(TransparentToolButton):
    def __init__(self,parent=None):
        super().__init__(parent);self.setIcon(Icon.UPDATE);self.setFixedSize(20,20)
        update_center().changed.connect(self.refresh)
        self.clicked.connect(self._open);self.refresh()
        from services.i18n import i18n_engine
        i18n_engine.language_changed.connect(self.refresh)
    def refresh(self,*_):
        release=update_center().release
        self.setVisible(bool(release));self.setProperty('update_available',bool(release))
        self.setToolTip(t('有可用更新')+' · v'+release['version'] if release else t('检查更新'));self.update()
    def _open(self):update_center().open(self.window())


class UpdateCheckButton(PushButton):
    def __init__(self,parent=None):
        super().__init__(parent);self.setText(t('检查更新'));self.setIcon(Icon.UPDATE);self.available=False
        from services.i18n import i18n_engine
        update_center().changed.connect(self.refresh)
        i18n_engine.language_changed.connect(self.refresh);self.refresh()
    def set_available(self,available):
        self.available=available;self.setProperty('update_available',available);self.refresh()
    def refresh(self,*_):
        center=update_center();release=center.release
        self.available=bool(release);self.setProperty('update_available',self.available)
        label='检查中…' if center.state=='checking' else '检查更新'
        if release:label='下载更新' if not release.get('manual_only') and (install_root()/MANIFEST).is_file() else '获取更新'
        self.setText(t(label))
        self.setToolTip(t('检查更新失败，可以重试。') if center.state=='error' else '')
        self.update()


class UpdateCenter(QObject):
    changed=Signal()
    check_finished = Signal(str, object, str)
    CHECK_INTERVAL = 15 * 60
    RETRY_INTERVAL = 15 * 60
    MAX_RETRY_INTERVAL = 60 * 60
    MANUAL_REUSE = 30
    CACHE_KEY = 'update_check_cache'

    def __init__(self,parent):
        super().__init__(parent);self.release=None;self.dialogs={};self.state='idle'
        self.auto_worker=None
        self.auto_service=None
        self.config = None
        self._channel = None
        self._cache = {}
        self._restored_release = False
        self._host = self._tray = None
        self._queued_notice = None
        self._last_error = ''
        self.last_check_kind = 'discover'
        self._wake_timer = QTimer(self)
        self._wake_timer.setSingleShot(True)
        self._wake_timer.timeout.connect(self._on_wake)
        self._check_timer = QTimer(self)
        self._check_timer.setSingleShot(True)
        self._check_timer.timeout.connect(self._check_if_due)
        parent.aboutToQuit.connect(self.shutdown)
        parent.installEventFilter(self)
        self._quit_deadline = None
        self._quit_timer = QTimer(self)
        self._quit_timer.setInterval(100)
        self._quit_timer.timeout.connect(self._drain_quit)

    @staticmethod
    def service():
        metadata=json.loads((install_root()/'version.json').read_text(encoding='utf-8'))
        return UpdateService(repository=metadata.get('update_repository',''),
                             asset_name=metadata.get('update_asset','NekoriEmojy_Release.zip'),
                             channel=metadata.get('channel','stable'))

    def check_on_startup(self, config):
        """Restore the saved hint and apply the saved automatic-check preference."""
        if self.config is not config:
            self.config = config
            self._channel = None
        try:
            self._select_channel(self.service())
        except (OSError, ValueError, RuntimeError):
            pass
        self._notify_available()
        self._check_if_due()

    @staticmethod
    def _source(service):
        return [service.channel, service.api_url, service.asset_name]

    def attach(self, window, tray=None):
        """Register the same feedback surfaces in the installed app and the Demo."""
        self._host, self._tray = window, tray

    def wake(self):
        # Multiple show/restore/resume notifications can arrive in one turn.
        if not self._wake_timer.isActive():
            self._wake_timer.start(0)

    def _on_wake(self):
        self._notify_available()
        self._check_if_due()

    def _select_channel(self, service):
        source = self._source(service)
        if source == self._channel:
            return
        self._channel = source
        saved = self.config.get(self.CACHE_KEY) if self.config is not None else None
        same_channel = isinstance(saved, dict) and saved.get('source') == source
        self._cache = deepcopy(saved) if same_channel else {'source': source}
        self._give_discovery_cache(service)
        safe = getattr(service, 'cached_release', None)
        self.release = safe() if callable(safe) else None
        version = self._cache.get('version')
        try:
            newer = service.channel_available and version_key(version) > version_key(current_version(service.root))
        except (TypeError, ValueError):
            newer = False
        if not newer:
            self._cache.pop('version', None)
        elif not self.release:
            # Legacy profiles persisted a hint only. Do not reconstruct a ZIP
            # URL or allow a download until its metadata has been revalidated.
            self.release = {'version': version, 'manual_only': True}
        if (saved and not same_channel) or (version and not newer):
            self._save_cache()
        self._restored_release = bool(self.release and not (self.release.get('sha256') or self.release.get('asset_unavailable')))
        self._last_error = (t('检查更新失败，可以重试。')
                            if self._time_since(self._cache.get('last_failure')) < self.MANUAL_REUSE else '')
        kind = self._cache.get('last_failure_kind')
        self.last_check_kind = kind if kind in ('discover', 'asset') else 'discover'
        self.set_check_state('available' if self.release else 'idle')

    def _give_discovery_cache(self, service):
        data = self._cache.get('discovery')
        service.discovery_cache = deepcopy(data) if isinstance(data, dict) else {}

    def _save_cache(self):
        if self.config is not None:
            try:
                self.config.set(self.CACHE_KEY, deepcopy(self._cache))
            except RuntimeError:
                # A read-only profile can still check and show updates this session.
                pass

    def _automatic_enabled(self):
        return self.config is not None and self.config.get('auto_check_updates', True)

    @staticmethod
    def _time_since(timestamp):
        now = time.time()
        if type(timestamp) in (int, float) and 0 <= timestamp <= now:
            return now - timestamp
        return math.inf

    def _static_retry_delay(self):
        data = self._cache.get('discovery')
        deadline = data.get('static_retry_at') if isinstance(data, dict) else None
        if type(deadline) in (int, float) and math.isfinite(deadline):
            return max(0, deadline - time.time())
        return 0

    def _seconds_until_due(self):
        retry_delay = self._static_retry_delay()
        failure = self._time_since(self._cache.get('last_failure'))
        if math.isfinite(failure):
            count = self._cache.get('failure_count', 1)
            count = count if type(count) is int else 1
            interval = min(self.MAX_RETRY_INTERVAL, self.RETRY_INTERVAL * 2 ** min(2, max(0, count - 1)))
            return max(retry_delay, interval - failure)
        return max(retry_delay, self.CHECK_INTERVAL - self._time_since(self._cache.get('last_success')))

    def _check_if_due(self):
        self._check_timer.stop()
        if not self._automatic_enabled() or self.auto_worker is not None or self._quit_timer.isActive():
            return
        try:
            service = self.service()
        except (OSError, ValueError, RuntimeError):
            self._check_timer.start(self.RETRY_INTERVAL * 1000)
            return
        self._select_channel(service)
        if not service.channel_available:
            return
        delay = self._seconds_until_due()
        if delay:
            self._check_timer.start(min(math.ceil(delay * 1000), 2_147_000_000))
        else:
            self.request_check(service, reuse_recent=False)

    def request_check(self, service, *, reuse_recent=True):
        """One worker for all sources of checks and one short result reuse window."""
        self._select_channel(service)
        if self.auto_worker is not None:
            return
        if self._static_retry_delay():
            self.last_check_kind = 'discover'
            self.check_finished.emit('error', self.release, t('检查更新失败，可以重试。'))
            return
        if reuse_recent:
            if self._time_since(self._cache.get('last_failure')) < self.MANUAL_REUSE and self._last_error:
                self.check_finished.emit('error', self.release, self._last_error)
                return
            if (not self._restored_release and not math.isfinite(self._time_since(self._cache.get('last_failure')))
                    and self._time_since(self._cache.get('last_success')) < self.MANUAL_REUSE):
                status = self._cache.get('last_status')
                if status in ('available', 'current', 'unpublished') and (status != 'available' or self.release):
                    self.check_finished.emit(status, self.release, '')
                    return
        from fluent_ui.components.update_dialog import UpdateWorker

        self._check_timer.stop()
        self._give_discovery_cache(service)
        service.cancel.clear()
        self.auto_service = service
        self.auto_worker = UpdateWorker.create(lambda _: service.check(), self, kind='discover')
        self.auto_worker.settled.connect(self._complete_check)
        self.set_check_state('checking')
        self.auto_worker.start()

    def _complete_check(self):
        worker, service = self.auto_worker, self.auto_service
        self.auto_worker = self.auto_service = None
        if self._source(service) != self._channel:
            self.check_finished.emit('cancelled', None, '')
            self._check_if_due()
            return
        if worker.cancelled or service.cancel.is_set():
            self.set_check_state('available' if self.release else 'idle')
            self.check_finished.emit('cancelled', None, '')
            if self._automatic_enabled() and not self._quit_timer.isActive():
                self._check_timer.start(self.RETRY_INTERVAL * 1000)
            return

        self._cache['discovery'] = deepcopy(service.discovery_cache)
        status = 'error' if worker.error is not None else service.last_check_status
        if status == 'error':
            self._cache['last_failure'] = time.time()
            count = self._cache.get('failure_count', 0)
            self._cache['failure_count'] = min(3, count + 1) if type(count) is int else 1
            self._last_error = worker.error
            self.last_check_kind = worker.failure_kind
            self._cache['last_failure_kind'] = self.last_check_kind
            if worker.failure_release:
                self.release = worker.failure_release
                self._cache['version'] = self.release['version']
                self._restored_release = False
        elif status in ('available', 'current', 'unpublished'):
            self._last_error = ''
            self.last_check_kind = 'discover'
            self._cache.pop('last_failure', None)
            self._cache.pop('last_failure_kind', None)
            self._cache.pop('failure_count', None)
            self._cache['last_success'] = time.time()
            self._cache['last_status'] = status
            self._cache['version'] = worker.result['version'] if worker.result else None
            self.release = worker.result
            self._restored_release = False
        self._save_cache()
        self.set_check_state(status)
        self.check_finished.emit(status, self.release if status == 'error' else worker.result, worker.error or '')
        self._notify_available()
        self._check_if_due()

    def _notify_available(self):
        if not self._automatic_enabled() or not self.release or self._host is None:
            return
        version = self.release['version']
        saved = self._cache.get('notices')
        if isinstance(saved, dict) and saved.get(version) in ('presented', 'tray_attempted'):
            return
        if self._queued_notice:
            queued_version, feedback, key = self._queued_notice
            if queued_version == version and key in feedback.named_tasks:
                return
            self._queued_notice = None

        host = self._host
        title = t('NekoriEmojy v{version} 已发布').format(version=version)
        message = t('查看版本说明，并选择是否更新。')
        if host.isVisible() and not host.isMinimized():
            feedback = getattr(getattr(host, 'gallery_interface', None), 'feedback_host', None)
            if feedback is None:
                return
            source = self._channel

            def presented():
                if source == self._channel:
                    self._record_notice(version, 'presented')

            key = feedback.notice(title, message, action=lambda: self.open(host),
                                  action_text=t('查看更新'), on_presented=presented)
            if self._cache.get('notices', {}).get(version) != 'presented':
                self._queued_notice = (version, feedback, key)
        else:
            tray = self._tray
            if tray is None or not tray.isVisible() or not tray.isSystemTrayAvailable() or not tray.supportsMessages():
                return
            tray.showMessage(title, t('打开 NekoriEmojy 查看更新。'))
            # Qt does not report whether Windows actually presented a balloon.
            # Keep the normal badge, but do not proactively interrupt again.
            self._record_notice(version, 'tray_attempted')

    def _record_notice(self, version, outcome):
        saved = self._cache.get('notices')
        notices = dict(saved) if isinstance(saved, dict) else {}
        if version not in notices:
            notices[version] = outcome
            self._cache['notices'] = notices
            self._save_cache()
        if self._queued_notice and self._queued_notice[0] == version:
            self._queued_notice = None

    def _running_workers(self):
        pairs = [(self.auto_worker, self.auto_service)]
        pairs.extend((dialog.worker, dialog.service) for dialog in self.dialogs.values())
        return [(worker, service) for worker, service in pairs if worker is not None]  # retained through queued join + result handoff

    def cancel_running_workers(self):
        running = self._running_workers()
        for worker, service in running:
            service.cancel.set()
        return bool(running)

    def eventFilter(self, obj, event):
        if obj is self._host and event.type() in (QEvent.Show, QEvent.WindowStateChange):
            self.wake()
        if event.type() == QEvent.Quit and self.cancel_running_workers():
            event.ignore()
            if getattr(event, 'update_handoff', False):
                event.update_workers_draining = True
            else:
                self._quit_deadline = time.monotonic() + 30
                self._quit_timer.start()
            return True
        return super().eventFilter(obj, event)

    def _drain_quit(self):
        if not self._running_workers():
            self._quit_timer.stop()
            QApplication.instance().quit()
        elif time.monotonic() >= self._quit_deadline:
            self._quit_timer.stop()
            self._check_if_due()
            for dialog in self.dialogs.values():
                dialog.status.setText(t('后台任务尚未安全结束，请稍后重试更新。'))
                dialog.show()

    def shutdown(self):
        self._wake_timer.stop()
        self._check_timer.stop()
        self._quit_timer.stop()
        if self.auto_service is not None:
            self.auto_service.cancel.set()

    def set_release(self,release):
        self.release = release
        self._restored_release = False
        self.set_check_state('available' if release else 'current')

    def set_check_state(self,state):
        self.state=state
        self.changed.emit()

    def open(self,owner):
        from fluent_ui.components.update_dialog import UpdateDialog
        owner=owner.window()
        if owner not in self.dialogs:
            service=self.service()
            dialog=UpdateDialog(owner,service,center=self)
            self.dialogs[owner]=dialog
            dialog.destroyed.connect(lambda *_: self.dialogs.pop(owner, None))
        dialog=self.dialogs[owner]
        if dialog.installing or dialog.worker is not None or dialog.prepared:
            dialog.show();dialog.raise_();dialog.activateWindow()
        elif self.release and not self._restored_release and self.state != 'checking':
            dialog._checked(self.release);dialog.show();dialog.raise_();dialog.activateWindow()
        else:
            dialog.open_manual()
        return dialog


def update_center():
    app=QApplication.instance()
    if not hasattr(app,'_nekori_update_center'):app._nekori_update_center=UpdateCenter(app)
    return app._nekori_update_center
