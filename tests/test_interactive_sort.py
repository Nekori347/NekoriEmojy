"""Exercise the menu and drop contracts under an actual WAL writer, offscreen."""
import json
import sqlite3
import time
from threading import Event, Thread
from types import SimpleNamespace
from time import perf_counter
from unittest.mock import Mock

import pytest
from PySide6.QtCore import QMimeData, QPoint, QThread, QTimer
from fluent_ui.components.drop_contract import (
    DragSession, DropTarget, INSERT_BEFORE, MOVE, NODE_MIME, RESOURCE_MIME)
from services.library_switch import busy_reason
from test_phase2_interaction import surface, wait_for_write, wait_until
from test_v026_library_switch import case, save_to


def ids(s):
    return [row['id'] for row in s.storage.index.content(s.parent)]


def resource(s):
    order = ids(s)
    resources = sorted(s.paths[:2], key=lambda p: order.index(s.storage._resource_id(p)))
    return resources[1], s.storage._resource_id(resources[1]), s.storage._resource_id(resources[0])


def packet(kind, items):
    mime = QMimeData()
    mime.setData(kind, json.dumps(items).encode())
    return mime, DragSession(mime)


def resource_drop(s, path, anchor):
    mime, session = packet(RESOURCE_MIME, [path])
    target = DropTarget(INSERT_BEFORE, MOVE, anchor, s.parent, 0)
    assert session.commit(target, lambda resolved, block: s.g._commit_drop_payload(
        resolved, mime, block, QPoint(), sources={path: s.parent}))
    return session.operation


@pytest.mark.parametrize('entry', ['menu_front', 'menu_back', 'gallery_resource', 'sidebar_node', 'gallery_node'])
def test_contended_drop_keeps_gui_alive_and_commits_once(surface, entry, monkeypatch):
    s = surface
    path, moving, anchor = resource(s)
    if entry.endswith('_node'):
        moving = s.storage.create_node('Sibling', s.parent)
        anchor = s.child
        s.g.sidebar.refresh_list(s.parent)
    if entry.startswith('menu_'):
        s.g.set_mode('manage')
        s.g.selected_keys = {path}
    before = ids(s)
    expected = list(before)
    expected.remove(moving)
    pos = (0 if entry == 'menu_front' else len(expected) if entry == 'menu_back'
           else expected.index(anchor))
    expected.insert(pos, moving)
    assert expected != before
    revision = s.storage.index.catalog_revision
    projected = []
    refresh = s.g.refresh_content_incremental
    def on_refresh(**kwargs):
        projected.append(QThread.currentThread() == s.app.thread())
        refresh(**kwargs)
    monkeypatch.setattr(s.g, 'refresh_content_incremental', on_refresh)
    ready, start_lock, unlocked = Event(), Event(), Event()
    def hold():
        with sqlite3.connect(s.storage.index.path) as db:
            db.execute('BEGIN IMMEDIATE')
            ready.set()
            start_lock.wait(3)
            time.sleep(.7)
        unlocked.set()
    thread = Thread(target=hold)
    thread.start()
    assert ready.wait(3)
    ticks = []
    heartbeat = QTimer()
    heartbeat.setInterval(12)
    heartbeat.timeout.connect(lambda: ticks.append(time.monotonic()) if not unlocked.is_set() else None)
    heartbeat.start()
    operation = None
    try:
        started = perf_counter()
        start_lock.set()
        if entry.startswith('menu_'):
            s.g.arrange_menu.actions()[int(entry == 'menu_back')].trigger()
        elif entry == 'gallery_resource':
            operation = resource_drop(s, path, anchor)
        else:
            mime, session = packet(NODE_MIME, [moving])
            target = DropTarget(INSERT_BEFORE, MOVE, anchor, s.parent, 0)
            if entry == 'gallery_node':
                assert session.commit(target, lambda resolved, block:
                    s.g._commit_drop_payload(resolved, mime, block, QPoint()))
            else:
                tree = s.g.sidebar.tree
                tree._drag_session = session
                try:
                    assert tree.commit_target(target, mime, QPoint())
                finally:
                    tree._drag_session = None
            operation = session.operation
        elapsed = perf_counter() - started
        assert elapsed < .3 and not unlocked.is_set()
        assert ids(s) == before and not projected
        assert busy_reason(SimpleNamespace(storage=s.storage, gallery_interface=s.g))
        if operation is not None:
            assert operation.state == 'awaiting_write'
        wait_for_write(s.storage)
        assert len(ticks) >= 8
        assert ids(s) == expected and projected == [True]
        assert s.storage.index.catalog_revision == revision + 1
        assert operation is None or operation.state == 'committed'
        assert not busy_reason(SimpleNamespace(storage=s.storage, gallery_interface=s.g))
        print(f'{entry}: admission={elapsed*1000:.2f} ms, heartbeats={len(ticks)}')
    finally:
        heartbeat.stop()
        start_lock.set()
        thread.join(3)


def test_cancel_then_close_does_not_write_or_wait_for_sql(surface):
    s = surface
    path, moving, anchor = resource(s)
    before = ids(s)
    with sqlite3.connect(s.storage.index.path) as db:
        db.execute('BEGIN IMMEDIATE')
        first = resource_drop(s, path, anchor)
        second = resource_drop(s, path, anchor)
        first.cancel('user_abort')
        assert first.state == 'awaiting_write'
        started = time.monotonic()
        s.g.stop_location_reads()
        assert time.monotonic() - started < .35
        assert first.state == second.state == 'cancelled'
        assert ids(s) == before
        assert s.storage.interactive_writes.submit(lambda *_: None, lambda *_: None) is None


def test_disappeared_anchor_and_noop_are_not_commits(surface, monkeypatch):
    s = surface
    path, moving, anchor = resource(s)
    notices = Mock()
    monkeypatch.setattr(s.g, 'show_error', notices)
    with sqlite3.connect(s.storage.index.path) as db:
        db.execute('BEGIN IMMEDIATE')
        first = resource_drop(s, path, anchor)
        db.execute('DELETE FROM content WHERE parent_id=? AND resource_id=?', (s.parent, anchor))
    wait_for_write(s.storage)
    assert first.state == 'rejected' and notices.call_count == 1
    before = ids(s)
    wanted = before[before.index(moving) + 1] if moving != before[-1] else None
    if wanted is None:
        # Choose the previous resource and drop back onto its same visible slot.
        path = next(row['path'] for row in s.g._entries if row.get('id') == before[0])
        wanted = before[1]
    second = resource_drop(s, path, wanted)
    wait_for_write(s.storage)
    assert ids(s) == before and second.state == 'unchanged'
    assert notices.call_count == 1


def test_sql_failure_reports_drag_failure_and_no_projection(surface, monkeypatch):
    s = surface
    path, moving, anchor = resource(s)
    before = ids(s)
    with s.storage.index.connect(search=False) as db:
        db.execute("CREATE TRIGGER fail_sort BEFORE UPDATE OF position ON content "
                   "BEGIN SELECT RAISE(ABORT,'sort_abort_test'); END")
    notice = Mock()
    monkeypatch.setattr(s.g, 'show_error', notice)
    projected = Mock()
    monkeypatch.setattr(s.g, 'refresh_content_incremental', projected)
    operation = resource_drop(s, path, anchor)
    wait_for_write(s.storage)
    assert operation.state == 'failed' and 'sort_abort_test' in operation.error
    assert ids(s) == before and projected.call_count == 0 and notice.call_count == 1


def test_pending_sort_guards_real_library_switch_and_never_writes_into_new_library(case):
    from services.library_index import ROOT
    app, window, old, new, config = case
    existing = next(row['id'] for row in old.index.nodes() if row['name'] == 'OLD')
    sibling = old.create_node('Second')
    window.gallery_interface.sidebar.refresh_list(ROOT)
    new_before = new.index.content(ROOT)
    with sqlite3.connect(old.index.path) as db:
        db.execute('BEGIN IMMEDIATE')
        assert window.gallery_interface.sidebar._on_nodes_dropped([sibling], ROOT, 0)
        with pytest.raises(RuntimeError):
            window.switch_library(new.library_root, 'open', dict(config.config))
        assert window.storage is old
    wait_for_write(old)
    assert [r['id'] for r in old.index.content(ROOT)][:2] == [sibling, existing]
    assert save_to(window, new)
    assert window.storage.index.root == new.index.root and new.index.content(ROOT) == new_before
    assert old.interactive_writes.submit(lambda *_: True, lambda *_: None) is None


def test_resource_sort_not_serialized_behind_unrelated_storage_prepare_lock(surface):
    s = surface
    path, moving, anchor = resource(s)
    # Represent the distinct storage-level RLock held by import media prep.
    # Unlike the SQLite test, the sort transaction itself can complete now.
    locked, release = Event(), Event()
    def hold():
        with s.storage.lock:
            locked.set()
            release.wait(3)
    thread = Thread(target=hold)
    thread.start()
    try:
        assert locked.wait(1)
        operation = resource_drop(s, path, anchor)
        assert wait_until(lambda: operation.state != 'awaiting_write', timeout=1)
        assert operation.state == 'committed' and not release.is_set() and thread.is_alive()
        order = ids(s)
        assert order.index(moving) + 1 == order.index(anchor)
    finally:
        release.set()
        thread.join(3)
