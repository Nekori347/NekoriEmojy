"""Shared Windows target tracking and bounded, validated clipboard sending."""
import ctypes
import os
from ctypes import wintypes
from enum import Enum
from dataclasses import dataclass
from collections import deque
import uuid, time, logging, sqlite3
from PySide6.QtCore import QObject, QTimer, Signal, Qt


class SendResult(str, Enum):
    SENT = 'SENT'
    COPIED_ONLY = 'COPIED_ONLY'
    COPY_FAILED = 'COPY_FAILED'


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [('wVk', wintypes.WORD), ('wScan', wintypes.WORD),
                ('dwFlags', wintypes.DWORD), ('time', wintypes.DWORD),
                ('dwExtraInfo', ctypes.c_void_p)]


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [('dx', wintypes.LONG), ('dy', wintypes.LONG),
                ('mouseData', wintypes.DWORD), ('dwFlags', wintypes.DWORD),
                ('time', wintypes.DWORD), ('dwExtraInfo', ctypes.c_void_p)]


class INPUTUNION(ctypes.Union):
    _fields_ = [('ki', KEYBDINPUT), ('mi', MOUSEINPUT)]


class INPUT(ctypes.Structure):
    _fields_ = [('type', wintypes.DWORD), ('data', INPUTUNION)]


class GUITHREADINFO(ctypes.Structure):
    _fields_ = [('cbSize',wintypes.DWORD),('flags',wintypes.DWORD),
        ('hwndActive',wintypes.HWND),('hwndFocus',wintypes.HWND),
        ('hwndCapture',wintypes.HWND),('hwndMenuOwner',wintypes.HWND),
        ('hwndMoveSize',wintypes.HWND),('hwndCaret',wintypes.HWND),('rcCaret',wintypes.RECT)]


class WindowsTargetAPI:
    def __init__(self):
        self.native = ctypes.WinDLL('user32', use_last_error=True)
        self.native.GetForegroundWindow.restype = wintypes.HWND
        self.native.IsWindow.argtypes = [wintypes.HWND]
        self.native.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        self.native.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        self.native.IsIconic.argtypes = [wintypes.HWND]
        self.native.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        self.native.SetForegroundWindow.argtypes = [wintypes.HWND]
        self.native.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
        self.native.SendInput.restype = wintypes.UINT
        self.native.GetAsyncKeyState.argtypes=[ctypes.c_int]
        self.native.GetAsyncKeyState.restype=ctypes.c_short
        self.native.GetGUIThreadInfo.argtypes=[wintypes.DWORD,ctypes.POINTER(GUITHREADINFO)]
        self.native.GetAncestor.argtypes=[wintypes.HWND,wintypes.UINT]
        self.native.GetAncestor.restype=wintypes.HWND

    def foreground(self):
        return int(self.native.GetForegroundWindow() or 0)

    def is_window(self, hwnd):
        return bool(self.native.IsWindow(hwnd))

    def process_id(self, hwnd):
        pid = wintypes.DWORD()
        self.native.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        return int(pid.value)

    def class_name(self, hwnd):
        name = ctypes.create_unicode_buffer(256)
        self.native.GetClassNameW(hwnd, name, len(name))
        return name.value

    def acquire_foreground(self, hwnd):
        if self.native.IsIconic(hwnd):
            self.native.ShowWindow(hwnd, 9)  # SW_RESTORE
        return bool(self.native.SetForegroundWindow(hwnd))

    def modifiers_pressed(self):
        # Include right-hand modifiers and AltGr; never synthesize their release.
        return any(self.native.GetAsyncKeyState(key)&0x8000
                   for key in (0xA0,0xA1,0xA2,0xA3,0xA4,0xA5,0x5B,0x5C))

    def keyboard_ready(self, hwnd):
        if self.foreground()!=hwnd:return False
        info=GUITHREADINFO();info.cbSize=ctypes.sizeof(info)
        return bool(self.native.GetGUIThreadInfo(0,ctypes.byref(info)) and info.hwndFocus
                    and self.native.GetAncestor(info.hwndFocus,2)==hwnd)


class PasteInjector:
    def __init__(self, api):
        self.api = api
        self.last_error=0

    def paste(self):
        sequence = ((0x11, 0), (0x56, 0), (0x56, 2), (0x11, 2))
        inputs = (INPUT * len(sequence))()
        for index, (key, flags) in enumerate(sequence):
            inputs[index].type = 1  # INPUT_KEYBOARD
            inputs[index].data.ki = KEYBDINPUT(key, 0, flags, 0, None)
        ctypes.set_last_error(0)
        sent = self.api.native.SendInput(len(inputs), inputs, ctypes.sizeof(INPUT))
        self.last_error=ctypes.get_last_error() if sent!=len(inputs) else 0
        if 0 < sent < len(inputs):
            # Release modifiers if Windows accepted only part of the sequence.
            releases = (INPUT * 2)()
            for index, key in enumerate((0x56, 0x11)):
                releases[index].type = 1
                releases[index].data.ki = KEYBDINPUT(key, 0, 2, 0, None)
            self.api.native.SendInput(2, releases, ctypes.sizeof(INPUT))
        return sent == len(inputs)


@dataclass(frozen=True)
class SendOutcome:
    request_id: str
    result: SendResult
    reason: str
    hwnd: int | None
    pid: int | None
    elapsed_ms: float
    details: str = ''


@dataclass
class _SendRequest:
    identity: str
    path: str
    clipboard: object
    storage: object
    completed: object
    recent_limit: int
    hwnd: int | None
    pid: int | None
    started: float
    done: bool = False
    clipboard_ticket: object = None
    preparation_ticket: object = None
    observed_hwnd: int | None = None
    copied: bool = False
    prepared_async: bool = False
    activation_attempted: bool = False
    resource_id: str | None = None
    used_at: int | None = None


class _SendAvailability:
    """Capture the checked resource ID at the existing clipboard worker boundary."""
    def __init__(self, request):
        self.request = request

    def exists(self, path, *, revalidate=False):
        availability = self.request.storage.availability
        identify = getattr(type(availability), 'available_resource_id', None)
        if not callable(identify):
            return availability.exists(path, revalidate=revalidate)
        self.request.resource_id = identify(availability, path, revalidate=revalidate)
        return self.request.resource_id is not None


class SendTargetService(QObject):
    history_drained = Signal()
    SHELL_CLASSES = frozenset(('Progman', 'WorkerW', 'Shell_TrayWnd',
        'Shell_SecondaryTrayWnd', 'CabinetWClass', 'ExploreWClass', 'Windows.UI.Core.CoreWindow'))

    def __init__(self, parent=None, *, api=None, injector=None, schedule=None):
        super().__init__(parent)
        self.api = api or WindowsTargetAPI()
        self.injector = injector or PasteInjector(self.api)
        self.schedule = schedule or (lambda callback: QTimer.singleShot(10, self, callback))
        self.last_external_hwnd = None
        self._target_pid = None
        self.last_outcome = None
        from concurrent.futures import ThreadPoolExecutor
        self._history = ThreadPoolExecutor(max_workers=1, thread_name_prefix='Recent sends')
        self._history_tail = None
        self._quit_waiting = False
        self._queue=deque();self._active=None;self._closed=False
        from services.drag_activity import drag_activity
        self._drag_activity=drag_activity()
        self._drag_activity.idle.connect(self._start_next)
        self.destroyed.connect(self.cancel_requests)
        from PySide6.QtCore import QCoreApplication
        application=QCoreApplication.instance()
        if application is not None:
            application.aboutToQuit.connect(self.cancel_requests)
            self.history_drained.connect(application.quit, Qt.QueuedConnection)

    def valid(self, hwnd, expected_pid=None):
        if not hwnd or not self.api.is_window(hwnd):return False
        pid=self.api.process_id(hwnd);name=self.api.class_name(hwnd)
        return bool(pid and pid!=os.getpid() and (expected_pid is None or pid==expected_pid)
                    and name and name not in self.SHELL_CLASSES)

    def remember(self, hwnd):
        if self.valid(hwnd):
            self.last_external_hwnd=int(hwnd);self._target_pid=self.api.process_id(hwnd)
            return True
        return False

    def capture_foreground(self):return self.remember(self.api.foreground())

    def send(self,path,clipboard,storage,completed,recent_limit=30):
        # Freeze the intended external window before file conversion can yield.
        if self._closed:
            completed(SendResult.COPY_FAILED)
            return None
        observed=None
        try:observed=self.api.foreground();self.remember(observed)
        except (OSError,RuntimeError):pass
        request=_SendRequest(uuid.uuid4().hex,path,clipboard,storage,completed,recent_limit,
            self.last_external_hwnd,self._target_pid,time.perf_counter())
        request.observed_hwnd=observed
        if isinstance(getattr(storage, 'library_root', None), (str, os.PathLike)):
            request.backup_pressure = storage.index.backup_activity
            request.backup_pressure.operation(request.identity,'正在发送表情',True)
        self._queue.append(request)
        if self._active is None:self._start_next()
        return request.identity

    def _start_next(self):
        if self._closed or self._active is not None or not self._queue:return
        if self._drag_activity.operation is not None:return
        request=self._active=self._queue.popleft()
        try:
            prepare=getattr(type(request.clipboard),'prepare_image_async',None)
            if callable(prepare):
                request.prepared_async=True
                getter=getattr(type(request.clipboard),'delivery_revision',None)
                if callable(getter):request.preparation_ticket=request.clipboard.delivery_revision()
                request.clipboard.prepare_image_async(request.path,
                    lambda data,error:self._prepared(request,data,error), availability=_SendAvailability(request))
            else:
                if not _SendAvailability(request).exists(request.path,revalidate=True):
                    self._finish(request,SendResult.COPY_FAILED,'resource_missing');return
                if not request.clipboard.copy_image_to_clipboard(request.path):
                    self._finish(request,SendResult.COPY_FAILED,'clipboard_failed');return
                self._copied(request)
        except (OSError,RuntimeError,ValueError,TypeError) as error:
            self._finish(request,SendResult.COPY_FAILED,'clipboard_failed',str(error))

    def _prepared(self,request,data,error):
        from shiboken6 import isValid
        if not isValid(self) or self._closed or request.done:return
        try:
            if request.preparation_ticket is not None:
                matches=getattr(type(request.clipboard),'delivery_matches',None)
                same=request.clipboard.delivery_matches(request.preparation_ticket) if callable(matches) else request.clipboard.delivery_revision()==request.preparation_ticket
                if not same:
                    self._finish(request,SendResult.COPIED_ONLY,'clipboard_changed');return
            if data is None and not error:
                self._finish(request,SendResult.COPY_FAILED,'resource_missing');return
            if error or not request.clipboard.publish_prepared(data):
                self._finish(request,SendResult.COPY_FAILED,'clipboard_failed',error);return
            self._copied(request)
        except (OSError,RuntimeError,ValueError,TypeError) as exception:
            self._finish(request,SendResult.COPY_FAILED,'clipboard_failed',str(exception))

    def _copied(self,request):
        request.copied = True
        request.used_at = time.time_ns()
        getter=getattr(type(request.clipboard),'delivery_revision',None)
        if callable(getter):request.clipboard_ticket=request.clipboard.delivery_revision()
        try:
            if not self.valid(request.hwnd,request.pid):
                if self.last_external_hwnd==request.hwnd:self.last_external_hwnd=self._target_pid=None
                self._finish(request,SendResult.COPIED_ONLY,'no_target');return
            if request.prepared_async and self.api.foreground() not in (request.observed_hwnd,request.hwnd):
                self._finish(request,SendResult.COPIED_ONLY,'foreground_changed');return
        except (OSError,RuntimeError) as error:
            self._finish(request,SendResult.COPIED_ONLY,'activation_failed',str(error));return
        self._attempt(request)

    def _attempt(self,request,remaining=150):
        if request.done or self._closed:return
        try:
            if not self.valid(request.hwnd,request.pid):
                self._finish(request,SendResult.COPIED_ONLY,'target_changed');return
            modifiers=getattr(type(self.api),'modifiers_pressed',None)
            held=bool(modifiers(self.api)) if callable(modifiers) else False
            reason='modifiers_held' if held else 'activation_timeout'
            if not held and not request.activation_attempted:
                request.activation_attempted=True
                if self.api.foreground() != request.hwnd:
                    self.api.acquire_foreground(request.hwnd)
            focus=getattr(type(self.api),'keyboard_ready',None)
            ready=bool(focus(self.api,request.hwnd)) if callable(focus) else True
            if not held and self.api.foreground()==request.hwnd and ready:
                if not self.valid(request.hwnd,request.pid) or self.api.foreground()!=request.hwnd:
                    self._finish(request,SendResult.COPIED_ONLY,'foreground_changed');return
                ticket=request.clipboard_ticket
                if ticket is not None:
                    matches=getattr(type(request.clipboard),'delivery_matches',None)
                    same=request.clipboard.delivery_matches(ticket) if callable(matches) else request.clipboard.delivery_revision()==ticket
                    if not same:
                        self._finish(request,SendResult.COPIED_ONLY,'clipboard_changed');return
                if self.injector.paste():
                    from services.send_sound import completed_sound
                    config=getattr(request.storage,'config',None)
                    if config is not None:completed_sound(config,'send')
                    self._finish(request,SendResult.SENT,'input_submitted')
                else:
                    self._finish(request,SendResult.COPIED_ONLY,'input_failed',str(getattr(self.injector,'last_error','')))
            else:
                if not held and self.api.foreground()==request.hwnd:reason='focus_unavailable'
                if remaining:self.schedule(lambda:self._attempt(request,remaining-1))
                else:self._finish(request,SendResult.COPIED_ONLY,reason)
        except (OSError,RuntimeError,ValueError) as error:
            self._finish(request,SendResult.COPIED_ONLY,'input_failed',str(error))

    @property
    def busy(self):
        return bool(self._active or self._queue or
                    (self._history_tail is not None and not self._history_tail.done()))

    def _record_copy(self, request):
        if not request.copied:
            return
        request.copied = False
        storage, path, limit = request.storage, request.path, request.recent_limit
        resource_id, used_at = request.resource_id, request.used_at
        def persist():
            try:
                if resource_id is None:
                    storage.add_recent_image(path, limit)
                else:
                    storage.add_recent_image(path, limit, resource_id=resource_id, used_at=used_at)
            except (OSError, RuntimeError, ValueError, sqlite3.Error):
                logging.getLogger('nekori.send').exception('Recent send could not be saved')
        self._history_tail = self._history.submit(persist)

    def _finish(self,request,result,reason,details=''):
        if request.done:return
        request.done=True
        self._record_copy(request)
        pressure=getattr(request,'backup_pressure',None)
        if pressure is not None:pressure.operation(request.identity,'正在发送表情',False)
        outcome=SendOutcome(request.identity,result,reason,request.hwnd,request.pid,
            (time.perf_counter()-request.started)*1000,details)
        self.last_outcome=outcome
        from services import crash_evidence as evidence
        evidence.breadcrumb('send_result',request=outcome.request_id,result=result.value,reason=reason,hwnd=outcome.hwnd,pid=outcome.pid,elapsed_ms=round(outcome.elapsed_ms,2))
        logging.getLogger('nekori.crash_evidence').info('send_result %s',outcome)
        log=logging.getLogger('nekori.send')
        log.log(logging.INFO if result==SendResult.SENT else logging.WARNING,
            'request=%s result=%s reason=%s hwnd=%s pid=%s elapsed_ms=%.2f details=%s',
            outcome.request_id,result.value,reason,outcome.hwnd,outcome.pid,outcome.elapsed_ms,details)
        try:request.completed(result)
        except Exception:log.exception('request=%s completion receiver failed',request.identity)
        finally:
            if self._active is request:self._active=None
            if self._queue and not self._closed:QTimer.singleShot(0,self,self._start_next)

    def defer_quit(self):
        """Accept Quit after previously copied items have been recorded, without blocking Qt."""
        self.cancel_requests()
        tail = self._history_tail
        if tail is None or tail.done():
            return False
        if not self._quit_waiting:
            self._quit_waiting = True
            tail.add_done_callback(lambda _: self.history_drained.emit())
        return True

    def cancel_requests(self,*_):
        if self._closed:
            return
        self._closed=True
        for request in ([self._active] if self._active else [])+list(self._queue):
            self._record_copy(request)
            request.done=True
            pressure=getattr(request,'backup_pressure',None)
            if pressure is not None:pressure.operation(request.identity,'正在发送表情',False)
        self._queue.clear();self._active=None
        self._history.shutdown(wait=False, cancel_futures=False)
