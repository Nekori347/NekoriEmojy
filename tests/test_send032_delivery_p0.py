"""Publication lifetime + process-local native delivery/drag exclusion.

All tests use the existing offscreen synthetic clipboard and input ports.
"""
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
import time

import pytest
from PySide6.QtCore import QTimer
from services.send_target import SendResult
from services.drag_activity import drag_activity
from test_publish_hold_400 import make_lab
from test_send_delivery_transactions import transaction


def test_continual_same_image_uses_finite_publication_age_not_last_input(transaction, monkeypatch):
    t = transaction
    _, send, injector, published, inputs, received, _ = make_lab(t, monkeypatch)
    # Own the sender clock only; real Qt worker and fixture timeout continue.
    fake_clock = [100.0]
    monkeypatch.setattr('services.send_target.time', SimpleNamespace(
        monotonic=lambda: fake_clock[0], time_ns=time.time_ns, perf_counter=time.perf_counter))
    t.clipboard.config_service.get = lambda key, default=None: (
        'gif' if key == 'static_send_format' else default)
    convert = t.clipboard._convert_static_to_1frame_gif
    encodes = []
    def counted(*args, **kwargs):
        encodes.append(args[0])
        return convert(*args, **kwargs)
    monkeypatch.setattr(t.clipboard, '_convert_static_to_1frame_gif', counted)
    injector(0)
    # Every retry is within 400 ms of the last submission, even when the
    # generation is 450 ms old. Time since verified publication wins.
    for i in range(6):
        fake_clock[0] = 100 + i * .15
        send('a')
        t.until(lambda: len(t.outcomes) == i + 1 and not t.service.busy)
    t.until(lambda: len(received) == 6)
    tickets = [ticket for _, ticket in inputs]
    assert len(published) == 2
    assert tickets[:3] == [tickets[0]] * 3
    assert tickets[3:] == [tickets[3]] * 3 and tickets[0] != tickets[3]
    assert t.service._held_publication.published_at == pytest.approx(100.45)
    assert t.service._held_publication.until == pytest.approx(101.15)
    assert len(encodes) == 1
    assert len({path for path, *_ in received}) == 1
    assert t.outcomes == [(SendResult.SENT, 'input_submitted')] * 6


def test_same_local_copy_replaces_token_but_preserves_prior_distinct_guard(transaction, monkeypatch):
    t = transaction
    _, send, injector, published, inputs, received, _ = make_lab(t, monkeypatch)
    injector(0)
    send('a')
    t.until(lambda: len(t.outcomes) == 1 and not t.service.busy)
    # Keep a real future deadline to avoid machine-load timing dependence.
    old = t.service._held_publication
    t.service._held_publication = old = replace(old, until=time.monotonic() + .4)
    monkeypatch.setattr(t.service.api, 'foreground', lambda: 0)
    send('a')
    t.until(lambda: len(t.outcomes) == 2 and not t.service.busy)
    assert t.outcomes[-1] == (SendResult.COPIED_ONLY, 'no_target')
    assert [name for name, *_ in published] == ['a', 'a']
    assert published[0][2] != published[1][2]
    renewed = t.service._held_publication
    assert renewed.ticket == published[-1][2]
    assert renewed.until == old.until
    assert renewed.published_at >= old.published_at and not renewed.reusable

    monkeypatch.setattr(t.service.api, 'foreground', lambda: 101)
    send('b')
    t.until(lambda: len(t.outcomes) == 3 and not t.service.busy)
    assert [name for name, *_ in published] == ['a', 'a', 'b']
    assert published[-1][1] >= old.until - .002
    assert len(inputs) == 2 and t.outcomes[-1] == (SendResult.SENT, 'input_submitted')


@pytest.mark.parametrize('end_before_callback', [False, True])
def test_drag_begin_during_preparation_stops_active_but_queued_send_waits(
        transaction, monkeypatch, end_before_callback):
    t = transaction
    _, send, injector, published, inputs, _, _ = make_lab(t, monkeypatch)
    injector(0)
    drag = drag_activity()
    token = object()
    queue = t.clipboard._queue_preparation
    first = [True]
    def intercept(work, completed):
        def after(data, error):
            if first[0]:
                first[0] = False
                assert drag.begin(token)
                if end_before_callback:
                    drag.end(token)
            completed(data, error)
        queue(work, after)
    monkeypatch.setattr(t.clipboard, '_queue_preparation', intercept)
    try:
        send('a')
        t.until(lambda: len(t.outcomes) == 1)
        assert t.outcomes == [(SendResult.CANCELLED, 'drag_interrupted')]
        assert not published and not inputs
        send('b')
        if not end_before_callback:
            assert len(t.outcomes) == 1 and not published
            drag.end(token)
        t.until(lambda: len(t.outcomes) == 2 and not t.service.busy)
        assert t.outcomes[-1] == (SendResult.SENT, 'input_submitted')
        assert [name for name, *_ in published] == ['b']
    finally:
        drag.end(token)


def test_drag_begin_after_copy_during_focus_wait_has_no_late_paste(transaction, monkeypatch):
    t = transaction
    _, send, injector, published, inputs, _, _ = make_lab(t, monkeypatch)
    injector(0)
    drag = drag_activity()
    token = object()
    monkeypatch.setattr(type(t.service.api), 'input_focus', lambda *_: None)
    send('a')
    t.until(lambda: bool(published) and t.service._active is not None and t.service._active.copied)
    try:
        assert drag.begin(token)
        drag.end(token)  # even the complete short drag supersedes the send
        monkeypatch.setattr(type(t.service.api), 'input_focus', lambda api, _: (17, api.process_id(101)))
        t.until(lambda: bool(t.outcomes) and not t.service.busy)
        assert t.outcomes == [(SendResult.COPIED_ONLY, 'drag_interrupted')]
        assert not inputs
        assert Path(t.port.mimeData().urls()[0].toLocalFile()).stem == 'a'
        send('b')
        t.until(lambda: len(t.outcomes) == 2 and not t.service.busy)
        assert t.outcomes[-1] == (SendResult.SENT, 'input_submitted')
    finally:
        drag.end(token)


def test_native_publish_and_paste_exclude_reentrant_drag(transaction, monkeypatch):
    t = transaction
    _, send, injector, published, inputs, _, _ = make_lab(t, monkeypatch)
    injector(0)
    drag = drag_activity()
    token = object()
    writes = []
    real = t.port.setMimeData
    def nested_publish(mime):
        writes.append(drag.begin(token))
        real(mime)
    monkeypatch.setattr(t.port, 'setMimeData', nested_publish)
    real_paste = t.service.injector.paste
    def nested_paste():
        writes.append(drag.begin(token))
        return real_paste()
    t.service.injector.paste = nested_paste
    try:
        send('a')
        t.until(lambda: bool(t.outcomes) and not t.service.busy)
        assert writes == [False, False]
        assert t.outcomes == [(SendResult.SENT, 'input_submitted')]
        assert len(published) == len(inputs) == 1
        assert drag.begin(token)
    finally:
        drag.end(token)


@pytest.mark.parametrize('scenario', ['stale', 'wrong_resource', 'current'])
def test_pointer_proof_reaches_admission_without_readmitting_new_generation(transaction, tmp_path, scenario):
    from services.config import ConfigService
    from services.storage import StorageService
    import hashlib
    t = transaction
    storage = StorageService(tmp_path / 'binding-gallery', config=ConfigService(tmp_path / 'binding-conf'))
    a, _ = storage.save_file(t.path('a'), strict=True)
    b, _ = storage.save_file(t.path('b'), strict=True)
    aid = storage.index.resource(a)['id']
    bid = storage.index.resource(b)['id']
    watch = storage.index.watch_resource_binding(bid if scenario == 'wrong_resource' else aid)
    captured = watch, watch.state
    if scenario == 'stale':
        incoming = Path(b).read_bytes()
        storage.replace_normalized(a, (incoming, '.png', hashlib.md5(incoming).hexdigest()))
        assert storage.index.resource(a)['id'] == aid
        assert not watch.unchanged(captured[1])
    received = []
    try:
        t.service.send(a, t.clipboard, storage,
                       lambda result: received.append((result, t.service.last_outcome.reason)),
                       expected_resource_id=aid, expected_library=storage.index, expected_binding=captured)
        t.until(lambda: bool(received) and not t.service.busy)
        if scenario == 'current':
            assert received == [(SendResult.SENT, 'input_submitted')]
            assert t.seen
        else:
            assert received == [(SendResult.CANCELLED, 'resource_changed')]
            assert not t.seen and not t.port.mimeData().urls()
    finally:
        storage.availability.stop()
