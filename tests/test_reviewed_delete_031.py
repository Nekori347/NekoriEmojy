"""Real offscreen gallery/similarity routes with filesystem and SQL isolated."""
from pathlib import Path
from unittest.mock import Mock

import pytest
from PIL import Image
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest

from fluent_ui.components import dialogs
from fluent_ui.views.similarity_view import SimilarityDialog
from services import recycle_bin
from services.i18n import t
from test_management_mode import management
from test_phase2_interaction import wait_until


def _sandbox_recycle(monkeypatch, storage):
    root = Path(storage.library_root).resolve()

    def move(path, library_root):
        source = Path(path).resolve()
        assert root == Path(library_root).resolve() and source.is_relative_to(root)
        source.rename(source.with_name(source.name + '.recycled'))

    recycle = Mock(side_effect=move)
    monkeypatch.setattr(recycle_bin, 'recycle_file', recycle)
    return recycle


def _resource(storage, path):
    return storage.index.resource(path)['id']


@pytest.mark.parametrize('restored_at', ('confirmation', 'catalogue_write'))
def test_index_only_gallery_confirmation_never_recycles_a_restored_file(management, monkeypatch, restored_at):
    gallery, storage, parent, _, paths, _ = management
    path = Path(paths[0])
    resource_id = _resource(storage, str(path))
    content = path.read_bytes()
    path.unlink()

    def confirm(*args, **kwargs):
        assert t('只删除索引记录，磁盘文件不会被改动。') in kwargs['hint']
        if restored_at == 'confirmation':
            path.write_bytes(content)
        return True

    if restored_at == 'catalogue_write':
        forget = storage._forget_resource

        def restore_before_write(*args, **kwargs):
            path.write_bytes(content)
            return forget(*args, **kwargs)

        monkeypatch.setattr(storage, '_forget_resource', restore_before_write)
    monkeypatch.setattr(dialogs, 'confirm', confirm)
    notice = Mock()
    monkeypatch.setattr(gallery.feedback_host, 'notice', notice)
    recycle = _sandbox_recycle(monkeypatch, storage)
    gallery._delete_resource_ids([resource_id])
    assert wait_until(lambda: gallery._delete_worker is None)
    assert path.read_bytes() == content
    assert storage.index.resource_by_id(resource_id) is not None
    recycle.assert_not_called()
    assert t('文件已恢复，本次未删除。请重新确认。') in notice.call_args.kwargs['details']


def test_gallery_batch_keeps_separate_delete_modes_and_actual_delta(management, monkeypatch):
    gallery, storage, parent, _, paths, _ = management
    present, absent = map(Path, paths[:2])
    ids = [_resource(storage, str(p)) for p in (present, absent)]
    absent.unlink()
    confirm = Mock(return_value=False)
    monkeypatch.setattr(dialogs, 'confirm', confirm)
    recycle = _sandbox_recycle(monkeypatch, storage)
    gallery._delete_resource_ids(ids)
    assert present.is_file() and all(storage.index.resource_by_id(rid) for rid in ids)
    recycle.assert_not_called()

    confirm.return_value = True
    gallery._delete_resource_ids(ids)
    assert wait_until(lambda: gallery._delete_worker is None)
    recycle.assert_called_once()
    assert Path(recycle.call_args.args[0]) == present
    assert not present.exists() and all(storage.index.resource_by_id(rid) is None for rid in ids)
    assert wait_until(lambda: not any(row['id'] in ids for row in gallery._entries))


def _similarities(gallery):
    dlg = SimilarityDialog(gallery)
    dlg.show()
    dlg.start_scan()
    assert wait_until(lambda: dlg.worker is None)
    assert dlg.entries and dlg.pictures
    return dlg


def test_similarity_refuses_remapped_source_from_existing_results(management, monkeypatch):
    gallery, storage, _, _, paths, _ = management
    dlg = _similarities(gallery)
    try:
        image = dlg.pictures[0]
        old = Path(image.feature.path)
        other = next(Path(p) for p in paths if Path(p) != old)
        old_id = _resource(storage, str(old))
        other_id = _resource(storage, str(other))
        assert old_id != other_id
        moved = old.with_name('renamed-reviewed.png')
        old.rename(moved)
        storage.index.rebind(old_id, moved)
        Image.new('RGB', (23, 22), 'orange').save(old)
        storage.index.rebind(other_id, old)

        # The result already held the old identity, even before its checkbox.
        from qfluentwidgets import CheckBox
        checkbox = image.parentWidget().findChild(CheckBox)
        checkbox.setChecked(True)
        assert str(old) in dlg.selected
        monkeypatch.setattr(dialogs, 'confirm', Mock(return_value=True))
        recycle = _sandbox_recycle(monkeypatch, storage)
        QTest.mouseClick(dlg.delete_button, Qt.LeftButton)
        assert wait_until(lambda: not dlg.deleting)
        recycle.assert_not_called()
        assert old.is_file() and moved.is_file()
        assert _resource(storage, str(old)) == other_id
        assert _resource(storage, str(moved)) == old_id
        assert t('已核对的表情路径发生变化，请重新核对。') in dlg._status_detail
    finally:
        dlg.shutdown()
        dlg.close()


def test_similarity_source_stamp_and_unchanged_neighbor_use_reviewed_worker(management, monkeypatch):
    gallery, storage, _, _, _, _ = management
    dlg = _similarities(gallery)
    try:
        a, b = [Path(image.feature.path) for image in dlg.pictures[:2]]
        a_id, b_id = [_resource(storage, str(p)) for p in (a, b)]
        dlg.select(str(a), True)
        dlg.select(str(b), True)
        recycle = _sandbox_recycle(monkeypatch, storage)
        def confirm(*_, **options):
            newer = a.with_name('same-path-replacement.png')
            Image.new('RGB', (29, 28), 'pink').save(newer)
            newer.replace(a)
            return True
        monkeypatch.setattr(dialogs, 'confirm', confirm)
        refresh = Mock(wraps=gallery._queued_resources_committed)
        monkeypatch.setattr(gallery, '_queued_resources_committed', refresh)
        QTest.mouseClick(dlg.delete_button, Qt.LeftButton)
        assert wait_until(lambda: not dlg.deleting)
        recycle.assert_called_once()
        assert Path(recycle.call_args.args[0]) == b
        assert a.is_file() and _resource(storage,str(a)) == a_id
        assert not b.is_file() and storage.index.resource_by_id(b_id) is None
        assert t('已核对的表情文件发生变化，本次未删除。') in dlg._status_detail
        assert list(map(Path,refresh.call_args.args[0])) == [b]
    finally:
        dlg.shutdown()
        dlg.close()
