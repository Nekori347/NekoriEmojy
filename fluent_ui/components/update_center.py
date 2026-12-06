"""Update state and scheduling shared by Settings, About and the wordmark."""
import json
import math
import time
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
        self.setToolTip(t('更新失败，请重试或打开发布页') if center.state=='error' else '')
        self.update()


class UpdateCenter(QObject):
    changed=Signal()
    check_finished = Signal(str, object, str)
    CHECK_INTERVAL = 24 * 60 * 60
    RETRY_INTERVAL = 60 * 60
    CACHE_KEY = 'update_check_cache'

    def __init__(self,parent):
        super().__init__(parent);self.release=None;self.dialogs={};self.state='idle'
        self.auto_worker=None
        self.auto_service=None
        self.config = None
        self._channel = None
        self._cache = {}
        self._restored_release = False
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
        self.config = config
        self._check_if_due()

    @staticmethod
    def _source(service):
        return [service.channel, service.api_url, service.asset_name]

    def _select_channel(self, service):
        source = self._source(service)
        if source == self._channel:
            return
        self._channel = source
        saved = self.config.get(self.CACHE_KEY) if self.config is not None else None
        same_channel = isinstance(saved, dict) and saved.get('source') == source
        self._cache = dict(saved) if same_channel else {'source': source}
        version = self._cache.get('version')
        try:
            newer = service.channel_available and version_key(version) > version_key(current_version(service.root))
        except (TypeError, ValueError):
            newer = False
        if (saved and not same_channel) or (version and not newer):
            self._cache.pop('version', None)
            self._save_cache()
        self.release = {'version': version, 'manual_only': True} if newer else None
        self._restored_release = bool(self.release)
        self.set_check_state('available' if self.release else 'idle')

    def _save_cache(self):
        if self.config is not None:
            try:
                self.config.set(self.CACHE_KEY, dict(self._cache))
            except RuntimeError:
                # A read-only profile can still check and show updates this session.
                pass

    def _automatic_enabled(self):
        return self.config is not None and self.config.get('auto_check_updates', True)

    def _seconds_until_due(self):
        now = time.time()
        for field, interval in (('last_failure', self.RETRY_INTERVAL), ('last_success', self.CHECK_INTERVAL)):
            timestamp = self._cache.get(field)
            if type(timestamp) in (int, float) and 0 <= timestamp <= now:
                return max(0, timestamp + interval - now)
        return 0

    def _check_if_due(self):
        self._check_timer.stop()
        try:
            service = self.service()
        except (OSError, ValueError, RuntimeError):
            if self._automatic_enabled():
                self._check_timer.start(self.RETRY_INTERVAL * 1000)
            return
        self._select_channel(service)
        if (not service.channel_available or not self._automatic_enabled()
                or self.auto_worker is not None or self._quit_timer.isActive()):
            return
        delay = self._seconds_until_due()
        if delay:
            self._check_timer.start(math.ceil(delay * 1000))
        else:
            self.request_check(service)

    def request_check(self, service):
        """A manual request joins a pending check or starts one immediately."""
        self._select_channel(service)
        if self.auto_worker is not None:
            return
        from fluent_ui.components.update_dialog import UpdateWorker

        self._check_timer.stop()
        service.cancel.clear()
        self.auto_service = service
        self.auto_worker = UpdateWorker(lambda _: service.check(), self)
        self.auto_worker.finished.connect(self._complete_check)
        self.set_check_state('checking')
        self.auto_worker.start()

    def _complete_check(self):
        worker, service = self.auto_worker, self.auto_service
        self.auto_worker = self.auto_service = None
        worker.deleteLater()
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

        status = 'error' if worker.error is not None else service.last_check_status
        if status == 'error':
            self._cache['last_failure'] = time.time()
        elif status in ('available', 'current', 'unpublished'):
            self._cache.pop('last_failure', None)
            self._cache['last_success'] = time.time()
            self._cache['version'] = worker.result['version'] if worker.result else None
            self.release = worker.result
            self._restored_release = False
        self._save_cache()
        self.set_check_state(status)
        self.check_finished.emit(status, worker.result, worker.error or '')
        self._check_if_due()

    def _running_workers(self):
        pairs = [(self.auto_worker, self.auto_service)]
        pairs.extend((dialog.worker, dialog.service) for dialog in self.dialogs.values())
        return [(worker, service) for worker, service in pairs if worker is not None and worker.isRunning()]

    def cancel_running_workers(self):
        running = self._running_workers()
        for worker, service in running:
            service.cancel.set()
        return bool(running)

    def eventFilter(self, obj, event):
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
