"""P1: optional cache retirement never occupies the foreground preparation FIFO."""
import os
import time
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest
from test_send_delivery_transactions import transaction
from services.send_target import SendResult


def age(path):
    os.utime(path, (time.time() - 8 * 86400,) * 2)


def stop_maintenance(clipboard):
    clipboard._stop_payload_maintenance()
    assert clipboard._maintenance_pool.waitForDone(5000)


def test_foreground_prepare_does_not_scan_cache(transaction, monkeypatch):
    t = transaction
    path = t.path('a')
    # Prime the cache, then count maintenance only.
    t.clipboard.prepare_image(path, 'original')
    cache = t.clipboard._payload_cache
    calls = []
    sweep = cache.sweep

    def spy(**kw):
        calls.append(kw)
        return sweep(**kw)

    monkeypatch.setattr(cache, 'sweep', spy)
    try:
        t.send(path)
        t.until(lambda: len(t.outcomes) == 1 and not t.service.busy)
        assert t.outcomes == [(SendResult.SENT, 'input_submitted')]
        assert calls == []
        t.clipboard._maintain_payload_cache()
        t.until(lambda: t.clipboard._maintenance_task is None)
        assert len(calls) == 1
    finally:
        stop_maintenance(t.clipboard)


@pytest.mark.parametrize('target', ['derivative', 'export'])
def test_expired_retirement_does_not_hold_up_same_resource(
        transaction, monkeypatch, target):
    t = transaction
    clip = t.clipboard
    path = t.path('a')
    if target == 'derivative':
        # Same format/identity forces the sender to recreate a derivative
        # precisely while the retired version is awaiting deletion.
        clip.config_service = SimpleNamespace(
            get=lambda key, default=None: 'gif' if key == 'static_send_format' else default)
        prepared = clip.prepare_image(path, 'gif')
        cache = clip._payload_cache
        old, = cache.derivatives.glob('*.gif')
        age(old)
    else:
        prepared = clip.prepare_image(path, 'original')
        cache = clip._payload_cache
        old = Path(prepared[0])
        old_folder = old.parent
        age(old_folder)
        # Release the unoffered prepared result, so it is legitimately
        # eligible for expiry. Receiver/publication pins are tested separately.
        del prepared
        clip._export_cleanup_after = time.monotonic() - 1

    entered, release = Event(), Event()
    blocked = []
    unlink = Path.unlink

    def held_unlink(file, *a, **kw):
        # This is a controlled stall at the real filesystem-delete boundary,
        # not a fabricated sender outcome.
        if not entered.is_set() and ((target == 'derivative' and file.parent == cache.derivatives and file.suffix == '.part')
                or (target == 'export' and file == old)):
            blocked.append(file)
            entered.set()
            assert release.wait(5)
        return unlink(file, *a, **kw)

    monkeypatch.setattr(Path, 'unlink', held_unlink)
    clip._maintain_payload_cache()
    try:
        t.until(entered.is_set)
        assert clip._maintenance_pool.activeThreadCount() == 1
        assert clip._prepare_pool.activeThreadCount() == 0
        if target == 'derivative':
            assert not old.exists() and blocked[0].exists()
        else:
            assert old.exists()
        # Real send service + prepare/publish against isolated clipboard and
        # receiver ports. The optional maintenance worker is still blocked.
        t.send(path)
        t.until(lambda: len(t.outcomes) == 1 and not t.service.busy)
        assert t.outcomes == [(SendResult.SENT, 'input_submitted')]
        received = Path(t.seen[0])
        assert received.is_file()
        assert not release.is_set()
        assert clip._maintenance_pool.activeThreadCount() == 1
        if target == 'derivative':
            assert old.exists()  # recreated under its deterministic name
            assert received.read_bytes() == old.read_bytes()
        else:
            assert received.parent != old_folder
            assert received.read_bytes() == Path(path).read_bytes()
        release.set()
        t.until(lambda: clip._maintenance_task is None)
        assert received.exists()
        assert not blocked[0].exists()
        if target == 'derivative':
            assert old.exists()
        else:
            assert not old_folder.exists()
    finally:
        release.set()
        stop_maintenance(clip)


def test_cursor_resumes_bounded_idle_slices(transaction):
    t = transaction
    clip = t.clipboard
    clip.prepare_image(t.path('a'), 'original')
    cache = clip._payload_cache
    cache.derivatives.mkdir(exist_ok=True)
    cache._scan_batch = 2
    # The retirement-name contract is a leading dot plus 32 hex digits.
    expired = [cache.derivatives / ('.' + f'{i:032x}' + '.part') for i in range(1, 6)]
    for path in expired:
        path.write_bytes(b'expired')
        age(path)
    try:
        clip._maintain_payload_cache()
        t.until(lambda: all(not path.exists() for path in expired)
                and clip._maintenance_task is None)
        assert clip._maintenance_pool.maxThreadCount() == 1
        assert clip._prepare_pool.maxThreadCount() == 1
    finally:
        stop_maintenance(clip)




def test_cursor_retains_entry_when_foreground_arrives_before_claim(transaction, monkeypatch):
    clip = transaction.clipboard
    clip.prepare_image(transaction.path('a'), 'original')
    cache = clip._payload_cache
    cache.derivatives.mkdir(exist_ok=True)
    old = cache.derivatives / ('.' + 'f' * 32 + '.part')
    old.write_bytes(b'old derivative')
    age(old)
    sender_busy = False
    first_claim = True
    claim = cache._claim

    def interrupt(root, path, stamp, should_yield):
        nonlocal sender_busy, first_claim
        if first_claim:
            first_claim = False
            sender_busy = True
        return claim(root, path, stamp, should_yield)

    monkeypatch.setattr(cache, '_claim', interrupt)
    assert cache.sweep(allow_exports=False, should_yield=lambda: sender_busy)
    assert old.exists()
    assert len(cache._pending_entries) == 1
    sender_busy = False
    assert not cache.sweep(allow_exports=False, should_yield=lambda: sender_busy)
    assert not old.exists()
    assert not cache._pending_entries
