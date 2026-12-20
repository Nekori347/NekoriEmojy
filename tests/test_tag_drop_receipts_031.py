"""Qt drop receivers must report the actual tag operation outcome."""
import json
import sqlite3

import pytest

from test_phase2_interaction import surface, settle, wait_until

from PySide6.QtCore import QPointF, Qt, QMimeData
from PySide6.QtGui import QDragEnterEvent, QDragMoveEvent, QDropEvent
from PySide6.QtWidgets import QApplication

from fluent_ui.components import dialogs
from fluent_ui.components.drop_contract import (
    DragOperation, RESOURCE_MIME, TAG_MIME, prepare_drag,
)
from services import send_sound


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
def test_tag_drop_receipt_matches_real_write(surface, monkeypatch, entry, outcome):
    s = surface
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
                       if (row['kind'] == 'node' and row['id'] == s.child)
                       or (entry == 'image' and row['kind'] == 'resource'
                           and row['path'] == s.paths[0]))
        if entry == 'image' and item['kind'] != 'resource':
            i, item = next((i, row) for i, row in enumerate(g._entries)
                           if row['kind'] == 'resource' and row['path'] == s.paths[0])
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

    writes = []
    apply = s.storage.apply_tags

    def apply_tags(resources, tags, mode):
        writes.append((resources, tags, mode))
        if outcome == 'failed':
            raise sqlite3.OperationalError('synthetic tag write error')
        return apply(resources, tags, mode)

    monkeypatch.setattr(s.storage, 'apply_tags', apply_tags)
    refreshes = []
    refresh = g.refresh_content_incremental

    def refresh_content(**kwargs):
        refreshes.append(kwargs['reason'])
        return refresh(**kwargs)

    monkeypatch.setattr(g, 'refresh_content_incremental', refresh_content)
    mime_type = RESOURCE_MIME if entry == 'chip' else TAG_MIME
    payload = affected if entry == 'chip' else ['StaleTag' if outcome == 'rejected' else tag]
    operation, accepted = _dispatch(widget, point, mime_type, payload)
    assert operation.state == outcome
    assert accepted is (outcome in ('committed', 'unchanged'))
    assert len(writes) == int(outcome not in ('cancelled', 'rejected'))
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