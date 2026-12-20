
"""Regression coverage through the existing gallery and deferred drag routes."""
import json
import sqlite3
from unittest.mock import Mock

from test_phase2_interaction import wait_for_write
import pytest
from PySide6.QtCore import QMimeData

from fluent_ui.components.drop_contract import DragSession, DropTarget, INTO, MOVE, RESOURCE_MIME
from test_phase2_interaction import surface, wait_until


def stream(index, parent):
    return [(entry['kind'], entry['id']) for entry in index.content(parent)]


def test_manage_arrange_moves_stable_ids_preserves_selection_and_skips_duplicate(surface, monkeypatch):
    gallery, index, parent = surface.g, surface.storage.index, surface.parent
    a, b, c = [('resource', index.resource(surface.paths[i])['id']) for i in (0, 1, 4)]
    node = ('node', surface.child)
    missing = ('resource', index.resource(surface.paths[2])['id'])
    index.set_order(parent, [a, node, b, missing, c])
    gallery.on_images_changed()
    assert wait_until(lambda: gallery._location_future is None and gallery.scroll_area.isEnabled())
    gallery.set_mode('manage')
    chosen = {surface.paths[1], surface.paths[4]}
    gallery.selected_keys = set(chosen)
    refresh = Mock(wraps=gallery.refresh_content_incremental)
    monkeypatch.setattr(gallery, 'refresh_content_incremental', refresh)
    # The real arrangement dropdown dispatches the same command as overflow.
    first, last = gallery.arrange_menu.actions()
    revision = index.catalog_revision
    first.trigger()
    wait_for_write(surface.storage)
    assert stream(index, parent) == [b, c, a, node, missing]
    assert gallery.selected_keys == chosen
    assert index.catalog_revision == revision + 1
    assert refresh.call_count == 1 and refresh.call_args.kwargs['parents'] == {parent}
    first.trigger()
    wait_for_write(surface.storage)
    assert stream(index, parent) == [b, c, a, node, missing]
    assert refresh.call_count == 1 and index.catalog_revision == revision + 1
    last.trigger()
    wait_for_write(surface.storage)
    assert stream(index, parent) == [a, node, missing, b, c]
    assert gallery.selected_keys == chosen and refresh.call_count == 2


def test_move_to_edge_mixed_scope_validation_and_write_failure_roll_back_together(surface):
    storage = surface.storage
    index = storage.index
    parent, child = surface.parent, surface.child
    resource = ('resource', index.resource(surface.paths[0])['id'])
    other = ('resource', index.resource(surface.paths[3])['id'])
    chosen_node = ('node', child)
    child_slot = ('node', storage.create_node('Leaf', child))
    resid = ('resource', index.resource(surface.paths[1])['id'])
    index.set_order(parent, [chosen_node, resid] + [item for item in stream(index, parent)
                                                     if item not in {chosen_node, resid}])
    index.set_order(child, [other, child_slot])
    groups = {parent: {chosen_node, resource}, child: {other}}
    original = {p: stream(index, p) for p in groups}
    revision = index.catalog_revision
    assert not storage.move_content_blocks_to_edge({parent: groups[parent], child: {('resource','gone')}}, front=False)
    assert index.catalog_revision == revision and {p: stream(index,p) for p in groups} == original
    assert child.isalnum() or '-' in child
    with index.connect(search=False) as db:
        db.execute(f"CREATE TRIGGER audit_block_second BEFORE UPDATE OF position ON content "
                   f"WHEN NEW.parent_id='{child}' BEGIN SELECT RAISE(ABORT,'blocked second stream'); END")
    with pytest.raises(sqlite3.IntegrityError, match='blocked second stream'):
        storage.move_content_blocks_to_edge(groups, front=False)
    assert index.catalog_revision == revision and {p: stream(index,p) for p in groups} == original
    with index.connect(search=False) as db:
        db.execute('DROP TRIGGER audit_block_second')
    assert storage.move_content_blocks_to_edge(groups, front=False) == {parent, child}
    assert stream(index, child) == [child_slot, other]
    assert stream(index, parent)[-2:] == [chosen_node, resource]
    assert index.catalog_revision == revision + 1


def test_chosen_membership_drop_reports_rollback_as_failed_not_committed(surface, monkeypatch):
    gallery, index = surface.g, surface.storage.index
    path, target, parent = surface.paths[0], surface.other, surface.parent
    identity = index.resource(path)['id']
    gallery.selected_keys = {path}
    feedback = Mock()
    monkeypatch.setattr(gallery, 'show_error', feedback)

    def choose_add():
        previous = getattr(gallery, '_drop_action_menu', None)
        mime = QMimeData()
        mime.setData(RESOURCE_MIME, json.dumps([path]).encode())
        session = DragSession(mime)
        assert session.commit(DropTarget(INTO, MOVE, target, target),
                              lambda _target, paths: gallery.request_resource_drop(
                                  paths, target, sources={path: parent}))
        assert session.operation.state == 'awaiting_choice'
        assert wait_until(lambda: getattr(gallery, '_drop_action_menu', None) is not previous)
        action = next(a for a in gallery._drop_action_menu.actions() if a.text().startswith('加入分类'))
        action.trigger()
        return session.operation

    assert target.isalnum() or '-' in target
    with index.connect(search=False) as db:
        db.execute(f"CREATE TRIGGER audit_assignment BEFORE INSERT ON content "
                   f"WHEN NEW.parent_id='{target}' BEGIN SELECT RAISE(ABORT,'blocked assignment'); END")
    failed = choose_add()
    assert failed.state == 'failed' and 'blocked assignment' in failed.error
    assert gallery.selected_keys == {path}
    assert not index.has_memberships([identity], target)
    assert index.has_memberships([identity], parent)
    feedback.assert_called_once()
    with index.connect(search=False) as db:
        db.execute('DROP TRIGGER audit_assignment')
    assert choose_add().state == 'committed'
    assert index.has_memberships([identity], target) and index.has_memberships([identity], parent)
    assert not gallery.selected_keys



@pytest.mark.parametrize("display_sort", ["manual", "name_asc"])
def test_arranged_category_sidebar_uses_its_existing_sort_mode(surface, display_sort):
    from PySide6.QtCore import Qt
    gallery, storage, parent = surface.g, surface.storage, surface.parent
    sibling = storage.create_node('Zulu', parent)
    index = storage.index
    before = stream(index, parent)
    ordinary = [entry for entry in before if entry[0] == 'resource']
    index.set_order(parent, [('node', surface.child), *ordinary, ('node', sibling)])
    gallery.on_images_changed()
    gallery.sidebar.refresh_list(node_id=parent)
    gallery.sidebar.set_display_sort(display_sort)
    assert wait_until(lambda: gallery._location_future is None and gallery.scroll_area.isEnabled())
    gallery.set_mode('manage')
    gallery.selected_keys = {sibling}
    tree = gallery.sidebar.tree
    row = tree._find_item(parent)
    row.setExpanded(False)
    assert gallery._move_selection_extreme(True)
    wait_for_write(storage)
    assert [entry[1] for entry in stream(index, parent) if entry[0] == 'node'] == [sibling, surface.child]
    expected = [sibling, surface.child] if display_sort == 'manual' else [surface.child, sibling]
    assert [row.child(i).data(0, Qt.UserRole) for i in range(row.childCount())] == expected
    assert not row.isExpanded() and gallery.selected_keys == {sibling}


def test_sidebar_node_drop_uses_shared_commit_result(surface, monkeypatch):
    from PySide6.QtCore import QPoint
    from fluent_ui.components.drop_contract import NODE_MIME
    tree = surface.g.sidebar.tree
    feedback = Mock()
    monkeypatch.setattr(surface.g, 'show_error', feedback)

    def drop():
        mime = QMimeData()
        mime.setData(NODE_MIME, json.dumps([surface.child]).encode())
        session = DragSession(mime)
        tree._drag_session = session
        try:
            accepted = tree.commit_target(
                DropTarget(INTO, MOVE, surface.other, surface.other), mime, QPoint())
            wait_for_write(surface.storage)
            return accepted, session.operation.state
        finally:
            tree._drag_session = None

    move = surface.storage.index.move_nodes
    def reject(*_args, **_kwargs):
        raise ValueError('target was removed')
    monkeypatch.setattr(surface.storage.index, 'move_nodes', reject)
    assert drop() == (True, 'rejected')  # OS drop admitted; transaction refused
    assert ('node', surface.child) in stream(surface.storage.index, surface.parent)
    feedback.assert_called_once()
    monkeypatch.setattr(surface.storage.index, 'move_nodes', move)
    assert drop() == (True, 'committed')
    assert ('node', surface.child) in stream(surface.storage.index, surface.other)


def test_sidebar_resource_drop_rejects_same_parent_in_sorted_view(surface):
    from PySide6.QtCore import QPoint
    tree = surface.g.sidebar.tree
    mime = QMimeData()
    mime.setData(RESOURCE_MIME, json.dumps([surface.paths[0]]).encode())
    surface.g.content_sort = 'name_asc'
    session = DragSession(mime)
    tree._drag_session = session
    try:
        assert not tree.commit_target(
            DropTarget(INTO, MOVE, surface.parent, surface.parent), mime, QPoint())
        assert session.operation.state == 'rejected'
    finally:
        tree._drag_session = None
