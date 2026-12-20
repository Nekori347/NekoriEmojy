"""Regression of membership changes, not image-file operations."""
from contextlib import contextmanager
from unittest.mock import Mock

import pytest
import sqlite3

from test_library_baseline import storage_at
from test_phase2_interaction import surface
from services.library_index import ROOT


def test_append_and_move_touch_only_exact_memberships(tmp_path, monkeypatch):
    storage = storage_at(tmp_path)
    index = storage.index
    source = index.create_node('Source')
    target = index.create_node('Target')
    child = index.create_node('Child', target)
    # Existing rows include nested nodes and 180 resource pairs. Use catalog
    # registration directly to isolate DB costs from image IO.
    ids = [index.register(index.root / 'images' / f'{i}.png') for i in range(183)]
    index.assign_memberships(ids[:180], source)
    index.assign_memberships(ids[:180], target)
    def slots(parent):
        with index.connect() as db:
            return list(map(tuple, db.execute(
                'SELECT resource_id,node_id,position FROM content WHERE parent_id=? ORDER BY position', (parent,))))

    before_source = slots(source)
    before_target = index.content(target)
    rows = []
    original_connect = index.connect

    @contextmanager
    def tracked(*args, **kwargs):
        with original_connect(*args, **kwargs) as db:
            yield db
            rows.append(db.total_changes)

    monkeypatch.setattr(index, 'connect', tracked)
    existing, fresh = ids[0], ids[180]
    rev = index.catalog_revision
    assert index.assign_memberships([existing], target, detailed=True) == (0, (existing,), frozenset())
    assert rows == [0]
    assert index.catalog_revision == rev
    rows.clear()
    assert index.assign_memberships([fresh], target, detailed=True) == (1, (fresh,), frozenset({target}))
    assert rows == [1]
    assert index.content(target)[:-1] == before_target
    assert index.content(target)[0]['id'] == child
    rows.clear()
    assert index.assign_memberships([existing], target, copy=False, sources={existing:source}, detailed=True) == (
        0, (existing,), frozenset({source}))
    assert rows == [1]
    assert slots(source) == before_source[1:]
    assert index.content(target)[:-1] == before_target
    assert all(entry['id'] in ids for entry in index.content(ROOT) if entry['kind'] == 'resource')
    # Positioned assign resolving to the original mixed order is a no-op.
    rows.clear()
    assert index.assign_memberships([fresh], target, position=len(before_target), detailed=True)[2] == frozenset()
    assert rows == [0]


def test_late_source_failure_rolls_back_target_and_earlier_source(tmp_path):
    index = storage_at(tmp_path).index
    source, target = (index.create_node(name) for name in ('Source','Target'))
    first, later = (index.register(index.root / 'images' / f'{n}.png') for n in range(2))
    index.assign_memberships([first,later], source)
    with index.connect(search=False) as db:
        db.execute(f"""CREATE TRIGGER failure BEFORE DELETE ON content
                    WHEN old.parent_id='{source}' AND old.resource_id='{later}'
                    BEGIN SELECT RAISE(ABORT, 'controlled source failure'); END""")
    revision = index.catalog_revision
    with pytest.raises(sqlite3.IntegrityError, match='controlled source failure'):
        index.assign_memberships([first,later], target, copy=False, source=source, detailed=True)
    assert [entry['id'] for entry in index.content(source)] == [first,later]
    assert index.content(target) == []
    assert index.catalog_revision == revision


def test_existing_target_ui_duplicate_skips_refresh_move_updates_source(surface, monkeypatch):
    s = surface
    path = s.paths[0]
    info = s.storage.index.resource(path)
    assert s.storage.move_resources_to([path], s.other) == 1
    old = s.g.refresh_content_incremental
    refresh = Mock(wraps=old)
    tree = Mock(wraps=s.g.sidebar.sync_nodes)
    monkeypatch.setattr(s.g, 'refresh_content_incremental', refresh)
    monkeypatch.setattr(s.g.sidebar, 'sync_nodes', tree)
    s.g._select_single(path)
    s.g.assign_resources([path], s.other, copy=True, source_node=s.parent)
    refresh.assert_not_called()
    tree.assert_not_called()
    assert not s.g.get_selected_paths()
    s.g._select_single(path)
    s.g.assign_resources([path], s.other, copy=False, source_node=s.parent)
    assert refresh.call_count == 1 and tree.call_count == 1
    assert refresh.call_args.kwargs['parents'] == {s.parent}
    assert not s.g.get_selected_paths()
    assert all(entry.get('path') != path for entry in s.g._entries)
    assert any(entry['id'] == info['id'] for entry in s.storage.index.content(s.other))

