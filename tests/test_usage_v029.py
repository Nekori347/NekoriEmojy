"""Counted usage follows effective clipboard delivery and the stable resource."""
import math
from unittest.mock import Mock

import pytest

from services.send_target import SendResult, SendTargetService
from test_phase1_logic import TargetAPI, app, save, storage

DAY = 86400
T = 100 * DAY


def record(storage, path, seconds, limit=30):
    storage.add_recent_image(path, limit, resource_id=storage._resource_id(path),
                             used_at=seconds * 1_000_000_000)


def test_decay_is_order_independent_and_recent_trim_does_not_trim_usage(storage, tmp_path):
    older = save(storage, tmp_path, 'older.png', 'red')
    newer = save(storage, tmp_path, 'newer.png', 'blue')
    storage.add_recent_image(older)
    assert storage.get_frequent_images(now=T) == []
    record(storage, older, T - 3 * DAY, limit=1)
    record(storage, older, T, limit=1)
    record(storage, newer, T, limit=1)
    record(storage, newer, T - 3 * DAY, limit=1)
    with storage.index.connect() as db:
        rows = db.execute('SELECT short_score,long_score,updated_at,use_count FROM resource_usage').fetchall()
    assert len(rows) == 2
    for short, long, epoch, count in rows:
        assert count == 2
        assert short == pytest.approx(1.5)
        assert long == pytest.approx(1 + math.pow(2, -0.1))
        assert epoch == T * 1_000_000_000
    ordered = sorted((older, newer), key=storage._resource_id)
    assert storage.get_frequent_images(now=T) == ordered
    assert storage.get_frequent_images(1, now=T) == ordered[:1]
    assert len(storage.get_recent_images()) == 1
    assert storage.get_frequent_images(0, now=T) == []


def test_early_demo_heat_is_preserved_when_exact_tally_is_added(storage, tmp_path):
    from services.library_index import LibraryIndex
    path = save(storage, tmp_path, 'before-count.png', 'red')
    record(storage, path, T - 3 * DAY)
    record(storage, path, T)
    with storage.index.connect() as db:
        original = tuple(db.execute('SELECT short_score,long_score,updated_at FROM resource_usage').fetchone())
        db.execute('ALTER TABLE resource_usage DROP COLUMN use_count')
    index = LibraryIndex(storage.index.root)
    with index.connect() as db:
        assert tuple(db.execute('SELECT short_score,long_score,updated_at,use_count FROM resource_usage').fetchone()) == (*original, 0)
    record(storage, path, T + DAY)
    with index.connect() as db:
        short, long, count = db.execute('SELECT short_score,long_score,use_count FROM resource_usage').fetchone()
    assert short == pytest.approx(original[0] * math.pow(2, -1/3) + 1)
    assert long == pytest.approx(original[1] * math.pow(2, -1/30) + 1)
    assert count == 1


def test_stable_id_rebind_missing_delete_and_not_path_reuse(storage, tmp_path):
    path = save(storage, tmp_path, 'original.png', 'red')
    original = storage._resource_id(path)
    record(storage, path, T)
    with storage.index.connect() as db:
        db.execute("UPDATE resources SET relative_path='images/moved.png',filename='moved.png' WHERE id=?",
                   (original,))
    assert storage.frequent_records(now=T)[0]['id'] == original
    with storage.index.connect() as db:
        db.execute("UPDATE resources SET status='missing' WHERE id=?", (original,))
    assert storage.frequent_records(now=T) == []
    storage.index.forget_resource(original)
    record_path = save(storage, tmp_path, 'replacement.png', 'blue')
    storage.add_recent_image(record_path, resource_id=original, used_at=(T + 1) * 10**9)
    with storage.index.connect() as db:
        assert db.execute('SELECT COUNT(*) FROM resource_usage').fetchone()[0] == 0
    assert storage.get_recent_images() == []
    assert storage.get_frequent_images(now=T) == []


class Clipboard:
    def __init__(self):
        self.revision = 0
        self.publish_ok = True

    def delivery_revision(self):
        return self.revision

    def prepare_image_async(self, path, callback, *, availability):
        self.callback = callback
        self.ready = availability.exists(path, revalidate=True)

    def publish_prepared(self, data):
        return self.publish_ok


@pytest.mark.parametrize('scenario, expected', [
    ('sent', SendResult.SENT),
    ('fallback', SendResult.COPIED_ONLY),
    ('unchanged', SendResult.CANCELLED),
    ('failed', SendResult.COPY_FAILED),
])
def test_effective_send_once(storage, tmp_path, scenario, expected):
    path = save(storage, tmp_path, 'send.png', 'red')
    clipboard = Clipboard()
    target, injector = TargetAPI(), Mock()
    service = SendTargetService(api=target, injector=injector, schedule=lambda callback: None)
    if scenario == 'sent':
        target.current = 101
    complete = Mock()
    service.send(path, clipboard, storage, complete)
    assert clipboard.ready
    if scenario == 'unchanged':
        clipboard.revision += 1
    if scenario == 'failed':
        clipboard.publish_ok = False
    clipboard.callback(object(), '')
    clipboard.callback(object(), '')
    complete.assert_called_once_with(expected)
    effective = scenario in {'sent', 'fallback', 'failed'}
    assert injector.paste.call_count == (1 if scenario == 'sent' else 0)
    if effective:
        service._history_tail.result(timeout=5)
    assert storage.get_frequent_images() == ([path] if effective else [])
    assert storage.get_recent_images() == ([path] if effective else [])
    if effective:
        with storage.index.connect() as db:
            assert tuple(db.execute('SELECT short_score,long_score,use_count FROM resource_usage').fetchone()) == (1.0, 1.0, 1)
    service.cancel_requests()


def test_recent_and_usage_rollback_together_and_emit_only_after_commit(storage, tmp_path, monkeypatch):
    path = save(storage, tmp_path, 'atomic.png', 'red')
    recent, usage = [], []
    storage.recent_changed.connect(lambda: recent.append(storage.get_recent_images()))
    storage.usage_changed.connect(lambda: usage.append(storage.get_frequent_images(now=T)))
    original = storage.index.increment_usage

    def fail_after_write(*args):
        original(*args)
        raise RuntimeError('synthetic failure before commit')

    with monkeypatch.context() as patch:
        patch.setattr(storage.index, 'increment_usage', fail_after_write)
        with pytest.raises(RuntimeError, match='synthetic'):
            record(storage, path, T)

    assert storage.get_recent_images() == []
    assert storage.get_frequent_images(now=T) == []
    assert recent == usage == []
    record(storage, path, T)
    assert recent == usage == [[path]]
