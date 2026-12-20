"""Qt drop receivers must report the actual tag operation outcome."""
import json
import sqlite3
from time import monotonic

import pytest

from test_phase2_interaction import surface, settle, wait_until

from PySide6.QtCore import QPointF, Qt, QMimeData, QTimer
from PySide6.QtGui import QDragEnterEvent, QDragMoveEvent, QDropEvent
from PySide6.QtWidgets import QApplication

from fluent_ui.components import dialogs
from fluent_ui.components.drop_contract import (
    DragOperation, RESOURCE_MIME, TAG_MIME, prepare_drag,
)
from services import send_sound


@pytest.fixture
def tag_surface(surface):
    yield surface
    lane = getattr(surface.storage, "interactive_writes", None)
    if lane is not None:
        lane.close()


def _dispatch(widget, point, mime_type, values):
    mime = QMimeData()
    mime.setData(mime_type, json.dumps(values).encode())
    operation = prepare_drag(mime)
    actions = Qt.CopyAction | Qt.MoveAction
    enter = QDragEnterEvent(point, actions, mime, Qt.LeftButton, Qt.NoModifier)
    QApplication.sendEvent(widget, enter)
    assert enter.isAccepted()
    move = QDragMoveEvent(point, actions, mime, Qt.LeftButton, Qt.NoModifier)
    QApplication.sendEvent(widget, move)
    assert move.isAccepted()
    drop = QDropEvent(QPointF(point), actions, mime, Qt.LeftButton, Qt.NoModifier)
    QApplication.sendEvent(widget, drop)
    return operation, drop.isAccepted()


@pytest.mark.parametrize('entry,outcome', [
    (entry, outcome)
    for entry in ('tree', 'icon', 'category', 'image', 'chip')
    for outcome in ('committed', 'unchanged', 'failed', 'cancelled', 'rejected')
    if (outcome != 'cancelled' or entry in ('tree', 'icon', 'category'))
    and (outcome != 'rejected' or entry != 'chip')
])
def test_tag_drop_receipt_matches_real_write(tag_surface, monkeypatch, entry, outcome):
    s = tag_surface
    g = s.g
    tag = 'AuditTag'
    assert g.tag_model.create(tag) is None

    confirm = []
    errors = []
    sounds = []
    monkeypatch.setattr(dialogs, 'confirm',
                        lambda *a, **kw: (confirm.append(a), outcome != 'cancelled')[1])
    monkeypatch.setattr(g, 'show_error', lambda *args: errors.append(args))
    monkeypatch.setattr(send_sound, 'flush_operation_sound', lambda op: sounds.append(op.id))

    if entry == 'tree':
        tree = g.sidebar.tree
        node = tree._find_item(s.parent)
        tree.scrollToItem(node)
        widget, point = tree.viewport(), tree.visualItemRect(node).center()
        affected = s.paths
    elif entry == 'icon':
        s.config.set('sidebar_mode', 'categorized_icons')
        g.sidebar.apply_presentation()
        settle(s.app)
        canvas = g.sidebar.icons.canvas
        i = next(i for i, item in enumerate(canvas.items) if item[0] == s.parent)
        widget, point = canvas, canvas.rects[i].center()
        affected = s.paths
    elif entry in ('category', 'image'):
        i, item = next((i, row) for i, row in enumerate(g._entries)
                       if (entry == 'category' and row['kind'] == 'node' and row['id'] == s.child)
                       or (entry == 'image' and row['kind'] == 'resource'
                           and row['path'] == s.paths[0]))
        assert item['kind'] == ('node' if entry == 'category' else 'resource')
        widget, point = g.grid_container, g.renderer.index.rects[i].center()
        affected = [s.paths[3] if entry == 'category' else s.paths[0]]
    else:
        g.apply_tags([s.paths[0]], [tag])
        widget = g.tag_panel.flow
        assert wait_until(lambda: any(item.name == tag for item in widget._items))
        i = next(i for i, item in enumerate(widget._items) if item.name == tag)
        point = widget._rects[i].center()
        affected = [s.paths[1]]

    if outcome == 'unchanged':
        s.storage.apply_tags(affected, [tag])

    index = s.storage.index
    if outcome == 'failed':
        with index.connect(search=False) as db:
            db.execute("CREATE TRIGGER test_tag_rollback BEFORE UPDATE OF tags ON resources "
                       "WHEN NEW.tags LIKE '%AuditTag%' BEGIN SELECT RAISE(ABORT, 'test failure'); END")
    attempts = []
    apply = index.edit_tags

    def edit_tags(*args, **kwargs):
        attempts.append(kwargs)
        return apply(*args, **kwargs)

    monkeypatch.setattr(index, 'edit_tags', edit_tags)
    changes = []
    s.storage.tags_changed.connect(changes.append)
    revision = index.catalog_revision
    refreshes = []
    refresh = g.refresh_content_incremental

    def refresh_content(**kwargs):
        refreshes.append(kwargs['reason'])
        return refresh(**kwargs)

    monkeypatch.setattr(g, 'refresh_content_incremental', refresh_content)
    mime_type = RESOURCE_MIME if entry == 'chip' else TAG_MIME
    payload = affected if entry == 'chip' else ['StaleTag' if outcome == 'rejected' else tag]
    operation, accepted = _dispatch(widget, point, mime_type, payload)
    queued = outcome not in ('cancelled', 'rejected')
    assert operation.state == ('awaiting_write' if queued else outcome)
    assert accepted is queued
    assert not changes and not refreshes and not sounds
    assert wait_until(lambda: operation.state == outcome)
    assert len(attempts) == int(queued)
    assert changes == ([frozenset([tag])] if outcome == 'committed' else [])
    assert index.catalog_revision == revision + (outcome == 'committed')
    assert len(confirm) == int(entry in ('tree', 'icon', 'category') and outcome != 'rejected')
    assert len(errors) == int(outcome == 'failed')
    assert len(sounds) == int(outcome == 'committed')
    assert len(refreshes) == int(outcome == 'committed')
    assert all((tag in s.storage.resource_of(path)['tags']) ==
               (outcome in ('committed', 'unchanged')) for path in affected)


def test_legacy_notification_only_drop_still_accepts_none():
    operation = DragOperation('legacy-notification-only')
    notifications = []
    assert operation.complete(lambda: notifications.append('files_dropped'))
    assert operation.state == 'committed'
    assert notifications == ['files_dropped']

@pytest.mark.parametrize('disposition', ['commit', 'cancel', 'tag_removed', 'scope_changed'])
def test_category_tag_write_under_lock_keeps_qt_responsive(tag_surface, monkeypatch, disposition):
    s = tag_surface
    g = s.g
    g.tag_model.create('AuditTag')
    monkeypatch.setattr(dialogs, 'confirm', lambda *args, **kwargs: True)
    monkeypatch.setattr(g, 'show_error', lambda *args: None)
    tree = g.sidebar.tree
    node = tree._find_item(s.parent)
    tree.scrollToItem(node)
    settle(s.app)
    point = tree.visualItemRect(node).center()
    ticks = []
    heartbeat = QTimer()
    heartbeat.timeout.connect(lambda: ticks.append(monotonic()))
    heartbeat.start(10)
    # Use rollback in a finally block even if a receiver assertion fails.
    blocker = sqlite3.connect(str(s.storage.index.path), timeout=1, check_same_thread=False)
    blocker.execute('BEGIN IMMEDIATE')
    breaker = None
    try:
        # Even if a future regression made the write synchronous, SQLite would
        # see a release after ~650ms instead of blocking the runner for 30s.
        from threading import Timer
        breaker = Timer(.65, blocker.rollback)
        breaker.daemon = True
        breaker.start()
        before = monotonic()
        op, accepted = _dispatch(tree.viewport(), point, TAG_MIME, ['AuditTag'])
        elapsed = monotonic() - before
        breaker.cancel()
        assert elapsed < .4
        assert accepted and op.state == 'awaiting_write'
        assert wait_until(lambda: len(ticks) >= 6 and op.state == 'awaiting_write')
        assert 'AuditTag' not in s.storage.resource_of(s.paths[0])['tags']
        if disposition == 'cancel':
            op.cancel('test_while_waiting')
            assert op.state == 'awaiting_write'
            assert wait_until(lambda: op.state == 'cancelled')
        elif disposition == 'tag_removed':
            tag_order = json.dumps([name for name in g.tag_model.names() if name != 'AuditTag'])
            blocker.execute("UPDATE library_meta SET value=? WHERE key='tag_order'", (tag_order,))
        elif disposition == 'scope_changed':
            resource_id = s.storage.resource_of(s.paths[3])['id']
            blocker.execute("DELETE FROM content WHERE parent_id=? AND resource_id=?",
                            (s.child, resource_id))
        blocker.commit()
    finally:
        if breaker is not None:
            breaker.cancel()
            breaker.join()
        blocker.close()
        heartbeat.stop()
    result = {'commit': 'committed', 'cancel': 'cancelled', 'tag_removed': 'rejected',
              'scope_changed': 'rejected'}[disposition]
    assert wait_until(lambda: op.state == result)
    assert ('AuditTag' in s.storage.resource_of(s.paths[0])['tags']) is (disposition == 'commit')


def test_late_tag_projection_never_reads_or_writes_the_catalog_on_gui(tag_surface, monkeypatch):
    from threading import Event, Thread

    s = tag_surface
    g = s.g
    # Explicit manual order wins; imported/legacy tag metadata can arrive
    # after the view did its earlier read. Both may coexist.
    s.storage.set_tag_order(['ManualZ', 'ManualA'])
    g.tag_model.reload()
    s.storage.apply_tags([s.paths[0]], ['LatentZ'])
    s.storage.apply_tags([s.paths[3]], ['LatentA'])
    entered, release = Event(), Event()

    def hold():
        with sqlite3.connect(str(s.storage.index.path), timeout=1) as blocker:
            blocker.execute('BEGIN IMMEDIATE')
            entered.set()
            release.wait(.65)

    locker = Thread(target=hold, daemon=True)
    locker.start()
    assert entered.wait(1)
    written = []
    persist = s.storage.set_tag_order
    monkeypatch.setattr(s.storage, 'set_tag_order',
                        lambda names: (written.append(list(names)), persist(names))[1])
    try:
        before = monotonic()
        g._rebuild_tag_panel(usage=({'LatentZ': 1}, {'LatentA': 1, 'LatentZ': 1}))
        elapsed = monotonic() - before
        assert elapsed < .35
        assert not written
        assert not release.is_set() and locker.is_alive()
        assert g.tag_model.visible() == ['ManualZ', 'ManualA', 'LatentZ']
        assert g.tag_model.order() == ['ManualZ', 'ManualA', 'LatentA', 'LatentZ']
        # Another view still uses one deterministic order, not first-visited
        # append order. An inferred tag that loses every use does not linger.
        g._rebuild_tag_panel(usage=({'LatentA': 1}, {'LatentA': 1, 'LatentZ': 1}))
        assert g.tag_model.visible() == ['ManualZ', 'ManualA', 'LatentA']
        g._rebuild_tag_panel(usage=({'LatentA': 1}, {'LatentA': 1}))
        assert g.tag_model.order() == ['ManualZ', 'ManualA', 'LatentA']
        assert s.storage.tag_order() == ['ManualZ', 'ManualA']
    finally:
        release.set()
        locker.join()

    assert g.tag_model.reorder(['LatentA'], 'ManualZ')
    assert s.storage.tag_order() == ['LatentA', 'ManualZ', 'ManualA']
    assert written == [['LatentA', 'ManualZ', 'ManualA']]


def test_discovered_legacy_tag_can_be_applied_without_materializing_order(tag_surface):
    s = tag_surface
    g = s.g
    s.storage.set_tag_order([])
    g.tag_model.reload()
    s.storage.apply_tags([s.paths[0]], ['LegacyTag'])
    g._rebuild_tag_panel(usage=({'LegacyTag': 1}, {'LegacyTag': 1}))
    assert s.storage.tag_order() == []
    flow = g.tag_panel.flow
    i = next(i for i, item in enumerate(flow._items) if item.name == 'LegacyTag')
    operation, accepted = _dispatch(flow, flow._rects[i].center(), RESOURCE_MIME, [s.paths[1]])
    assert accepted
    assert wait_until(lambda: operation.state not in ('dragging', 'committing', 'awaiting_write'))
    assert operation.state == 'committed'
    assert 'LegacyTag' in s.storage.resource_of(s.paths[1])['tags']
    assert s.storage.tag_order() == []
