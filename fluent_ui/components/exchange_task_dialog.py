"""Run exchange services off the GUI thread and retain workers until completion."""

from services.i18n import t
from PySide6.QtCore import QThread, Signal, QTimer, QEventLoop


class ExchangeWorker(QThread):
    progress = Signal(int, int, str)

    def __init__(self, operation, parent=None, *, cancellable=False):
        super().__init__(parent)
        self.operation = operation
        self.cancellable = cancellable
        self.result = None
        self.error = None

    def run(self):
        try:
            self.result = (self.operation(self.progress.emit, self.isInterruptionRequested)
                           if self.cancellable else self.operation(self.progress.emit))
        except Exception as exc:
            self.error = exc
            from services.export_control import ExportCancelled
            if not isinstance(exc,ExportCancelled):
                import sys
                from services.crash_evidence import record_task_failure
                record_task_failure(f'exchange:{id(self)}','exchange',exc_info=sys.exc_info())


def run_exchange_task(parent, title, operation, *, cancellable=False):
    from fluent_ui.components.feedback import feedback_for
    host = feedback_for(parent)
    if host.task_active:
        raise RuntimeError(t('已有任务正在运行'))
    worker = ExchangeWorker(operation, parent, cancellable=cancellable)
    cancel = worker.requestInterruption if cancellable else None
    host.task(t(title), cancel=cancel)
    def progress(current, total, message):
        if cancellable:
            # Keep the real phase first: the caption elides long titles and
            # otherwise hides the phase behind the fixed "export package" text.
            host.upsert_task('legacy', str(message), current=current,
                             total=total, content=t(title) + '\n' + str(message), cancel=cancel)
        else:
            host.update_task(current, total, message)
    worker.progress.connect(progress)
    loop = QEventLoop(parent)
    worker.finished.connect(loop.quit)
    QTimer.singleShot(0, worker.start)
    try:
        loop.exec()
    finally:
        worker.wait()
    error, result = worker.error, worker.result
    worker.deleteLater()
    loop.deleteLater()
    # The calling operation owns its result wording and error details. Remove
    # only this progress item, so it cannot also emit a duplicate result notice.
    host.task_active=False;host._cancel=host._action=None;host.finish_timer.stop()
    if hasattr(host,'_caption_ui'):host.remove_task('legacy')
    else:host.strip.hide();host._restore_notice()
    if error is not None:
        raise error
    return result
