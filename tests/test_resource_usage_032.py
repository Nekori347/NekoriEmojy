"""Usage history follows validated gestures, not GetData/prefetch or text copy."""
from pathlib import Path
from unittest.mock import Mock
import struct

import pytest
from PySide6.QtCore import QPointF, Qt
from PySide6.QtGui import QMouseEvent
from PySide6.QtWidgets import QApplication

from services.resource_usage import UsageEvent
from test_management_mode import management
from test_phase1_logic import app, save, storage


def _run_drag(card):
    for action, point, button in ((QMouseEvent.MouseButtonPress, QPointF(2, 2), Qt.LeftButton),
                                   (QMouseEvent.MouseMove, QPointF(55, 40), Qt.NoButton)):
        QApplication.sendEvent(card, QMouseEvent(action, point, point, button,
                                                Qt.LeftButton, Qt.NoModifier))


def _recorded(storage):
    with storage.index.connect() as db:
        return dict(db.execute('SELECT resource_id,use_count FROM resource_usage'))


def test_resources_in_gesture_are_deduped_and_do_not_cross_library(storage, tmp_path):
    path = save(storage, tmp_path, 'first.png', 'red')
    before = storage.index.recent_revision
    key = storage._resource_id(path)
    event = UsageEvent.capture(storage, [key, key], 30, kind='copy')
    assert event.resource_ids == (key,)
    event.persist(storage)
    assert _recorded(storage) == {key: 1}
    assert storage.get_recent_images() == [path]
    assert storage.index.recent_revision == before + 1
    from services.storage import StorageService
    other = StorageService(tmp_path/'other', config=storage.config)
    assert not event.still_valid(other)
    event.persist(other)
    assert _recorded(other) == {}
    assert other.get_recent_images() == []


def test_stale_card_cannot_start_drag_for_a_now_different_path_owner(storage, tmp_path):
    from services.resource_usage import capture_drag_completion
    path = save(storage, tmp_path, 'first.png', 'red')
    wrong_key = storage._resource_id(save(storage, tmp_path, 'different.png', 'blue'))
    assert capture_drag_completion(storage, Mock(), [wrong_key], 30, storage.index,
                                   paths=[path]) is None


def test_usage_batch_is_one_history_transaction(storage, tmp_path, monkeypatch):
    first = storage._resource_id(save(storage, tmp_path, 'one.png', 'red'))
    second = storage._resource_id(save(storage, tmp_path, 'two.png', 'blue'))
    recent, usage = Mock(), Mock()
    storage.recent_changed.connect(recent)
    storage.usage_changed.connect(usage)
    before = storage.index.recent_revision
    event = UsageEvent.capture(storage, (first, second), 30)
    original = storage.index.increment_usage

    def fail_second(db, resource_id, used_at):
        original(db, resource_id, used_at)
        if resource_id == second:
            raise RuntimeError('before batch commit')

    with monkeypatch.context() as m:
        m.setattr(storage.index, 'increment_usage', fail_second)
        with pytest.raises(RuntimeError, match='batch commit'):
            event.persist(storage)
    assert _recorded(storage) == {}
    assert storage.get_recent_images() == []
    recent.assert_not_called()
    usage.assert_not_called()
    assert storage.index.recent_revision == before
    event.persist(storage)
    assert _recorded(storage) == {first: 1, second: 1}
    recent.assert_called_once()
    usage.assert_called_once()
    assert storage.index.recent_revision == before + 1


@pytest.mark.parametrize('race', ['before', 'during', 'catalog-only'])
def test_mime_refuses_same_path_replacement_before_external_publication(
        storage, tmp_path, monkeypatch, race):
    from services.external_drag import ResourceDragMimeData, shutil
    from services.resource_usage import capture_drag_completion
    path = save(storage, tmp_path, 'first.png', 'red')
    key = storage._resource_id(path)
    monkeypatch.setenv('NEKORI_APP_DATA', str(tmp_path/'drag-app'))
    service = Mock()
    complete = capture_drag_completion(storage, service, [key], 30, storage.index)
    mime = ResourceDragMimeData([path], validate_sources=complete.is_current)
    if race == 'before':
        Path(path).write_bytes(b'new image occupying the same path')
    elif race == 'catalog-only':
        with storage.index.changing_resource_binding(key):
            pass
    else:
        original = shutil.copyfile

        def replace_before_copy(src, dest):
            Path(src).write_bytes(b'replacement happens during staging')
            return original(src, dest)
        monkeypatch.setattr(shutil, 'copyfile', replace_before_copy)
    assert mime.urls() == []
    assert mime.error is not None and not mime.complete_file_delivery
    assert not list((tmp_path/'drag-app'/'cache'/'external_drag').glob('drag-*'))
    service.submit_usage.assert_not_called()


@pytest.mark.parametrize('scenario', ['external', 'external_move', 'internal', 'recycle', 'hover', 'no_effect', 'no_file', 'stale'])
def test_native_completion_distinguishes_receiver_outcomes(storage, tmp_path, monkeypatch, scenario):
    import pythoncom
    import win32clipboard
    from PySide6.QtGui import QDrag
    from PySide6.QtWidgets import QLabel
    from services.external_drag import ResourceDragMimeData
    from services import windows_resource_drag as native
    from fluent_ui.components.drop_contract import prepare_drag
    path = save(storage, tmp_path, 'first.png', 'red')
    monkeypatch.setenv('NEKORI_APP_DATA', str(tmp_path/'native'))
    sender = QLabel()
    drag = QDrag(sender)
    mime = ResourceDragMimeData([path])
    drag.setMimeData(mime)
    operation = prepare_drag(mime)
    monkeypatch.setattr(native.ResourceDropSource, 'left_pressed', staticmethod(lambda: False))

    def ole(data, source, effects):
        if scenario == 'stale':
            Path(path).write_bytes(b'different path contents after gesture')
        if scenario != 'no_file':
            data.GetData((15, None, 1, -1, 1))
        if scenario == 'internal':
            operation.state = 'committed'
        if scenario == 'recycle':
            for name, body in [('TargetCLSID', native.RECYCLE_BIN.bytes_le),
                               ('Logical Performed DropEffect', struct.pack('<I', 2))]:
                medium = pythoncom.STGMEDIUM(); medium.set(1, memoryview(body))
                data.SetData((win32clipboard.RegisterClipboardFormat(name), None, 1, -1, 1), medium, False)
        source.QueryContinueDrag(scenario == 'hover', 0)
        return 0 if scenario == 'no_effect' else 2 if scenario == 'external_move' else 1

    monkeypatch.setattr(native.pythoncom, 'DoDragDrop', ole)
    recycle = native.execute(drag)
    assert recycle == (scenario == 'recycle')
    assert mime.external_usage_accepted == (scenario in ('external', 'external_move'))


@pytest.mark.parametrize('surface', ['gallery', 'quick'])
@pytest.mark.parametrize('scenario', ['external', 'hover', 'stale_after_export'])
def test_real_card_surfaces_submit_only_one_valid_external_usage(
        management, monkeypatch, surface, scenario):
    from fluent_ui.components.quick_panel import QuickPanel
    view, storage, _, _, paths, _ = management
    key = storage._resource_id(paths[0])
    service = Mock()
    service.submit_usage.side_effect = lambda original, accepted: accepted.persist(original)
    view.send_target_service = service
    panel = None
    if surface == 'quick':
        panel = QuickPanel(storage, view.clipboard, view.config, send_target_service=service)
        panel._apply_search_results(storage.index, '', (paths[0],), (storage.index.resource_by_id(key),))
        card = panel._all_card_widgets[0]
    else:
        card = next(c for c in view._all_card_widgets if getattr(c, 'image_path', None) == paths[0])

    def execute(drag):
        mime = drag.mimeData()
        assert mime.urls()
        if scenario == 'stale_after_export':
            with storage.index.changing_resource_binding(key):
                pass
        if scenario != 'hover':
            mime.external_usage_accepted = True
        return False

    monkeypatch.setattr('services.external_drag.execute_resource_drag', execute)
    try:
        _run_drag(card)
        expected = scenario == 'external'
        assert service.submit_usage.call_count == int(expected)
        assert _recorded(storage) == ({key: 1} if expected else {})
    finally:
        if panel is not None:
            panel.shutdown()
            panel.close()
