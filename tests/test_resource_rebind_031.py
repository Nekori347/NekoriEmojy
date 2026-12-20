from pathlib import Path
from time import time_ns

from PIL import Image
from PySide6.QtWidgets import QFileDialog
from unittest.mock import Mock

from test_phase2_interaction import surface, wait_until


def test_external_gallery_rebind_preserves_identity_and_warm_recent(surface, monkeypatch):
    s, g = surface, surface.g
    old = Path(s.paths[0])
    identity = s.storage.index.resource(str(old))['id']
    index = s.storage.index
    s.storage.record_resource_usage([identity], used_at=time_ns())
    g._set_resource_lens('recent')
    assert wait_until(lambda: g._recent_future is None and g._recent_ids == (identity,))
    previous_count = len(index.resources())
    prior_order = index.content(s.parent)
    prior = index.resource_by_id(identity)
    s.storage._hashes_cache['uncataloged-alias'] = prior['filename']
    with index.connect() as db:
        usage = tuple(db.execute('SELECT * FROM resource_usage WHERE resource_id=?', (identity,)).fetchone())
    old.unlink()
    new = s.tmp / 'replacement.jpg'
    Image.new('RGB', (21, 19), 'purple').save(new)
    monkeypatch.setattr(QFileDialog, 'getOpenFileName', lambda *_: (str(new), ''))
    error = Mock()
    monkeypatch.setattr(g, 'show_error', error)
    g.rebind_resource(str(old))
    error.assert_not_called()
    assert 'uncataloged-alias' not in s.storage._hashes_cache
    after = index.resource_by_id(identity)
    target = index.absolute_path(after)
    assert Path(target).is_file() and new.is_file()
    assert Path(target).suffix == '.png'
    with Image.open(target) as rebound:
        assert rebound.format == 'PNG' and rebound.size == (21, 19)
    assert index.content(s.parent) == prior_order and len(index.resources()) == previous_count
    for field in ('id', 'filename', 'display_name', 'tags', 'library_added_seq'):
        assert after[field] == prior[field]
    with index.connect() as db:
        assert tuple(db.execute('SELECT * FROM resource_usage WHERE resource_id=?', (identity,)).fetchone()) == usage
    assert wait_until(lambda: g._recent_future is None and [e.get('path') for e in g._entries] == [target])
    assert s.storage.get_recent_images() == [target]


def test_external_rebind_rolls_back_file_and_catalog_on_rejected_update(surface, monkeypatch):
    s, g = surface, surface.g
    old = Path(s.paths[2])
    index = s.storage.index
    before = index.resource(str(old))
    count = len(index.resources())
    media = set(Path(s.storage.images_dir).iterdir())
    with index.connect(search=False) as db:
        db.execute("CREATE TRIGGER fail_rebind BEFORE UPDATE OF relative_path ON resources "
                   "BEGIN SELECT RAISE(ABORT, 'controlled rebind rollback'); END")
    new = s.tmp / 'replacement.png'
    Image.new('RGB', (20, 22), 'purple').save(new)
    monkeypatch.setattr(QFileDialog, 'getOpenFileName', lambda *_: (str(new), ''))
    error = Mock()
    monkeypatch.setattr(g, 'show_error', error)
    g.rebind_resource(str(old))
    assert 'controlled rebind rollback' in error.call_args.args[1]
    assert index.resource_by_id(before['id']) == before and len(index.resources()) == count
    assert new.is_file() and set(Path(s.storage.images_dir).iterdir()) == media
