"""One process-local source operation; an event, never a timed input lock."""
from PySide6.QtCore import QObject,Signal,QCoreApplication
from shiboken6 import isValid


class DragActivity(QObject):
    idle=Signal()
    def __init__(self,parent=None):
        super().__init__(parent)
        self.operation=None
        self._delivery=None
        self.generation=0

    @property
    def busy(self):
        return self.operation is not None or self._delivery is not None

    def begin(self,operation):
        if self.busy:return False
        self.operation=operation
        self.generation+=1
        return True

    def begin_delivery(self,request):
        # Native clipboard publication and SendInput can reenter the Qt
        # event loop. Do not let a new native drag start inside either.
        if self.busy:return False
        self._delivery=request
        return True

    def end_delivery(self,request):
        if self._delivery is request:
            self._delivery=None
            self.idle.emit()
    def end(self,operation):
        if self.operation is operation:
            self.operation=None;self.idle.emit()


_activity=None
def drag_activity():
    global _activity
    if _activity is None or not isValid(_activity):_activity=DragActivity(QCoreApplication.instance())
    return _activity
