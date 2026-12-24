"""Closeout tests at the actual service boundary, with no desktop clipboard."""
import os
import time
from pathlib import Path

import pytest

from services import clipboard as clipboard_module
from services.clipboard import ClipboardService
from services.send_payload_cache import PayloadCache
from services.send_target import SendResult
from test_mechanism032_delivery import prepare_real_usage_case
from test_send_delivery_transactions import transaction


@pytest.mark.parametrize('bound_at_press', [False, True])
def test_accepted_local_use_is_not_retracted_when_target_disappears(
        transaction, tmp_path, monkeypatch, bound_at_press):
    t = transaction
    storage, path, send = prepare_real_usage_case(t, tmp_path)
    try:
        if not bound_at_press:
            monkeypatch.setattr(t.service.api, 'foreground', lambda: 0)
        original_write = t.port.setMimeData
        def write_then_window_disappears(mime):
            original_write(mime)
            monkeypatch.setattr(t.service.api, 'is_window', lambda _hwnd: False)
        monkeypatch.setattr(t.port, 'setMimeData', write_then_window_disappears)

        send()
        t.until(lambda: bool(t.outcomes) and not t.service.busy)
        result = t.outcomes[0]
        assert t.port.mimeData().hasImage() and not t.seen  # no redelivery
        if bound_at_press:
            assert result == (SendResult.COPIED_ONLY, 'target_changed')
        else:
            assert result == (SendResult.COPIED_ONLY, 'no_target')
        assert storage.get_recent_images() == [path]
        with storage.index.connect() as db:
            assert [r[0] for r in db.execute("SELECT use_count FROM resource_usage")] == [1]
    finally:
        storage.availability.stop()


@pytest.mark.parametrize('export_age, budget', [(700, 1), (8 * 86400, 512 * 2**20)])
def test_previous_process_offer_survives_first_new_publication_then_expires(
        transaction, monkeypatch, export_age, budget):
    t = transaction
    clock = [10.0]
    monkeypatch.setattr(clipboard_module, 'monotonic', lambda: clock[0])
    first = t.clipboard.prepare_image(t.path('a'), False)
    assert t.clipboard.publish_prepared(first)
    inherited = Path(t.port.mimeData().urls()[0].toLocalFile())
    os.utime(inherited.parent, (time.time() - export_age,) * 2)

    # The emulated OS still holds A's path; the next app process starts with
    # independent ownership and cache pin tables and the same cache directory.
    restarted = ClipboardService(t.clipboard.config_service, clipboard_port=t.port)
    cache = restarted._payload_cache = PayloadCache(
        Path(restarted.cache_dir).parent / 'send_payloads_v2',
        export_budget=budget, derivative_budget=1)
    # Independent deadline: derivative budget cleanup runs without waiting
    # for a verified export, and cannot invalidate the prepared file offer.
    offer = restarted.prepare_image(t.path('b'), 'gif')
    active = Path(offer[0])
    derivative, = cache.derivatives.glob('*.gif')
    os.utime(derivative, (time.time() - 700,) * 2)
    cache._next_scan.pop(cache.derivatives, None)

    def maintain():
        restarted._maintain_payload_cache()
        t.until(lambda: restarted._maintenance_task is None)

    try:
        maintain()
        assert not derivative.exists()
        assert inherited.exists() and active.exists()
        t.port.reject_next = True
        assert not restarted.publish_prepared(offer)
        clock[0] += 700  # a failed publication cannot start the grace period
        maintain()
        assert inherited.exists()

        assert restarted.publish_prepared(offer)
        clock[0] += 599
        successor = restarted.prepare_image(t.path('c'), False)
        maintain()
        assert inherited.exists()  # neither preparation nor maintenance may prune it
        assert restarted.publish_prepared(successor)  # regular writes don't renew recovery
        clock[0] += 1
        maintain()
        assert not inherited.exists() and active.exists() and Path(successor[0]).exists()
    finally:
        restarted._stop_payload_maintenance()
        restarted._maintenance_pool.waitForDone()
        restarted._prepare_pool.waitForDone()
