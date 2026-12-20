"""One reversible handoff between library-bound views and their working data."""
from contextlib import contextmanager, nullcontext
from pathlib import Path
from threading import Event
from PySide6.QtCore import QEventLoop, QThread, QTimer
from PySide6.QtWidgets import QApplication


def busy_reason(window):
    from PySide6.QtWidgets import QApplication
    from fluent_ui.components.update_dialog import active_tasks
    from services.drag_activity import drag_activity
    if getattr(window, '_library_switching', False):
        return '正在加载…'
    storage=window.storage
    imports=getattr(storage,'desktop_imports',None)
    ocr=getattr(storage,'ocr',None)
    backup=getattr(storage,'backup_service',None)
    if (QApplication.activeModalWidget() is not None or drag_activity().operation is not None or active_tasks()
        or getattr(getattr(window,'gallery_interface',None),'_delete_worker',None) is not None
        or getattr(getattr(window, 'send_target_service', None), 'busy', False)
        or getattr(getattr(storage, 'interactive_writes', None), 'busy', False)
        or (imports and (imports.busy))
        or (ocr and (ocr.busy or ocr.installing)) or (backup and backup.pending)
        or getattr(storage,'_sync_index_building',False)):
        return '请等待当前任务完成后再切换表情库。'
    return ''


def same_library(storage, directory):
    current = storage.index.root
    target = Path(directory).expanduser().resolve()
    return current == target or (target.exists() and current.samefile(target))


def _bind(window, bundle, page):
    storage, gallery, quick, settings = bundle
    window.storage = storage
    window.gallery_interface = gallery
    window.quick_panel = quick
    window.settings_window = settings
    window.setting_interface = settings.center
    window.config.backup_service = gallery.backups
    window._window_import_receiver.gallery = gallery
    window.stacked_widget.setCurrentWidget(page)


def _cleanup(action):
    """Retirement errors belong to the retired objects, not the saved config."""
    import logging
    try:
        action()
    except Exception:
        logging.getLogger(__name__).exception('Library cleanup failed in %s', action)


def _read_fences(views):
    # Each view owns its list of serial executors. A FIFO fence also covers
    # superseded reads whose results are no longer the view's current Future.
    return [executor.submit(lambda: None)
            for view in views for executor in view.library_read_executors()]


def _dispose(storage, widgets, *, reads_drained=False):
    readers = [view for view in widgets if hasattr(view, 'library_read_executors')]
    if not reads_drained:
        # A rejected candidate may already have submitted reads in its constructor.
        # Close admission before pumping Qt, just as we do for a committed switch.
        storage._library_switching = True
        fences = _read_fences(readers)
        _nap_until(lambda: all(future.done() for future in fences))
    for view in readers:
        _cleanup(getattr(view, 'shutdown', None) or view.stop_location_reads)
    if hasattr(storage, 'availability'):
        _cleanup(storage.availability.stop)
    animation = getattr(storage, 'animation_backfill', None)
    if animation is not None:
        _cleanup(animation.stop)
    for name, method in (('desktop_imports', 'shutdown'), ('ocr', 'close'),
                         ('backup_service', 'shutdown')):
        service = getattr(storage, name, None)
        if service is not None:
            _cleanup(getattr(service, method))
            _cleanup(service.deleteLater)
    for widget in widgets:
        _cleanup(widget.hide)
        _cleanup(widget.deleteLater)


def _prepare_views(window, storage):
    from PySide6.QtWidgets import QApplication, QWidget
    from fluent_ui.views.gallery_view import GalleryInterface
    from fluent_ui.components.quick_panel import QuickPanel
    from fluent_ui.window_shell import SettingsWindow

    # Constructors are synchronous. Include partially constructed Qt windows
    # in cleanup if a constructor raises before returning its Python wrapper.
    existing = set(QApplication.topLevelWidgets()) | set(window.children())
    try:
        gallery = GalleryInterface(storage, window.clipboard, window.config, window,
                                   send_target_service=window.send_target_service,
                                   defer_background=True)
        quick = QuickPanel(storage, window.clipboard, window.config,
                           send_target_service=window.send_target_service,
                           representative_source=gallery)
        settings = SettingsWindow(window.config, storage, window)
        quick.feedback_owner = gallery.feedback_host
        return storage, gallery, quick, settings
    except Exception:
        created = set(QApplication.topLevelWidgets()) | set(window.children())
        _dispose(storage, [obj for obj in created - existing if isinstance(obj, QWidget)])
        raise


def _connect_views(window, gallery, settings, *, connect):
    for signal, receiver in (
        (gallery.hide_after_paste_requested, window._hide_after_paste),
        (gallery.setting_requested, window.show_settings),
        (gallery.exchange_requested, window.show_exchange),
        (gallery.similarity_requested, window.show_similarity),
        (gallery.qq_requested, window.show_qq_scan),
        (gallery.tg_requested, window.show_tg_sticker),
        (gallery.about_requested, window.show_about),
        (settings.center.settings_changed, window.on_settings_changed),
        (window.destroyed, settings.deleteLater),
    ):
        (signal.connect if connect else signal.disconnect)(receiver)


def _restore_config_file(path, original):
    from tempfile import NamedTemporaryFile
    import os

    if original is None:
        path.unlink(missing_ok=True)
        return
    with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        stream.write(original)
    try:
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _nap_until(ready):
    if ready():
        return
    loop=QEventLoop()
    timer=QTimer(loop)
    timer.setInterval(20)
    def check():
        if ready():
            loop.quit()
    timer.timeout.connect(check)
    timer.start()
    loop.exec()
    timer.stop()
    if not ready():
        raise RuntimeError('Library switch interrupted by application exit')


def _hold_timer(timers, timer):
    if timer is not None and timer.isActive():
        timers.append((timer,timer.remainingTime()))
        timer.stop()


@contextmanager
def _admission(window, bundle):
    "Stop new user, timer and retry work while already accepted work drains."
    old,gallery,quick,settings=bundle
    app=QApplication.instance()
    timers=[]
    widgets=[widget for widget in (window,quick,settings,
                getattr(window,'qq_window',None),getattr(window,'tg_window',None),
                getattr(window,'_similarity_window',None)) if widget is not None]
    enabled=[(widget,widget.isEnabled()) for widget in widgets]
    window._library_switching=True
    app._library_switch_owner=window
    old._library_switching=True
    old.availability.pause_admission()
    animation=getattr(old,'animation_backfill',None)
    if animation is not None:animation.pause_admission()
    try:
        for timer in (getattr(gallery,'_search_timer',None),getattr(gallery,'_ocr_refresh_timer',None),
                      getattr(quick,'search_timer',None),getattr(quick,'_ocr_search_timer',None),
                      getattr(getattr(old,'backup_service',None),'timer',None)):
            _hold_timer(timers,timer)
        for widget in widgets:widget.setEnabled(False)
        fences = _read_fences((gallery, quick))
        _nap_until(lambda:all(future.done() for future in fences)
                   and not old.availability.scan_in_flight
                   and (animation is None or animation.task is None))
        yield
    finally:
        resumed=window.storage is old
        window._library_switching=False
        app._library_switch_owner=None
        # Retiring surfaces remain closed to new work until dispose; candidate
        # callbacks carry the candidate Storage object, never the retired one.
        for widget,was_enabled in enabled:
            if resumed or widget is window:widget.setEnabled(was_enabled)
        if resumed:
            old._library_switching=False
            old.availability.resume_admission()
            if animation is not None:animation.resume_admission()
            for timer,remaining in timers:
                if timer.isSingleShot():timer.start(max(0,remaining))
                else:timer.start()
            gallery.resume_library_reads()
            quick.resume_library_reads()
        if getattr(window,'_quit_after_switch',False):
            window._quit_after_switch=False
            QTimer.singleShot(0,app.quit)


class _CandidateLibrary(QThread):
    "Worker retains the original prepare/rollback context through GUI commit."
    def __init__(self, directory, mode, config, clear_markers):
        app=QApplication.instance()
        super().__init__(app)
        self.gui_thread=app.thread()
        self.directory,self.mode,self.config=directory,mode,config
        self.clear_markers=clear_markers
        self.ready=False
        self.storage=None
        self.error=None
        self.abort=None
        self.applied=Event()

    def run(self):
        from services.library_setup import prepare_library
        try:
            with prepare_library(self.directory,self.mode,self.config,fill_icons=False) as storage:
                markers=storage.index.connect(search=False) if self.clear_markers else nullcontext()
                with markers as db:
                    if db is not None:db.execute('DELETE FROM resource_unseen')
                    for signal_owner in (storage.availability,storage._recent_events,storage._unseen_events):
                        signal_owner.moveToThread(self.gui_thread)
                    self.storage=storage
                    self.ready=True
                    self.applied.wait()
                    if self.abort is not None:raise self.abort
        except Exception as error:
            self.error=error


@contextmanager
def _prepare_candidate(directory, mode, config, clear_markers):
    worker=_CandidateLibrary(directory,mode,config,clear_markers)
    worker.start()
    try:
        _nap_until(lambda:worker.ready or worker.wait(0))
        if worker.error is not None:raise worker.error
        try:
            yield worker.storage
        except Exception as error:
            worker.abort=error
            raise
    finally:
        worker.applied.set()
        _nap_until(lambda:worker.wait(0))
        worker.deleteLater()
    if worker.error is not None:raise worker.error


def switch_library(window, directory, mode, values, *, clear_markers=False):
    "Drain the old library, prepare the candidate and commit on the GUI."
    reason = busy_reason(window)
    if reason:
        raise RuntimeError(reason)
    config = window.config
    original = dict(config.config)
    path = Path(config.config_path)
    try:
        disk = path.read_bytes()
    except FileNotFoundError:
        disk = None
    old = (window.storage, window.gallery_interface, window.quick_panel, window.settings_window)
    old_page = window.stacked_widget.currentWidget()
    values = dict(values, library_view_states=old[1].library_view_states())

    with _admission(window,old):
        candidate=None
        saved=False
        try:
            with _prepare_candidate(directory,mode,config,clear_markers) as storage:
                candidate=_prepare_views(window,storage)
                _,gallery,quick,settings=candidate
                _connect_views(window,gallery,settings,connect=True)
                config._save_config(values)
                saved=True
                config.config.update(values)
                window.stacked_widget.addWidget(gallery)
                _bind(window,candidate,gallery if old_page is old[1] else old_page)
        except Exception:
            try:
                if candidate is not None:
                    if window.storage is not old[0]:
                        _bind(window,old,old_page)
                    window.stacked_widget.removeWidget(candidate[1])
                    _dispose(candidate[0],candidate[1:])
            finally:
                config.config.clear()
                config.config.update(original)
                if saved:_restore_config_file(path,disk)
            raise
        # The old center can finish Save, but only the current center dispatches.
        _cleanup(lambda: _connect_views(window, old[1], old[3], connect=False))
    return old

def retire_library(window, old):
    """Release the previous bundle after the committed settings are delivered."""
    gallery = window.gallery_interface
    settings = window.settings_window
    was_visible = old[3].isVisible()
    gallery._defer_background = False
    _cleanup(lambda: window.stacked_widget.removeWidget(old[1]))
    _dispose(old[0], old[1:], reads_drained=True)
    window._tray_hidden_windows = []
    for name in ('qq_window', 'tg_window', '_similarity_window'):
        widget = getattr(window, name, None)
        if widget is not None:
            _cleanup(widget.hide)
            _cleanup(widget.deleteLater)
        setattr(window, name, None)
    window.qq_scan_interface = window.tg_sticker_interface = None

    errors = []
    for title, start in (
        ('文字识别恢复失败', gallery.ocr.start),
        ('备份服务启动失败', gallery.backups.start),
        ('动画属性补录启动失败', gallery.renderer.loader.animation_backfill.start),
    ):
        try:
            start()
        except Exception as error:
            import logging
            logging.getLogger(__name__).exception('%s', title)
            errors.append((title, str(error) or type(error).__name__))
    if was_visible:
        _cleanup(settings.present)
    return errors
