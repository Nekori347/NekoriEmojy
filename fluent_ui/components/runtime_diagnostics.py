"""Passive application evidence, using the existing T-07 storage and export."""
from importlib.metadata import version, PackageNotFoundError
import platform
import time
import weakref
from pathlib import Path

from PySide6.QtCore import QObject, QEvent, QTimer, Qt
from PySide6.QtWidgets import QApplication, QWidget
import PySide6
from services import crash_evidence as evidence


_WINDOW_PHASES = {
    QEvent.Show: 'window_show',
    QEvent.Hide: 'window_hide',
    QEvent.WindowStateChange: 'window_state',
}
_WINDOW_EVENTS = frozenset(_WINDOW_PHASES) | {
    QEvent.WinIdChange, QEvent.ScreenChangeInternal, QEvent.DevicePixelRatioChange,
    QEvent.DynamicPropertyChange, QEvent.ThemeChange,
}


class DiagnosticApplication(QApplication):
    def event(self, event):
        if event.type() == QEvent.Quit:
            switch_owner = getattr(self, "_library_switch_owner", None)
            if switch_owner is not None:
                switch_owner._quit_after_switch = True
                event.ignore()
                return True
            current = getattr(self, 'send_target_service', None)
            defer = current is not None and current.defer_quit()
            for queue in tuple(getattr(self, '_active_import_queues', ())):
                defer = queue.defer_quit() or defer
            if defer:
                event.ignore()
                return True
        return super().event(event)


def environment():
    try:frameless = version('PySideSix-Frameless-Window')
    except PackageNotFoundError:frameless = 'unknown'
    build='packaged' if getattr(__import__('sys'),'frozen',False) else 'source'
    # Source checkout identity, without spawning Git or inspecting user data.
    root=Path(__file__).resolve().parents[2]
    try:
        git=root/'.git';head=(git/'HEAD').read_text(encoding='ascii').strip()
        commit=(git/head[5:]).read_text(encoding='ascii').strip() if head.startswith('ref: refs/heads/') else head
        if len(commit)==40 and all(c in '0123456789abcdef' for c in commit):build=commit[:12]
    except (OSError,UnicodeError):pass
    return dict(version=evidence._version(),build=build,python=platform.python_version(),
                windows_release=platform.release(),windows_build=platform.version(),
                pyside6=PySide6.__version__,qframelesswindow=frameless)


class RuntimeDiagnostics(QObject):
    def __init__(self, app, window):
        super().__init__(app)
        self.app, self.main = app, window
        self.environments = {}
        self.pending_environment = weakref.WeakSet()
        evidence.set_environment(environment())
        evidence.breadcrumb('startup')
        evidence.persist_context('startup')
        app.installEventFilter(self)
        app.aboutToQuit.connect(self.shutdown)
        self.maintenance_timer = QTimer(self)
        self.maintenance_timer.setTimerType(Qt.PreciseTimer)
        self.maintenance_timer.setInterval(86400000)
        self.maintenance_timer.timeout.connect(evidence.maintenance)
        self.maintenance_timer.start()
        self.note_environment(window)
        self.heartbeat = QTimer(self)
        self.heartbeat.setInterval(3000)
        self.heartbeat.timeout.connect(self._heartbeat)
        self.watch = None
        QTimer.singleShot(0, self, self._start_heartbeat)

    def _start_heartbeat(self):
        if self.maintenance_timer.isActive():
            self.watch = evidence.start_gui_watch()
            if self.watch is not None:
                self.heartbeat.start()

    def _heartbeat(self):
        if self.watch.stopped.is_set():
            self.heartbeat.stop()
        else:
            self.watch.last = time.monotonic()

    def role(self, window):
        if window is self.main:return 'main'
        name=type(window).__name__.lower()
        if 'setting' in name:return 'settings'
        if 'quick' in name:return 'quick'
        if 'qq' in name:return 'qq_tool'
        return 'tool'

    def note_environment(self, window):
        role=self.role(window)
        value=dict(material=window.property('nativeMaterial') or 'qt',
                   dpi=round(window.logicalDpiX(),2),scale=round(window.devicePixelRatioF(),3),
                   state=window.windowState().value,window_type=window.windowType().value)
        if self.environments.get(role)!=value:
            self.environments[role]=value
            evidence.set_environment(dict(windows=dict(self.environments)))
            evidence.breadcrumb('window_environment',role=role)
            evidence.persist_context('environment')

    def eventFilter(self, watched, event):
        kind=event.type()
        if kind not in _WINDOW_EVENTS:return False
        if not isinstance(watched,QWidget) or not watched.isWindow():return False
        # Exclude hover previews, tooltips and menus; these are not tools whose
        # lifecycle helps diagnose the host. Never capture their text.
        if watched is not self.main and self.role(watched)=='tool':return False
        if kind==QEvent.DynamicPropertyChange and bytes(event.propertyName())!=b'nativeMaterial':return False
        code=_WINDOW_PHASES.get(kind)
        if code is not None:
            evidence.breadcrumb(code,role=self.role(watched),state=watched.windowState().value)
        if kind!=QEvent.Hide and watched not in self.pending_environment:
            self.pending_environment.add(watched)
            reference=weakref.ref(watched)
            def sample():
                window=reference()
                if window is None:return
                self.pending_environment.discard(window)
                try:self.note_environment(window)
                except RuntimeError:pass  # The tool may have been destroyed before delivery.
            QTimer.singleShot(0,self,sample)
        return False

    def shutdown(self):
        self.heartbeat.stop()
        evidence.stop_gui_watch()
        self.maintenance_timer.stop()
        evidence.breadcrumb('shutdown')
        evidence.persist_context('shutdown')
        self.app.removeEventFilter(self)


def install_runtime_diagnostics(app, window):
    if not hasattr(app,'runtime_diagnostics'):
        app.runtime_diagnostics=RuntimeDiagnostics(app,window)
    return app.runtime_diagnostics
