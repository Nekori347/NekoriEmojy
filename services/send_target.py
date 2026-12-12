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
    CANCELLED = 'CANCELLED'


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

    def input_focus(self, hwnd):
        """Identify the receiving window, without assuming a native Edit control."""
        info = GUITHREADINFO()
        info.cbSize = ctypes.sizeof(info)
        if (not self.native.GetGUIThreadInfo(0, ctypes.byref(info))
                or not info.hwndFocus or info.hwndActive != hwnd
                or info.hwndMenuOwner or info.hwndMoveSize):
            return None
        focus = info.hwndFocus
        # Hosted controls need not have the host's PID. They must belong to
        # its actual window tree. Also accept an owned same-process popup.
        root = self.native.GetAncestor(focus, 2)
        pid = self.process_id(focus)
        if not pid or pid == os.getpid():
            return None
        if root != hwnd:
            if (not root or pid != self.process_id(hwnd)
                    or self.native.GetAncestor(root, 3) != hwnd):
                return None
        return int(focus), pid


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
    copied: bool = False
    focus: tuple | None = None
    restore_from: int | None = None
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
        self._target_focus = None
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

    def _input_focus(self, hwnd):
        probe = getattr(type(self.api), 'input_focus', None)
        if probe is not None:
            return probe(self.api, hwnd)
        ready = getattr(type(self.api), 'keyboard_ready', None)
        if ready is None or ready(self.api, hwnd):
            return hwnd, self.api.process_id(hwnd)
        return None

    def _forget(self):
        self.last_external_hwnd = self._target_pid = self._target_focus = None

    def _own(self, hwnd):
        return bool(hwnd and self.api.is_window(hwnd) and self.api.process_id(hwnd) == os.getpid())

    def remember(self, hwnd):
        if not self.valid(hwnd):
            return False
        pid = self.api.process_id(hwnd)
        focus = self._input_focus(hwnd) if hwnd == self.api.foreground() else None
        if not self.valid(hwnd, pid):
            return False
        # A foreground thread can briefly lose its focus child during activation.
        # Keep a known child only for the very same window and process.
        if not focus and (hwnd, pid) == (self.last_external_hwnd, self._target_pid):
            focus = self._target_focus
        self.last_external_hwnd, self._target_pid, self._target_focus = int(hwnd), pid, focus
        return True

    def capture_foreground(self):
        return self.remember(self.api.foreground())

    def capture_before_activation(self):
        """WM_MOUSEACTIVATE runs before Qt takes the foreground from the other app."""
        try:
            hwnd = self.api.foreground()
            if self._own(hwnd):
                return  # Moving between our own surfaces preserves the same interaction.
            if self.remember(hwnd) and self.api.foreground() == hwnd:
                return
        except (OSError, RuntimeError):
            pass
        self._forget()

    def capture_before_edit(self):
        # Editing deliberately takes activation from the external application.
        # A failed capture here must not fall back to an earlier interaction.
        self._forget()
        try:
            hwnd = self.api.foreground()
            if self.remember(hwnd) and self._target_focus and self.api.foreground() == hwnd:
                return True
        except (OSError, RuntimeError):
            pass
        self._forget()
        return False

    def _bind_target(self, request):
        hwnd = self.api.foreground()
        if self._own(hwnd):
            request.restore_from = hwnd
        elif not self.remember(hwnd):
            self._forget()
            return
        # A valid external window is already bound. Its focus may settle after
        # image preparation; _attempt may wait but cannot follow another window.
        request.hwnd, request.pid = self.last_external_hwnd, self._target_pid
        request.focus = self._target_focus

    def send(self,path,clipboard,storage,completed,recent_limit=30):
        # Freeze the intended external window before file conversion can yield.
        if self._closed:
            completed(SendResult.COPY_FAILED)
            return None
        request = _SendRequest(uuid.uuid4().hex, path, clipboard, storage, completed,
                               recent_limit, None, None, time.perf_counter())
        try:
            self._bind_target(request)
        except (OSError, RuntimeError):
            self._forget()
        if isinstance(getattr(storage, 'library_root', None), (str, os.PathLike)):
            request.backup_pressure = storage.index.backup_activity
            request.backup_pressure.operation(request.identity,'正在发送表情',True)
        self._queue.append(request)
        try:
            if callable(getattr(type(clipboard), 'delivery_revision', None)):
                request.preparation_ticket = clipboard.delivery_revision()
        except (OSError, RuntimeError):
            self._queue.pop()
            self._finish(request, SendResult.COPY_FAILED, 'clipboard_failed')
            return request.identity
        if self._active is None:self._start_next()
        return request.identity

    def _start_next(self):
        if self._closed or self._active is not None or not self._queue:return
        if self._drag_activity.operation is not None:return
        request=self._active=self._queue.popleft()
        try:
            prepare=getattr(type(request.clipboard),'prepare_image_async',None)
            if callable(prepare):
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
                    self._finish(request,SendResult.CANCELLED,'clipboard_changed');return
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
        # Advance only requests waiting on our own publication, never a user's edit.
        for queued in self._queue:
            if queued.clipboard is request.clipboard and queued.preparation_ticket == request.preparation_ticket:
                queued.preparation_ticket = request.clipboard_ticket
        self._attempt(request)

    @staticmethod
    def _still_owned(request):
        ticket = request.clipboard_ticket
        if ticket is None:
            return True
        matches = getattr(type(request.clipboard), 'delivery_matches', None)
        return (matches(request.clipboard, ticket) if matches else
                request.clipboard.delivery_revision() == ticket)

    def _attempt(self, request, remaining=150):
        if request.done or self._closed:
            return

        def fallback(reason):
            self._finish(request, SendResult.COPIED_ONLY, reason)

        try:
            if not self._still_owned(request):
                return fallback('clipboard_changed')
            if not self.valid(request.hwnd, request.pid):
                if (self.last_external_hwnd, self._target_pid) == (request.hwnd, request.pid):
                    self._forget()
                return fallback('target_changed' if request.activation_attempted else 'no_target')
            current = self.api.foreground()
            if current == request.hwnd:
                # Once the target is foreground, this request cannot pull it back.
                request.restore_from = None
            elif not current and request.activation_attempted and request.restore_from and remaining:
                # Windows can report no foreground briefly during SetForegroundWindow.
                self.schedule(lambda: self._attempt(request, remaining - 1))
                return
            elif not request.restore_from or current != request.restore_from or not self._own(current):
                return fallback('foreground_changed')

            modifiers = getattr(type(self.api), 'modifiers_pressed', None)
            held = bool(modifiers and modifiers(self.api))
            if current != request.hwnd and not held and not request.activation_attempted:
                request.activation_attempted = True
                if self.api.foreground() != request.restore_from or not self._own(request.restore_from):
                    return fallback('foreground_changed')
                self.api.acquire_foreground(request.hwnd)
                current = self.api.foreground()
                if current == request.hwnd:
                    request.restore_from = None
                elif current and current != request.restore_from:
                    return fallback('foreground_changed')

            focus = self._input_focus(current) if current == request.hwnd else None
            if focus:
                if request.focus and request.focus != focus:
                    return fallback('focus_changed')
                request.focus = focus
            if held or not focus:
                if remaining:
                    self.schedule(lambda: self._attempt(request, remaining - 1))
                    return
                return fallback('modifiers_held' if held else
                                'focus_unavailable' if current == request.hwnd else 'activation_timeout')

            if not self._still_owned(request):
                return fallback('clipboard_changed')
            if not self.valid(request.hwnd, request.pid) or self.api.foreground() != request.hwnd:
                return fallback('foreground_changed')
            final_focus = self._input_focus(request.hwnd)
            if not final_focus and remaining:
                self.schedule(lambda: self._attempt(request, remaining - 1))
                return
            if final_focus != request.focus:
                return fallback('focus_changed' if final_focus else 'focus_unavailable')
            if modifiers and modifiers(self.api):
                return fallback('modifiers_held')
            if not self.injector.paste():
                self._finish(request, SendResult.COPIED_ONLY, 'input_failed',
                             str(getattr(self.injector, 'last_error', '')))
                return
            from services.send_sound import completed_sound
            config = getattr(request.storage, 'config', None)
            if config is not None:
                completed_sound(config, 'send')
            self._finish(request, SendResult.SENT, 'input_submitted')
        except (OSError, RuntimeError, ValueError) as error:
            self._finish(request, SendResult.COPIED_ONLY, 'input_failed', str(error))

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
        route = 'restore' if request.activation_attempted else 'direct' if request.hwnd else 'copy'
        evidence.record_operation('send_result', route, reason, state=result.value,
                                  duration_ms=round(outcome.elapsed_ms))
        try:request.completed(result)
        except Exception:
            logging.getLogger('nekori.send').exception('Send completion receiver failed')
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
