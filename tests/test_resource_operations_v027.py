import json
import threading
from pathlib import Path
from zipfile import ZipFile

from PySide6.QtGui import QDesktopServices
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QFileDialog
import pytest

from services.library_switch import busy_reason
from test_phase2_interaction import surface


def wait_for(predicate):
    for _ in range(500):
        if predicate():
            return
        QTest.qWait(10)
    assert predicate()


def test_gallery_deletes_off_thread_and_refreshes_only_success(surface, monkeypatch):
    storage, gallery = surface.storage, surface.g
    success, denied = surface.paths[:2]
    ids = storage.index.resource_ids([success, denied])
    storage.index.add_membership(ids[0], surface.other)
    entered, release = threading.Event(), threading.Event()
    calls = []

    def recycle(path, root):
        calls.append((path, threading.get_ident()))
        entered.set()
        assert release.wait(10)
        if path == denied:
            raise OSError('recycle denied')
        Path(path).unlink()

    monkeypatch.setattr('services.recycle_bin.recycle_file', recycle)
    monkeypatch.setattr('fluent_ui.components.dialogs.confirm', lambda *a, **kw: True)
    monkeypatch.setattr(storage, '_load_hashes', lambda: pytest.fail('deletion reloaded hashes'))
    sync = storage._get_sync_key_index()
    sync['unpersisted-key'] = Path(success).name
    storage._hashes_cache['alias'] = Path(success).name
    gallery._delete_resource_ids(ids)
    try:
        wait_for(entered.is_set)
        assert gallery._delete_worker is not None
        assert busy_reason(type('Window', (), {'storage': storage, 'gallery_interface': gallery})())
        assert gallery.feedback_host.named_tasks['delete_resources']['total'] == 2
        gallery.set_node(surface.other)
        assert any(entry['id'] == ids[0] for entry in gallery._entries)
    finally:
        release.set()
    wait_for(lambda: gallery._delete_worker is None)
    assert {path for path, _ in calls} == {success, denied}
    assert all(thread != threading.get_ident() for _, thread in calls)
    assert gallery._entries == []
    assert storage.index.resource(ids[0]) is None
    assert storage.index.resource(ids[1]) is not None and Path(denied).is_file()
    assert Path(success).name not in sync.values()
    assert Path(success).name not in storage._hashes_cache.values()
    assert sync is storage._get_sync_key_index()


def test_database_failure_retains_missing_resource_and_feature_record(surface, monkeypatch):
    storage = surface.storage
    path = surface.paths[0]
    key = storage._resource_id(path)
    monkeypatch.setattr('services.recycle_bin.recycle_file', lambda path, _: Path(path).unlink())
    original = storage.index.forget_resource

    def fail_after_sql(*args, **kwargs):
        original(*args, **kwargs)
        raise OSError('catalog write failed')

    monkeypatch.setattr(storage.index, 'forget_resource', fail_after_sql)
    result = storage.delete_images_batch([path], expected_ids=[key])
    assert result['failed'] == 1 and result['deleted'] == 0 and result['removed_paths'] == []
    assert storage.index.resource(key)['status'] == 'missing'
    with storage.index.connect() as db:
        assert db.execute('SELECT md5 FROM image_features WHERE image_path=?', (Path(path).name,)).fetchone()


def test_delete_keeps_dedup_pointing_to_other_retained_copy(surface, monkeypatch):
    storage = surface.storage
    source = str(surface.tmp/'alpha.png')
    original = surface.paths[0]
    storage.import_context.duplicate_resolver = lambda *_: 'keep'
    copy, duplicate = storage.save_file(source)
    storage.import_context.duplicate_resolver = None
    assert copy != original and not duplicate
    sync = storage._get_sync_key_index()
    monkeypatch.setattr('services.recycle_bin.recycle_file', lambda path, _: Path(path).unlink())
    assert storage.delete_images_batch([copy])['deleted'] == 1
    assert storage._get_sync_key_index() is sync
    assert storage.save_file(source) == (original, True)


def test_delete_during_index_build_does_not_republish_removed_file(surface, monkeypatch):
    from services import hasher

    storage = surface.storage
    path = surface.paths[0]
    filename = Path(path).name
    entered, release = threading.Event(), threading.Event()
    with storage.index.connect() as db:
        db.execute('UPDATE image_features SET sync_key=NULL WHERE image_path=?', (filename,))
    storage._sync_key_index = None
    compute = hasher.compute_sync_key

    def delayed(candidate):
        key = compute(candidate)
        if Path(candidate).name == filename:
            entered.set()
            release.wait(10)
        return key

    monkeypatch.setattr(hasher, 'compute_sync_key', delayed)
    monkeypatch.setattr('services.recycle_bin.recycle_file', lambda path, _: Path(path).unlink())
    builder = threading.Thread(target=storage._get_sync_key_index)
    builder.start()
    try:
        assert entered.wait(5)
        assert storage.delete_images_batch([path])['deleted'] == 1
    finally:
        release.set()
        builder.join(10)
    assert not builder.is_alive()
    assert filename not in storage._get_sync_key_index().values()
    with storage.index.connect() as db:
        assert db.execute('SELECT 1 FROM image_features WHERE image_path=?', (filename,)).fetchone() is None


@pytest.mark.parametrize('partial', [False, True])
def test_sidebar_export_writes_subtree_and_one_open_folder_action(surface, monkeypatch, partial):
    storage, sidebar = surface.storage, surface.g.sidebar
    grandchild = storage.create_node('Grandchild', surface.child)
    identifier = storage._resource_id(surface.paths[0])
    for parent in (surface.child, grandchild, surface.other):
        storage.index.add_membership(identifier, parent)
    storage.set_node_icon(grandchild, str(surface.tmp/'alpha.png'))
    if not partial:
        storage.index.remove_membership(storage._resource_id(surface.paths[2]), surface.parent)
    destination = surface.tmp/'exported'
    destination.mkdir()
    monkeypatch.setattr(QFileDialog, 'getExistingDirectory', lambda *a: str(destination))
    opened = []
    monkeypatch.setattr(QDesktopServices, 'openUrl', lambda url: opened.append(url.toLocalFile()))
    sidebar.export_node(surface.parent)
    with ZipFile(destination/'Parent.zip') as archive:
        manifest = json.loads(archive.read('manifest.json'))
        catalog = json.loads(archive.read('catalog.json'))
        categories = {entry['name']: entry for entry in catalog['categories']}
        assert set(categories) == {'Parent', 'Parent / Child', 'Parent / Child / Grandchild'}
        assert categories['Parent / Child / Grandchild']['icon']
        refs = {item['ref'] for item in categories.values()}
        assert sum(set(asset['category_refs']) == refs for asset in catalog['resources']) == 1
        assert sum(name.startswith('assets/') for name in archive.namelist()) == manifest['counts']['assets']
    completed = [item for item in surface.g.feedback_host.notices if item[0] == '导出完成']
    assert len(completed) == 1 and bool(manifest['skipped']) == partial
    _, content, _, action, label = completed[0]
    assert label == '打开所在文件夹' and str(destination/'Parent.zip') in content
    action()
    assert list(map(Path, opened)) == [destination]
