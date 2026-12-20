"""Integration checks for the committed tag delta, using temporary libraries."""
import sqlite3

import pytest

from fluent_ui.components import dialogs
from test_phase2_interaction import surface, wait_until


def revisions(index):
    return index.catalog_revision, index.search_revision, index.recent_revision


def test_real_tag_panel_replaces_and_deletes_cached_gallery_tags(surface, monkeypatch):
    gallery, storage = surface.g, surface.storage
    panel = gallery.tag_panel
    path = surface.paths[0]
    identity = storage.resource_of(path)['id']
    assert wait_until(lambda: 'Cat' in gallery.tag_model.names())
    results = []
    panel.tags_changed.connect(results.append)
    get_entry = lambda: next(row for row in gallery._entries if row.get('path') == path)
    assert get_entry()['tags'] == 'Cat'
    monkeypatch.setattr(dialogs, 'prompt_text', lambda *args, **kwargs: ('NewTag', True))
    panel._rename('Cat')
    assert results == [(identity,)]
    assert get_entry()['tags'] == 'NewTag'
    assert storage.get_image_keywords(path) == 'NewTag'
    assert storage.tag_order() == ['NewTag']
    monkeypatch.setattr(dialogs, 'confirm', lambda *args, **kwargs: True)
    panel._delete(['NewTag'])
    assert results == [(identity,), (identity,)]
    assert get_entry()['tags'] == ''
    assert storage.get_image_keywords(path) == ''
    assert storage.tag_order() == []
    assert get_entry()['id'] == identity


def test_tag_batch_rolls_back_and_repeated_add_is_noop(surface):
    storage, index = surface.storage, surface.storage.index
    ids = [index.resource(path)['id'] for path in surface.paths[:2]]
    with index.connect(search=False) as db:
        db.execute("CREATE TRIGGER test_fail_tag_update BEFORE UPDATE OF tags ON resources "
                   "WHEN NEW.tags='Bulk' BEGIN SELECT RAISE(ABORT,'test failure'); END")
    original = revisions(index)
    with pytest.raises(sqlite3.IntegrityError):
        storage.edit_resource_tags(ids, add=['Bulk'])
    assert revisions(index) == original
    assert [index.resource_by_id(i)['tags'] for i in ids] == ['Cat', '']
    with index.connect(search=False) as db:
        db.execute('DROP TRIGGER test_fail_tag_update')
    assert storage.edit_resource_tags(ids, add=['Bulk'], remove=['Cat']) == tuple(ids)
    assert revisions(index) == tuple(x+1 for x in original)
    assert [index.resource_by_id(i)['tags'] for i in ids] == ['Bulk', 'Bulk']
    assert storage.apply_tags(ids, ['Bulk']) == ()
    assert revisions(index) == tuple(x+1 for x in original)


def test_tag_rename_order_failure_rolls_back_resource_edit(surface, monkeypatch):
    gallery, storage = surface.g, surface.storage
    panel, index = gallery.tag_panel, storage.index
    assert wait_until(lambda: 'Cat' in gallery.tag_model.names())
    # Projection no longer persists a manual order. Set up an actual manual
    # order to test rolling back its update, not failure to discover a tag.
    storage.set_tag_order(['Cat'])
    gallery.tag_model.reload()
    with index.connect(search=False) as db:
        db.execute("CREATE TRIGGER test_fail_order BEFORE UPDATE ON library_meta "
                   "WHEN NEW.key='tag_order' BEGIN SELECT RAISE(ABORT,'test failure'); END")
    before = revisions(index)
    changes, errors = [], []
    panel.tags_changed.connect(changes.append)
    panel.message_requested.connect(lambda *values: errors.append(values))
    monkeypatch.setattr(gallery, 'show_error', lambda *values: None)
    monkeypatch.setattr(dialogs, 'prompt_text', lambda *args, **kwargs: ('NewTag', True))
    panel._rename('Cat')
    assert not changes and errors[-1][-1]
    assert storage.get_image_keywords(surface.paths[0]) == 'Cat'
    assert gallery.tag_model.names() == storage.tag_order() == ['Cat']
    assert revisions(index) == before


def test_noop_tag_drop_does_not_refresh_gallery(surface, monkeypatch):
    gallery, storage = surface.g, surface.storage
    assert wait_until(lambda: 'Cat' in gallery.tag_model.names())
    calls = []
    monkeypatch.setattr(gallery, 'refresh_content_incremental', lambda **kw: calls.append(kw))
    identity = storage.resource_of(surface.paths[0])['id']
    before = revisions(storage.index)
    assert gallery.apply_tags([identity], ['Cat']) == ()
    assert not calls
    assert revisions(storage.index) == before
