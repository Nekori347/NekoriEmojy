"""Low-cost anonymous timing for one user send intent.

This trace is diagnostic only. It never influences action validity, queue
ordering, publication ownership, focus or usage history. Callers must finish
it even for a gesture that never becomes an admitted service request.
"""
from collections import deque
from contextlib import contextmanager
from contextvars import ContextVar
import threading
import time
import uuid


SOURCES = frozenset({'gallery', 'quick_panel', 'service'})
STAGES = frozenset({
    'press', 'release', 'activation', 'admitted', 'target_check', 'queued', 'dequeued',
    'prepare_submit', 'prepare_start', 'prepare_done', 'callback',
    'hold_wait', 'hold_end', 'revalidate_submit', 'revalidate_start', 'revalidate_done',
    'publish', 'publish_done', 'reuse', 'publication_ticket',
    'focus_check', 'focus_wait', 'focus_ready', 'paste_submit', 'paste_done',
    'drag_wait', 'drag_end',
})
ROUTES = frozenset({'restore', 'direct', 'copy'})
RESULTS = frozenset({'sent', 'copied_only', 'copy_failed', 'cancelled'})
REASONS = frozenset({
    'input_submitted', 'input_maybe_submitted', 'input_failed', 'no_target',
    'target_changed', 'foreground_changed', 'focus_changed', 'focus_unavailable',
    'modifiers_held', 'activation_timeout', 'lease_expired', 'copy_only',
    'resource_missing', 'resource_changed', 'library_changed',
    'clipboard_changed', 'clipboard_failed', 'previous_paste_unconfirmed',
    'service_closed', 'shutdown', 'shutdown_after_copy',
    'gesture_cancelled', 'navigation', 'drag_started', 'drag_active', 'drag_interrupted',
    'superseded', 'invalid_gesture', 'selection_only', 'management_only',
    'not_admitted', 'prepare_failed', 'publish_failed', 'cancelled',
    'guard_expired', 'publication_expired', 'cache_hit', 'cache_miss',
    'hold_previous', 'hold_reused', 'rehydration_required',
    'ticket_verified', 'ticket_unavailable', 'edit_lease_expired', 'view_changed',
    'mode_choice_cancelled', 'legacy_sync', 'projection_changed', 'scroll',
})
MAX_MARKS = 32
_HEAD_MARKS = 8
_ORIGIN_NS = time.monotonic_ns()
_MAX_US = (1 << 53) - 1


def _code(value, allowed):
    # Do not accept user text on the basis of its shape (for example, an
    # alphanumeric username can look like an internal code). Never stringify
    # unknown objects, or allow subclasses whose methods can return user data.
    return value if type(value) is str and len(value) <= 32 and value in allowed else 'unknown'


def _us(start, end):
    # A unit suffix is deliberate: diagnostic_export.redact removes bare
    # numbers with >=5 digits as potential account IDs. These internally
    # generated relative times are safe and need to survive export intact.
    return f'{min(_MAX_US, max(0, (end - start) // 1000))}us'


class SendTrace:
    """Retain the early ingress and latest stages, with one terminal log.

    A trace contains no application resource identifiers or objects. The
    generated operation token has no relation to a clipboard ticket or send
    service request identity. Times share a process-local monotonic epoch;
    callers can correlate operations without recording their data. Idle traces
    do not own workers, timers, files, or global references.
    """

    __slots__ = ('_operation', '_source', '_start_ns', '_head', '_tail',
                 '_count', '_last', '_done', '_lock')

    def __init__(self, source):
        self._operation = 'op' + uuid.uuid4().hex
        self._source = _code(source, SOURCES)
        self._start_ns = time.monotonic_ns()
        self._head = []
        self._tail = deque(maxlen=MAX_MARKS - _HEAD_MARKS)
        self._count = 0
        self._last = None
        self._done = False
        self._lock = threading.Lock()

    def mark(self, stage, reason=None):
        stage = _code(stage, STAGES)
        reason = None if reason is None else _code(reason, REASONS)
        with self._lock:
            if self._done or self._last == (stage, reason):
                return
            # Retry polls can mark the same condition many times. Collapse
            # adjacent identical markers, while keeping real stage transitions
            # (such as waiting -> revalidate -> waiting) in chronological order.
            self._last = stage, reason
            marker = (stage, _us(self._start_ns, time.monotonic_ns()))
            if reason is not None:
                marker += (reason,)
            if len(self._head) < _HEAD_MARKS:
                self._head.append(marker)
            else:
                self._tail.append(marker)
            self._count = min(_MAX_US, self._count + 1)

    def discard(self):
        # A normal selection/management gesture is not a send failure.
        with self._lock:
            self._done = True

    def finish(self, result, reason, *, route=None, service_elapsed_ms=None):
        with self._lock:
            if self._done:
                return
            self._done = True
            marks = tuple(self._head) + tuple(self._tail)
            summary = dict(
                schema=1, operation=self._operation, source=self._source,
                start=_us(_ORIGIN_NS, self._start_ns),
                duration=_us(self._start_ns, time.monotonic_ns()),
                marks=marks, dropped=self._count - len(marks),
                result=_code(result.lower() if type(result) is str and len(result) <= 32 else result, RESULTS),
                reason=_code(reason, REASONS),
            )
            # A service result shares the existing terminal record instead of
            # requiring a second synchronous disk write. Its old elapsed field
            # excludes press/release time, preserving the previous metric.
            if route is not None:
                summary['service_route'] = _code(route, ROUTES)
                elapsed = service_elapsed_ms if type(service_elapsed_ms) is int else 0
                summary['service_duration'] = f'{min(2**31 - 1, max(0, elapsed))}ms'
        try:
            from services import crash_evidence
            crash_evidence._record_send_timeline(summary)
        except Exception:
            # Diagnostics must not make a successful send fail. No fallback
            # logging of the exception: its message could include private data.
            pass

_pending = ContextVar('send_trace_pending', default=None)


@contextmanager
def handoff(trace):
    """Transfer only across the final synchronous adapter call.

    The service consumes the trace before any native or UI operation can
    re-enter the event loop. A nested send cannot accidentally claim its
    predecessor's trace. This preserves the existing delivery port signature.
    """
    token = _pending.set(trace)
    try:
        yield
    finally:
        unclaimed = _pending.get() is trace
        _pending.reset(token)
        if unclaimed:
            trace.finish('cancelled', 'not_admitted')


def claim():
    trace = _pending.get()
    _pending.set(None)
    return trace


@contextmanager
def worker_phase(trace, start, end):
    if not isinstance(trace, SendTrace):
        yield
        return
    trace.mark(start)
    try:
        yield
    except Exception:
        trace.mark(end, 'prepare_failed')
        raise
    else:
        trace.mark(end)
