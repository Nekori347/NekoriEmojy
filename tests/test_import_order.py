"""Import-time order regression on an isolated Qt gallery."""
from test_phase2_interaction import wait_for_write
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtGui import QImage, QColor
from PySide6.QtWidgets import QApplication

def test_drop_uses_visible_resource_anchor_after_import_prepends(tmp_path, monkeypatch):
    from services.config import ConfigService
    from services.storage import StorageService
    from services.clipboard import ClipboardService
    from services.i18n import i18n_engine
    from services.resource_import import ImportTarget
    from fluent_ui.views.gallery_view import GalleryInterface
    from fluent_ui.components.drop_contract import DropTarget, INSERT_BEFORE, MOVE
    from fluent_ui import visual

    app = QApplication.instance() or QApplication([])
    monkeypatch.setenv('NEKORI_LIBRARY', str(tmp_path / 'library'))
    monkeypatch.setenv('NEKORI_APP_DATA', str(tmp_path / 'app'))
    config = ConfigService(); visual.theme.configure(config); i18n_engine.init(config)
    storage = StorageService(config=config)
    node = storage.create_node('Manual order')
    paths = []
    for i in range(10):
        source = tmp_path / f'{i}.png'
        image = QImage(24, 24, QImage.Format_RGB32)
        image.fill(QColor(i, 100, 90)); image.save(str(source))
        paths.append(storage.save_file(str(source), target=ImportTarget(node))[0])
    view = GalleryInterface(storage, ClipboardService(config), config)
    view.resize(1000, 740); view.show(); view.set_node(node)
    try:
        from test_phase2_interaction import wait_until
        assert wait_until(lambda: view._location_future is None and view.scroll_area.isEnabled()
                          and sum(e['kind'] == 'resource' for e in view._entries) == len(paths))
        visible = [e for e in view._entries if e['kind'] == 'resource']
        anchor = visible[7]
        moving = visible[1]
        incoming = tmp_path / 'incoming.png'
        image.fill(QColor(240, 30, 90)); image.save(str(incoming))
        imported = storage.save_file(str(incoming), target=ImportTarget(node, 0))[0]
        from unittest.mock import Mock
        target = DropTarget(INSERT_BEFORE, MOVE, anchor['id'], node, 7)
        counts = Mock(wraps=storage.node_counts)
        monkeypatch.setattr(storage, 'node_counts', counts)
        assert view._reorder_by_drop([moving['path']], target)
        wait_for_write(storage)
        # Pure reordering never changes library-wide statistics.
        assert all(call.args for call in counts.call_args_list)
        rev = storage.index.catalog_revision
        assert view._reorder_by_drop([moving['path']], target)  # admitted no-op
        wait_for_write(storage)
        assert storage.index.catalog_revision == rev
        order = [e['path'] for e in storage.entries_of(node) if e['kind'] == 'resource']
        assert order[0] == imported
        assert order.index(moving['path']) + 1 == order.index(anchor['path'])
        assert len(order) == 11 and len(set(order)) == 11
        view.set_node(node)
        assert [e['path'] for e in storage.entries_of(node) if e['kind'] == 'resource'] == order
    finally:
        view.focus_timer.stop(); view.preview_controller.cancel(); view.hide()
        view.deleteLater(); app.processEvents()
