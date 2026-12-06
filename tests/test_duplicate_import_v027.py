import pytest
from PIL import Image
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest

from fluent_ui.components.duplicate_dialog import DuplicateBatchDialog
from services.library_index import ROOT
from services.resource_import import DuplicateCandidate, ImportTarget
from test_phase2_interaction import surface


def image(path, color):
    Image.new('RGB', (16, 16), color).save(path)
    return str(path)


def wait_for(predicate):
    for _ in range(750):
        if predicate():
            return
        QTest.qWait(10)
    assert predicate()


def content_ids(storage, parent):
    return [entry['id'] for entry in storage.index.content(parent)]


@pytest.mark.parametrize('destination', ['other', 'parent', 'root'])
def test_reuse_updates_target_and_live_gallery_without_changing_resource(surface, destination):
    storage = surface.storage
    parent = ROOT if destination == 'root' else getattr(surface, destination)
    surface.g.set_node(parent)
    surface.g.set_content_sort('manual')
    identifier = storage._resource_id(surface.paths[0])
    storage.index.set_resource_metadata(identifier, {'thumb_frame': 1, 'thumb_crop': [0, 0, 0.8, 0.8]})
    storage.index.edit_ocr_text(identifier, 'manual OCR')
    before = storage.index.resource_by_id(identifier)
    original = content_ids(storage, parent)
    other_parent = ROOT if destination != 'root' else surface.parent
    other_order = content_ids(storage, other_parent)
    queue = surface.g.imports
    position = len(original) if destination == 'parent' else None
    job = queue.submit([image(surface.tmp/'reuse.png', 'red')], ImportTarget(parent, position), surface.g)
    wait_for(lambda: queue.requests[job].state == 'decision' and bool(queue._dialogs))
    dialog, = queue._dialogs.values()
    dialog.import_button.click()
    wait_for(lambda: queue.requests[job].state == 'completed' and queue.worker is None)
    remaining = [item for item in original if item != identifier]
    expected = [*remaining, identifier] if destination == 'parent' else [identifier, *remaining]
    assert content_ids(storage, parent) == expected
    assert content_ids(storage, other_parent) == other_order
    assert storage.index.resource_by_id(identifier) == before
    projected = expected
    if parent == ROOT:
        projected = [entry['id'] for entry in storage.index.content(parent) if entry['kind'] == 'resource']
    assert [entry['id'] for entry in surface.g._entries] == projected
    storage.save_file(str(surface.tmp/'reuse.png'), target=ImportTarget(parent, 0 if position else len(expected)))
    assert content_ids(storage, parent) == expected


def test_mixed_batch_keeps_order_when_anchor_is_reused_and_resource_repeats(surface):
    storage = surface.storage
    first, second = [storage._resource_id(path) for path in surface.paths[:2]]
    parent = surface.parent
    fixed = [item for item in content_ids(storage, parent) if item not in (first, second)]
    storage.index.set_order(parent, [('resource', first), ('resource', second),
        *[(entry['kind'], entry['id']) for entry in storage.index.content(parent)
          if entry['id'] in fixed]])
    source = [image(surface.tmp/f'{i}.png', color) for i, color in enumerate(('blue', 'purple', 'red', 'orange', 'blue'))]
    queue = surface.g.imports
    job = queue.submit(source, ImportTarget(parent, 0), surface.g)
    wait_for(lambda: queue.requests[job].state == 'decision' and bool(queue._dialogs))
    dialog, = queue._dialogs.values()
    dialog.apply_all.setChecked(True)
    dialog.import_button.click()
    wait_for(lambda: queue.requests[job].state == 'completed' and queue.worker is None)
    new = {record['display_name']: record['id'] for record in storage.index.resources()}
    assert content_ids(storage, parent) == [second, new['1.png'], first, new['3.png'], *fixed]
    assert queue.requests[job].duplicates == 3


@pytest.mark.parametrize('all_items', [False, True])
@pytest.mark.parametrize('decision,close_method', [
    ('reuse', None), ('keep', None), ('skip', 'header'), ('skip', 'window'), ('skip', 'escape')])
def test_dialog_actions_commit_only_on_import_or_close(surface, all_items, decision, close_method):
    path = surface.paths[0]
    candidates = [DuplicateCandidate(path, path, ImportTarget(surface.parent))] * 3
    results = []
    dialog = DuplicateBatchDialog(surface.g, candidates, surface.storage, results.append)
    dialog.show()
    try:
        assert dialog.reuse.isChecked() and dialog.previews[1].dimmed
        if decision == 'keep':
            dialog.keep.click()
            assert not dialog.previews[1].dimmed
        dialog.apply_all.setChecked(all_items)
        assert not results and not dialog.choices
        if decision != 'skip':
            dialog.import_button.click()
        elif close_method == 'escape':
            QTest.keyClick(dialog, Qt.Key_Escape)
        elif close_method == 'header':
            dialog.close_button.click()
        else:
            dialog.close()
        if all_items:
            assert results == [[decision] * 3] and not dialog.isVisible()
        else:
            assert dialog.choices == [decision] and dialog.isVisible() and not results
            dialog.reject()
            assert dialog.apply_all.isHidden() and dialog.title_label.text() == '重复添加提示'
            dialog.import_button.click()
            assert results == [[decision, 'skip', 'reuse']]
    finally:
        if dialog.isVisible():
            dialog.abort()
        dialog.deleteLater()
