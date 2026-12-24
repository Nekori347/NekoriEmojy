"""Shared Windows target tracking and bounded, validated clipboard sending."""
import ctypes
import os
from ctypes import wintypes
from enum import Enum
from dataclasses import dataclass
from math import ceil
from collections import deque
import uuid, time, logging, sqlite3
from PySide6.QtCore import QObject, QTimer, Signal, Qt
from services.send_trace import SendTrace, claim
from services.send_intent import SendIntent, EditTargetLease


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


@dataclass(frozen=True)
class PasteAttempt:
    key_events: int

    def __bool__(self):
        return self.key_events == 4

    @property
    def may_have_triggered(self):
        # Ctrl+V can be handled on V-down; a missing V-up or Ctrl-up cannot
        # undo an event already in the target thread's input stream.
        return self.key_events >= 2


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
            # Only release injected keys that might still be down. Cleanup is
            # never a second attempt at delivering the paste.
            keys = (0x56, 0x11) if sent == 2 else (0x11,)
            releases = (INPUT * len(keys))()
            for index, key in enumerate(keys):
                releases[index].type = 1
                releases[index].data.ki = KEYBDINPUT(key, 0, 2, 0, None)
            self.api.native.SendInput(len(releases), releases, ctypes.sizeof(INPUT))
        return PasteAttempt(sent)


@dataclass(frozen=True)
class SendOutcome:
    request_id: str
    result: SendResult
    reason: str
    hwnd: int | None
    pid: int | None
    elapsed_ms: float
    details: str = ''


@dataclass(frozen=True)
class PointerTarget:
    """External input context at a press on a nonactivating surface."""
    hwnd: int | None
    pid: int | None = None
    focus: tuple | None = None


@dataclass(frozen=True)
class _HeldPublication:
    clipboard: object
    ticket: object
    library: object
    identity: tuple | None
    until: float
    published_at: float
    reusable: bool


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
    expected_resource_id: str | None = None
    expected_library: object = None
    availability: object = None
    preparation_failure: str = ''
    enqueued_at: float = 0
    resource_binding: tuple | None = None
    intent: SendIntent | None = None
    edit_lease: EditTargetLease | None = None
    focus_deadline: float | None = None
    focus_wait_reason: str = 'activation_timeout'
    held_for_previous: bool = False
    held_payload_checked: bool = False
    payload_identity: tuple | None = None
    published_at: float | None = None
    inherited_hold_until: float = 0
    drag_generation: int | None = None
    trace: SendTrace | None = None


def _library_current(request):
    return (getattr(request.storage, '_library_switching', False) is not True
            and (request.expected_library is None
                 or getattr(request.storage, 'index', None) is request.expected_library)
            and getattr(request.storage, 'availability', None) is request.availability)


def _binding_current(request):
    watch = request.resource_binding
    return watch is None or watch[0].unchanged(watch[1])


class _SendAvailability:
    """Capture the checked resource ID at the existing clipboard worker boundary."""
    def __init__(self, request):
        self.request = request
        self.trace = request.trace

    def exists(self, path, *, revalidate=False):
        request = self.request
        if not _library_current(request):
            request.preparation_failure = 'library_changed'
            return False
        availability = request.availability
        identify = getattr(type(availability), 'available_resource_id', None)
        if not callable(identify):
            if request.expected_resource_id is not None:
                request.preparation_failure = 'resource_changed'
                return False
            return availability.exists(path, revalidate=revalidate)
        expected = request.expected_resource_id
        identify_bound = getattr(type(availability), 'available_bound_resource_id', None)
        if expected is not None and callable(identify_bound):
            resource_id = identify_bound(availability, path, expected, revalidate=revalidate)
        else:
            resource_id = identify(availability, path, revalidate=revalidate)
        if expected is not None and resource_id != expected:
            index = getattr(request.storage, 'index', None)
            lookup_bound = getattr(type(index), 'bound_resource_record', None)
            lookup = getattr(type(index), 'resource', None)
            if resource_id is not None:
                request.preparation_failure = 'resource_changed'
            elif callable(lookup_bound) or callable(lookup):
                # The same catalog record can remain after the physical leaf
                # disappears. Preserve the existing missing-file/rebind flow.
                current = (lookup_bound(index, expected, path) if callable(lookup_bound)
                           else lookup(index, path))
                if current is None or current['id'] != expected:
                    request.preparation_failure = 'resource_changed'
            return False
        if expected is None and resource_id is not None and request.resource_binding is None:
            watch = getattr(request.expected_library, 'watch_resource_binding', None)
            if callable(watch):
                binding = watch(resource_id)
                request.resource_binding = binding, binding.state
                request.expected_resource_id = resource_id
        request.resource_id = resource_id
        return resource_id is not None

    def verify_prepared(self, path, data):
        request = self.request
        if not _library_current(request):
            request.preparation_failure = 'library_changed'
            return False
        if request.expected_resource_id is not None:
            index = request.expected_library
            lookup_bound = getattr(type(index), 'bound_resource_record', None)
            lookup = getattr(type(index), 'resource', None)
            # Initial availability did the physical-file check. Re-read the
            # catalog identity and let the prepared file stamps validate the
            # actual bytes instead of running availability/missing bookkeeping
            # twice (and again after the hold).
            if callable(lookup_bound) or callable(lookup):
                current = (lookup_bound(index, request.expected_resource_id, path) if callable(lookup_bound)
                           else lookup(index, path))
                if current is None or current['id'] != request.expected_resource_id:
                    request.preparation_failure = 'resource_changed'
                    return False
            elif not self.exists(path, revalidate=True):
                return False
        if not _binding_current(request) or not data.still_current(path):
            request.preparation_failure = 'resource_changed'
            return False
        data.resource_binding = request.resource_binding
        return True


class SendTargetService(QObject):
    history_drained = Signal()
    SHELL_CLASSES = frozenset(('Progman', 'WorkerW', 'Shell_TrayWnd',
        'Shell_SecondaryTrayWnd', 'CabinetWClass', 'ExploreWClass', 'Windows.UI.Core.CoreWindow'))

    def __init__(self, parent=None, *, api=None, injector=None, schedule=None,
                 experimental_publish_hold_ms=0, monotonic=None,
                 edit_lease_seconds=60.0, focus_wait_seconds=1.5):
        super().__init__(parent)
        self.api = api or WindowsTargetAPI()
        self.injector = injector or PasteInjector(self.api)
        self.schedule = schedule or (lambda callback: QTimer.singleShot(10, self, callback))
        self.last_external_hwnd = None
        self._clock = monotonic or time.monotonic
        self._edit_lease_seconds = max(0.0, edit_lease_seconds)
        self._focus_wait_seconds = max(0.0, focus_wait_seconds)
        self._edit_generation = 0
        self._edit_lease = None
        self._claimed_edit = None
        self._target_pid = None
        self._target_focus = None
        self.last_outcome = None
        self._publish_hold_seconds = max(0, experimental_publish_hold_ms) / 1000
        self._held_publication = None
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

    def capture_pointer_target(self):
        # Do not update remembered focus: only this particular pointer
        # gesture may use the captured target, and it may never restore it.
        try:
            hwnd = self.api.foreground()
            if self.valid(hwnd):
                pid = self.api.process_id(hwnd)
                focus = self._input_focus(hwnd)
                if self.api.foreground() == hwnd and self.valid(hwnd, pid):
                    return PointerTarget(hwnd, pid, focus)
        except (OSError, RuntimeError):
            pass
        return PointerTarget(None)

    def _strict_current_target(self):
        target = self.capture_pointer_target()
        return target if target.hwnd and target.focus else PointerTarget(None)

    def capture_quick_target(self):
        """A new direct gesture retires old recovery authority at press time."""
        target = self._strict_current_target()
        if target.hwnd:
            self.retire_edit()
        return target

    def capture_quick_gesture(self, source_hwnd):
        lease = self._edit_lease
        if (lease is not None and lease.source_hwnd == source_hwnd
                and self._clock() < lease.expires_at
                and self.api.foreground() == source_hwnd):
            return lease
        return self.capture_quick_target()

    def begin_edit(self, source_hwnd):
        """Capture one explicit edit session, never the periodic history."""
        self.retire_edit()
        try:
            if not self._own(source_hwnd):
                return False
            target = self._strict_current_target()
            if not target.hwnd:
                return False
            self._edit_lease = EditTargetLease(
                self._edit_generation, source_hwnd, target,
                self._clock() + self._edit_lease_seconds)
            return True
        except (OSError, RuntimeError):
            return False

    def retire_edit(self, source_hwnd=None):
        """Revoke the edit authority, not a different surface's authority."""
        if source_hwnd is not None:
            lease = self._edit_lease or self._claimed_edit
            if lease is None or lease.source_hwnd != source_hwnd:
                return
            # Our successful foreground handoff can itself cause deactivation.
            # It is not permission for a later gesture to restore again.
            active = self._active
            if (active is not None and active.edit_lease is lease
                    and active.activation_attempted):
                try:
                    if self.api.foreground() in (None, 0, lease.target.hwnd):
                        self._edit_lease = None
                        return
                except (OSError, RuntimeError):
                    pass
        self._edit_generation += 1
        self._edit_lease = self._claimed_edit = None

    def finish_edit(self, source_hwnd):
        """Explicit end of editing; restore only the original, still-authorized target.

        Never inject and never retry here. A queued claimed send owns its own
        recovery transaction, so ending the editor cannot steal that handoff.
        """
        lease = self._claim_edit(source_hwnd)
        if lease is None:
            return False
        target = lease.target
        try:
            if (self.api.foreground() != source_hwnd or
                    not self.valid(target.hwnd, target.pid)):
                return False
            modifiers = getattr(type(self.api), 'modifiers_pressed', None)
            if modifiers and modifiers(self.api):
                return False
            self.api.acquire_foreground(target.hwnd)
            return self.api.foreground() == target.hwnd
        except (OSError, RuntimeError):
            return False
        finally:
            self.retire_edit()

    def _claim_edit(self, source_hwnd):
        lease = self._edit_lease
        if (lease is not None and source_hwnd == lease.source_hwnd
                and self._clock() < lease.expires_at
                and self._own(source_hwnd)
                and self.api.foreground() == source_hwnd):
            self._edit_lease = None
            self._claimed_edit = lease
            return lease
        return None

    def _edit_is_current(self, request):
        lease = request.edit_lease
        return (lease is None or
                (lease.generation == self._edit_generation
                 and (request.restore_from is None or
                      self._clock() < lease.expires_at)))

    def _bind_explicit_target(self, request, pointer_target, source_hwnd):
        # COPY_ONLY does not inspect the foreground or a target at all.
        if request.intent is SendIntent.COPY_ONLY:
            return
        if isinstance(pointer_target, EditTargetLease):
            if self._edit_lease is not pointer_target or self._claim_edit(source_hwnd) is not pointer_target:
                raise RuntimeError('Edit authority changed during gesture')
            request.edit_lease = pointer_target
            request.restore_from = pointer_target.source_hwnd
            pointer_target = pointer_target.target
        elif pointer_target is None:
            lease = self._claim_edit(source_hwnd)
            if lease is not None:
                request.edit_lease = lease
                request.restore_from = lease.source_hwnd
                pointer_target = lease.target
            else:
                pointer_target = self.capture_quick_target()
        # Direct pointer snapshots have already revoked old edit authority
        # at press time. Do not revoke a distinct, newer editing session here.
        # An unknown input at the gesture remains an intentional copy fallback.
        if pointer_target.hwnd and pointer_target.focus:
            request.hwnd, request.pid, request.focus = (
                pointer_target.hwnd, pointer_target.pid, pointer_target.focus)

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

    def send(self, path, clipboard, storage, completed, recent_limit=30, *,
             expected_resource_id=None, expected_library=None, pointer_target=None,
             intent=None, source_hwnd=None, expected_binding=None):
        # Freeze the intended external window before file conversion can yield.
        trace = claim() or SendTrace('service')
        if self._closed:
            trace.finish(SendResult.COPY_FAILED.value, 'service_closed')
            completed(SendResult.COPY_FAILED)
            return None
        trace.mark('admitted')
        request = _SendRequest(uuid.uuid4().hex, path, clipboard, storage, completed,
                               recent_limit, None, None, time.perf_counter(),
                               expected_resource_id=expected_resource_id,
                               expected_library=expected_library,
                               availability=getattr(storage, 'availability', None),
                               used_at=time.time_ns(), enqueued_at=time.monotonic(),
                               intent=SendIntent(intent) if intent is not None else None,
                               trace=trace)
        if request.expected_library is None and isinstance(getattr(storage, 'library_root', None), (str, os.PathLike)):
            request.expected_library = storage.index
        if not _library_current(request):
            self._finish(request, SendResult.CANCELLED, 'library_changed')
            return request.identity
        binding = getattr(type(request.expected_library), 'watch_resource_binding', None)
        if expected_binding is not None:
            # A pointer gesture already captured its generation. Reuse that
            # proof, rather than silently admitting the replacement version
            # between the release handler and this service entry.
            if (request.expected_resource_id is None or not callable(binding)
                    or expected_binding[0] is not binding(request.expected_library,
                                                          request.expected_resource_id)):
                self._finish(request, SendResult.CANCELLED, 'resource_changed')
                return request.identity
            request.resource_binding = expected_binding
            if not _binding_current(request):
                self._finish(request, SendResult.CANCELLED, 'resource_changed')
                return request.identity
        elif request.expected_resource_id is not None and callable(binding):
            watch = binding(request.expected_library, request.expected_resource_id)
            request.resource_binding = watch, watch.state
        try:
            if request.intent is not SendIntent.COPY_ONLY:
                trace.mark('target_check')
            if request.intent is not None:
                self._bind_explicit_target(request, pointer_target, source_hwnd)
            elif pointer_target is None:
                self._bind_target(request)
            else:
                request.hwnd, request.pid, request.focus = (
                    pointer_target.hwnd, pointer_target.pid, pointer_target.focus)
            if request.intent is not None or pointer_target is not None:
                target_change = self._prepublication_target_change(request)
                if target_change:
                    self._finish(request, SendResult.CANCELLED, target_change)
                    return request.identity
        except (OSError, RuntimeError):
            self._forget()
            if pointer_target is not None or request.intent is not None:
                self._finish(request, SendResult.CANCELLED, 'target_changed')
                return request.identity
        if isinstance(getattr(storage, 'library_root', None), (str, os.PathLike)):
            request.backup_pressure = storage.index.backup_activity
            request.backup_pressure.operation(request.identity,'正在发送表情',True)
        self._queue.append(request)
        request.trace.mark('queued')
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
        if self._drag_activity.busy:
            self._queue[0].trace.mark('drag_wait')
            return
        request=self._active=self._queue.popleft()
        request.trace.mark('dequeued')
        request.drag_generation = self._drag_activity.generation
        if not _library_current(request):
            self._finish(request, SendResult.CANCELLED, 'library_changed')
            return
        if not _binding_current(request):
            self._finish(request, SendResult.CANCELLED, 'resource_changed')
            return
        try:
            # A real external copy cannot become this request's verified
            # generation again. Reject an already-invalid queue head before
            # spending image decode/encode or blocking the preparation worker.
            # The same check is repeated on the worker result and at publish.
            if not self._preparation_current(request):
                self._finish(request, SendResult.CANCELLED, 'clipboard_changed')
                return
            prepare=getattr(type(request.clipboard),'prepare_image_async',None)
            if callable(prepare):
                request.trace.mark('prepare_submit')
                request.clipboard.prepare_image_async(request.path,
                    lambda data,error:self._prepared_callback(request,data,error), availability=_SendAvailability(request))
            else:
                if not _SendAvailability(request).exists(request.path,revalidate=True):
                    reason = request.preparation_failure
                    self._finish(request, SendResult.CANCELLED if reason else SendResult.COPY_FAILED,
                                 reason or 'resource_missing')
                    return
                if self._drag_interrupted(request) or not self._drag_activity.begin_delivery(request):
                    self._finish(request, SendResult.CANCELLED, 'drag_interrupted')
                    return
                request.trace.mark('publish', 'legacy_sync')
                try:
                    accepted = request.clipboard.copy_image_to_clipboard(request.path)
                    request.trace.mark('publish_done', None if accepted else 'clipboard_failed')
                finally:
                    self._drag_activity.end_delivery(request)
                if not accepted:
                    self._finish(request,SendResult.COPY_FAILED,'clipboard_failed');return
                self._copied(request)
        except (OSError,RuntimeError,ValueError,TypeError) as error:
            self._finish(request,SendResult.COPY_FAILED,'clipboard_failed',str(error))

    def _prepared_callback(self, request, data, error):
        request.trace.mark('callback', 'prepare_failed' if error else None)
        self._prepared(request, data, error)

    def _prepared(self,request,data,error):
        from shiboken6 import isValid
        if not isValid(self) or self._closed or request.done:return
        if self._drag_interrupted(request):
            self._finish(request, SendResult.CANCELLED, 'drag_interrupted')
            return
        if not _library_current(request):
            self._finish(request, SendResult.CANCELLED, 'library_changed')
            return
        if request.preparation_failure or not _binding_current(request):
            self._finish(request, SendResult.CANCELLED,
                         request.preparation_failure or 'resource_changed')
            return
        try:
            if not self._preparation_current(request):
                self._finish(request,SendResult.CANCELLED,'clipboard_changed');return
            if data is None and not error:
                self._finish(request,SendResult.COPY_FAILED,'resource_missing');return
            if not error:
                target_change = self._prepublication_target_change(request)
                if target_change:
                    self._finish(request, SendResult.CANCELLED, target_change)
                    return
            handoff = getattr(type(request.clipboard), 'handoff_successor', None)
            if not error and self._publish_hold_seconds:
                if self._respect_publish_hold(request, data):
                    return
            elif not error and handoff:
                decision, ticket = handoff(request.clipboard, data, request.enqueued_at,
                                           lambda: self._revalidate_prepared(request, data))
                if decision == 'waiting':
                    request.trace.mark('hold_wait', 'hold_previous')
                    return
                if decision == 'unconfirmed':
                    self._finish(request, SendResult.CANCELLED, 'previous_paste_unconfirmed')
                    return
                if decision == 'reuse':
                    self._copied(request, ticket)
                    return
            # The adapter repeats this generation check after assembling MIME,
            # at its write boundary. A native refusal unrelated to the user's
            # clipboard must remain a COPY_FAILED, not a false cancellation.
            if hasattr(data, 'expected_clipboard_ticket'):
                data.expected_clipboard_ticket = request.preparation_ticket
            if self._drag_interrupted(request) or not self._drag_activity.begin_delivery(request):
                self._finish(request, SendResult.CANCELLED, 'drag_interrupted')
                return
            if hasattr(data, 'prepublication_target_change'):
                data.prepublication_target_change = lambda: self._prepublication_target_change(request)
            try:
                if not error:
                    request.trace.mark('publish')
                published = not error and request.clipboard.publish_prepared(data)
                if not error:
                    request.trace.mark('publish_done', None if published else 'clipboard_failed')
            finally:
                self._drag_activity.end_delivery(request)
                if hasattr(data, 'prepublication_target_change'):
                    data.prepublication_target_change = None
            if not published:
                refusal = getattr(data, 'publication_refusal', None)
                if refusal in ('clipboard_changed', 'resource_changed', 'focus_changed',
                               'foreground_changed', 'target_changed'):
                    self._finish(request, SendResult.CANCELLED, refusal)
                    return
                if not _binding_current(request):
                    self._finish(request, SendResult.CANCELLED, 'resource_changed')
                    return
                self._finish(request,SendResult.COPY_FAILED,'clipboard_failed',error);return
            self._copied(request)
        except (OSError,RuntimeError,ValueError,TypeError) as exception:
            self._finish(request,SendResult.COPY_FAILED,'clipboard_failed',str(exception))

    def _revalidate_prepared(self, request, data):
        if request.done or self._closed:
            return
        recheck = getattr(type(request.clipboard), 'revalidate_prepared_async', None)
        if not callable(recheck):
            self._finish(request, SendResult.CANCELLED, 'resource_changed')
            return
        request.trace.mark('hold_end')
        request.trace.mark('revalidate_submit')
        recheck(request.clipboard, request.path, data,
                lambda ready, error: self._prepared_callback(request, ready, error),
                availability=_SendAvailability(request))

    def _prepublication_target_change(self, request):
        # A gesture that started without a target deliberately remains usable
        # as a manual copy. Losing a bound target is a different situation:
        # never let whether we happened to wait change what we put on clipboard.
        if not request.hwnd:
            return ''
        if not self._edit_is_current(request):
            return 'edit_lease_expired'
        if not self.valid(request.hwnd, request.pid):
            return 'target_changed'
        foreground = self.api.foreground()
        if foreground == request.hwnd:
            focus = self._input_focus(foreground)
            if focus:
                if request.focus is not None and request.focus != focus:
                    return 'focus_changed'
                request.focus = focus
            elif request.intent is SendIntent.QUICK_SEND and request.edit_lease is None:
                return 'focus_unavailable'
        elif foreground != request.restore_from or not self._own(foreground):
            return 'foreground_changed'
        return ''

    def _drag_interrupted(self, request):
        # A drag that began and ended during preparation still supersedes
        # the active gesture. Queued gestures remain FIFO after drag idle,
        # but an already-published gesture must never auto-paste late.
        return (self._drag_activity.operation is not None
                or request.drag_generation != self._drag_activity.generation)

    def _respect_publish_hold(self, request, data):
        # The immutable payload/offer cache is not a clipboard generation.
        # Reuse eligibility is measured from publication, while the distinct
        # payload protection extends from the last possible Ctrl+V.
        # Neither clock is a client acknowledgement.
        actual = getattr(data, 'publication_identity', None)
        request.payload_identity = ((request.resource_id, actual)
                                    if request.expected_library is not None
                                    and request.resource_id is not None and actual is not None
                                    else None)
        held = self._held_publication
        matches = getattr(type(request.clipboard), 'delivery_matches', None)
        if (held is not None and held.clipboard is request.clipboard and callable(matches)
                and matches(request.clipboard, held.ticket)):
            now = time.monotonic()
            same_payload = (request.payload_identity is not None
                            and request.payload_identity == held.identity
                            and request.expected_library is held.library)
            if same_payload:
                # An explicit local copy (or a gesture with no target) writes
                # a fresh offer. Do not make retries of a still-owned but
                # ineffective old generation reuse indefinitely.
                if (request.hwnd and held.reusable
                        and now < held.published_at + self._publish_hold_seconds):
                    request.published_at = held.published_at
                    self._copied(request, held.ticket)
                    return True
                # Same verified bytes can be re-offered without waiting for
                # a distinct-payload handoff. Carry the old protection to
                # the replacement generation even if this attempt does not
                # submit input (e.g. copy-only, changed target).
                request.inherited_hold_until = held.until
            else:
                delay = ceil((held.until - now) * 1000)
                if delay > 0:
                    request.held_for_previous = True
                    request.trace.mark('hold_wait', 'hold_previous')
                    QTimer.singleShot(delay, self, lambda: self._resume_hold(request, data))
                    return True

        if request.held_for_previous:
            if not request.held_payload_checked:
                # No disk I/O on the GUI after the bounded wait. Verify the
                # same source/output versions before publishing them; if they
                # changed, do not attach an old bitmap to the current file.
                request.held_payload_checked = True
                self._revalidate_prepared(request, data)
                return True
        return False

    def _resume_hold(self, request, data):
        request.trace.mark('hold_end')
        self._prepared(request, data, '')

    def _copied(self, request, verified_ticket=None):
        if verified_ticket is not None:
            request.trace.mark('reuse', 'hold_reused')
        request.copied = True
        clipboard = request.clipboard
        receipt = getattr(type(clipboard), 'publication_ticket', None)
        getter = getattr(type(clipboard), 'delivery_revision', None)
        request.clipboard_ticket = verified_ticket if verified_ticket is not None else receipt(clipboard) if receipt else None
        if request.clipboard_ticket is None and callable(getter):
            request.clipboard_ticket = clipboard.delivery_revision()
        request.trace.mark('publication_ticket', 'ticket_verified' if request.clipboard_ticket is not None
                           else 'ticket_unavailable')
        if self._publish_hold_seconds and verified_ticket is None:
            request.published_at = time.monotonic()
            # A new publication replaces the prior generation. If it is
            # the same immutable payload, a pending paste of the previous
            # generation still needs the rest of its distinct-image guard.
            self._held_publication = None
            if (request.inherited_hold_until > request.published_at
                    and request.clipboard_ticket is not None and self._still_owned(request)):
                self._held_publication = _HeldPublication(
                    clipboard, request.clipboard_ticket, request.expected_library,
                    request.payload_identity, request.inherited_hold_until,
                    request.published_at, False)
        # Move only successors of the previous verified generation. A delayed
        # native render may change its sequence, but a real user's copy cannot
        # inherit the token.
        same = getattr(type(clipboard), 'same_delivery_generation', None)
        for queued in self._queue:
            if queued.clipboard is not clipboard:
                continue
            previous, waiting = request.preparation_ticket, queued.preparation_ticket
            if (same(previous, waiting) if same else previous == waiting):
                queued.preparation_ticket = request.clipboard_ticket
        self._attempt(request)

    @staticmethod
    def _preparation_current(request):
        ticket = request.preparation_ticket
        if ticket is None:
            return True
        clipboard = request.clipboard
        matches = getattr(type(clipboard), 'delivery_matches', None)
        return (matches(clipboard, ticket) if callable(matches) else
                clipboard.delivery_revision() == ticket)

    @staticmethod
    def _still_owned(request):
        ticket = request.clipboard_ticket
        if ticket is None:
            return True
        matches = getattr(type(request.clipboard), 'delivery_matches', None)
        return (matches(request.clipboard, ticket) if matches else
                request.clipboard.delivery_revision() == ticket)

    def _hold_after_input(self, request):
        if self._publish_hold_seconds and request.clipboard_ticket is not None and self._still_owned(request):
            now = time.monotonic()
            self._held_publication = _HeldPublication(
                request.clipboard, request.clipboard_ticket, request.expected_library,
                request.payload_identity, now + self._publish_hold_seconds,
                request.published_at if request.published_at is not None else now, True)

    def _attempt(self, request):
        if request.done or self._closed:
            return
        if self._drag_interrupted(request):
            self._finish(request, SendResult.COPIED_ONLY, 'drag_interrupted')
            return

        def fallback(reason):
            self._finish(request, SendResult.COPIED_ONLY, reason)

        def can_wait(reason='activation_timeout'):
            # Direct quick sends and copy-only never hold the focus path.
            if request.intent is SendIntent.QUICK_SEND and request.edit_lease is None:
                return False
            request.focus_wait_reason = reason
            if request.focus_deadline is None:
                request.focus_deadline = self._clock() + self._focus_wait_seconds
            return self._clock() < request.focus_deadline

        try:
            if not _library_current(request):
                return fallback('library_changed')
            if not self._still_owned(request):
                return fallback('clipboard_changed')
            if request.intent is SendIntent.COPY_ONLY:
                return fallback('copy_only')
            if not request.hwnd:
                return fallback('no_target')
            if request.focus_deadline is None:
                request.trace.mark('focus_check')
            if not self._edit_is_current(request):
                return fallback('edit_lease_expired')
            if request.focus_deadline is not None and self._clock() >= request.focus_deadline:
                return fallback(request.focus_wait_reason)
            if not self.valid(request.hwnd, request.pid):
                if (self.last_external_hwnd, self._target_pid) == (request.hwnd, request.pid):
                    self._forget()
                # A bound HWND can disappear after our offer is committed,
                # without ever needing activation. Do not target a new
                # window; the local resource was already used.
                return fallback('target_changed' if request.hwnd else 'no_target')
            current = self.api.foreground()
            if current == request.hwnd:
                # Once the target is foreground, this request cannot pull it back.
                request.restore_from = None
            elif not current and request.activation_attempted and request.restore_from and can_wait():
                # Windows can report no foreground briefly during SetForegroundWindow.
                request.trace.mark('focus_wait', request.focus_wait_reason)
                self.schedule(lambda: self._attempt(request))
                return
            elif not request.restore_from or current != request.restore_from or not self._own(current):
                return fallback('foreground_changed')

            modifiers = getattr(type(self.api), 'modifiers_pressed', None)
            held = bool(modifiers and modifiers(self.api))
            if current != request.hwnd and not held and not request.activation_attempted:
                # Explicit quick recovery requires the claimed source lease.
                if request.intent is SendIntent.QUICK_SEND and request.edit_lease is None:
                    return fallback('foreground_changed')
                if not can_wait():
                    return fallback('activation_timeout')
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
                reason = ('modifiers_held' if held else
                          'focus_unavailable' if current == request.hwnd else 'activation_timeout')
                if can_wait(reason):
                    request.trace.mark('focus_wait', reason)
                    self.schedule(lambda: self._attempt(request))
                    return
                return fallback(reason)

            if not self._still_owned(request):
                return fallback('clipboard_changed')
            if not self.valid(request.hwnd, request.pid) or self.api.foreground() != request.hwnd:
                return fallback('foreground_changed')
            final_focus = self._input_focus(request.hwnd)
            if not final_focus and can_wait('focus_unavailable'):
                request.trace.mark('focus_wait', 'focus_unavailable')
                self.schedule(lambda: self._attempt(request))
                return
            if final_focus != request.focus:
                return fallback('focus_changed' if final_focus else 'focus_unavailable')
            if modifiers and modifiers(self.api):
                return fallback('modifiers_held')
            if not _library_current(request):
                return fallback('library_changed')
            if not _binding_current(request):
                return fallback('resource_changed')
            if not self._still_owned(request):
                return fallback('clipboard_changed')
            request.trace.mark('focus_ready')
            handoff = getattr(type(request.clipboard), 'begin_delivery_handoff', None)
            cancel_handoff = getattr(type(request.clipboard), 'cancel_delivery_handoff', None)
            prior_handoff = (handoff(request.clipboard, request.clipboard_ticket)
                             if handoff and not self._publish_hold_seconds else None)
            if self._drag_interrupted(request) or not self._drag_activity.begin_delivery(request):
                if cancel_handoff:
                    cancel_handoff(request.clipboard, request.clipboard_ticket, prior_handoff)
                return fallback('drag_interrupted')
            request.trace.mark('paste_submit')
            try:
                submitted = self.injector.paste()
            except Exception:
                request.trace.mark('paste_done', 'input_failed')
                if cancel_handoff:
                    cancel_handoff(request.clipboard, request.clipboard_ticket, prior_handoff)
                raise
            finally:
                self._drag_activity.end_delivery(request)
            if not submitted:
                might_have_pasted = isinstance(submitted, PasteAttempt) and submitted.may_have_triggered
                request.trace.mark('paste_done', 'input_maybe_submitted' if might_have_pasted else 'input_failed')
                if might_have_pasted:
                    self._hold_after_input(request)
                elif cancel_handoff:
                    cancel_handoff(request.clipboard, request.clipboard_ticket, prior_handoff)
                self._finish(request, SendResult.COPIED_ONLY,
                             'input_maybe_submitted' if might_have_pasted else 'input_failed',
                             str(getattr(self.injector, 'last_error', '')))
                return
            request.trace.mark('paste_done', 'input_submitted')
            self._hold_after_input(request)
            self._finish(request, SendResult.SENT, 'input_submitted')
            config = getattr(request.storage, 'config', None)
            if config is not None:
                def notify_sound():
                    try:
                        from services.send_sound import completed_sound
                        completed_sound(config, 'send')
                    except Exception:
                        logging.getLogger('nekori.send').exception('Optional paste sound failed')
                QTimer.singleShot(0, self, notify_sound)
        except (OSError, RuntimeError, ValueError) as error:
            self._finish(request, SendResult.COPIED_ONLY, 'input_failed', str(error))

    @property
    def delivery_pending(self):
        return bool(self._active or self._queue)

    @property
    def busy(self):
        return bool(self._active or self._queue or
                    (self._history_tail is not None and not self._history_tail.done()))

    def submit_usage(self, storage, event):
        """Enqueue a frozen event without holding up the clipboard or input."""
        if event is None or self._closed:
            return

        def persist():
            try:
                event.persist(storage)
            except (OSError, RuntimeError, ValueError, sqlite3.Error):
                logging.getLogger('nekori.send').exception('Resource usage could not be saved')
        try:
            self._history_tail = self._history.submit(persist)
        except RuntimeError:
            logging.getLogger('nekori.send').exception('Resource usage worker is unavailable')

    def _record_usage(self, request, result, reason):
        storage = request.storage
        recorder = getattr(type(storage), 'record_resource_usage', None)
        if not callable(recorder):
            # Existing test/standalone ports that only supply the old recorder.
            self._record_legacy_copy(request)
            return
        # Cancelled before local acceptance is not a use. Once published, a
        # lost target can stop paste but cannot retract that accepted gesture.
        if (result == SendResult.CANCELLED or request.resource_id is None
                or reason in ('resource_missing', 'resource_changed', 'library_changed')
                or not _library_current(request) or not _binding_current(request)):
            return
        from services.resource_usage import UsageEvent
        bindings = (request.resource_binding,) if request.resource_binding is not None else ()
        try:
            event = UsageEvent.capture(storage, (request.resource_id,), request.recent_limit,
                                       used_at=request.used_at, expected_library=request.expected_library,
                                       kind='send', bindings=bindings)
        except (OSError, RuntimeError, ValueError):
            logging.getLogger('nekori.send').exception('Resource usage could not be captured')
        else:
            self.submit_usage(storage, event)

    def _record_legacy_copy(self, request):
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
        try:
            self._history_tail = self._history.submit(persist)
        except RuntimeError:
            logging.getLogger('nekori.send').exception('Recent send worker is unavailable')

    def _finish(self,request,result,reason,details=''):
        if request.done:return
        request.done=True
        if request.edit_lease is not None and self._claimed_edit is request.edit_lease:
            self._claimed_edit = None
        self._record_usage(request, result, reason)
        request.resource_binding = None
        if self._active is request:
            self._active = None
        if self._queue and not self._closed:
            QTimer.singleShot(0, self, self._start_next)
        pressure=getattr(request,'backup_pressure',None)
        if pressure is not None:pressure.operation(request.identity,'正在发送表情',False)
        outcome=SendOutcome(request.identity,result,reason,request.hwnd,request.pid,
            (time.perf_counter()-request.started)*1000,details)
        self.last_outcome=outcome
        route = 'restore' if request.activation_attempted else 'direct' if request.hwnd else 'copy'
        request.trace.finish(result.value, reason, route=route,
                             service_elapsed_ms=round(outcome.elapsed_ms))
        try:request.completed(result)
        except Exception:
            logging.getLogger('nekori.send').exception('Send completion receiver failed')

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
        for request in ([self._active] if self._active else [])+list(self._queue):
            # Preserve a verified copy already offered to the user, not queued
            # requests interrupted before they took effect.
            if request.copied:
                self._record_usage(request, SendResult.COPIED_ONLY, 'shutdown_after_copy')
                request.trace.finish('copied_only', 'shutdown_after_copy')
            else:
                request.trace.finish('cancelled', 'shutdown')
            request.done=True
            request.resource_binding = None
            pressure=getattr(request,'backup_pressure',None)
            if pressure is not None:pressure.operation(request.identity,'正在发送表情',False)
        self._closed=True
        self._queue.clear();self._active=None
        self._history.shutdown(wait=False, cancel_futures=False)
