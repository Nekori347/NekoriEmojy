"""Cold sidebar restoration must not resolve known IDs as flat legacy labels."""
import os
from types import SimpleNamespace

import pytest
from PIL import Image
from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import QApplication

from fluent_ui import visual
from fluent_ui.views.gallery_view import GalleryInterface
from services.config import ConfigService
from services.library_index import ROOT
from services.resource_import import ImportTarget
from services.storage import StorageService
from test_phase2_interaction import wait_until


@pytest.fixture
def catalogue(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    monkeypatch.setenv('NEKORI_APP_DATA', str(tmp_path / 'app'))
    monkeypatch.setenv('NEKORI_LIBRARY', str(tmp_path / 'library'))
    class NullClipboard(QObject):
        dataChanged = Signal()
    port = NullClipboard()
    monkeypatch.setattr(QApplication, 'clipboard', staticmethod(lambda: port))
    config = ConfigService()
    config.config.update(ocr_auto=False, backup_enabled=False, auto_category_icons=False)
    visual.theme.configure(config)
    storage = StorageService(config=config)
    parent = storage.create_node('Parent')
    child = storage.create_node('Child', parent)
    other = storage.create_node('Other')
    files = {}
    for i, node in enumerate((parent, child)):
        path = tmp_path / f'{i}.png'
        Image.new('RGB', (12, 12), (i * 100, 80, 225)).save(path)
        files[node] = storage.save_file(str(path), target=ImportTarget(node))[0]
    galleries = []
    def open_gallery(location, relative=None):
        key = os.path.normcase(os.path.abspath(storage.library_root))
        config.config['library_view_states'] = {key: {'location':location,
            'active_relative_view_node_id': relative if relative is not None else location}}
        gallery = GalleryInterface(storage, SimpleNamespace(has_importable_data=lambda *_: False),
                                   config, defer_background=True)
        galleries.append(gallery)
        assert wait_until(lambda: gallery._location_future is None and bool(gallery._entries))
        return gallery
    yield SimpleNamespace(storage=storage, parent=parent, child=child, other=other,
                          resources=files, open=open_gallery)
    for g in galleries:
        g.stop_location_reads()
        g.imports.shutdown()
        g.ocr.close()
        g.close()
        g.deleteLater()
    app.processEvents()


@pytest.mark.parametrize('mode', ['stable-id', 'relative', 'invalid-id', 'invalid-relative'])
def test_cold_sidebar_uses_validated_selection_without_resolving_legacy_labels(catalogue, monkeypatch, mode):
    c = catalogue
    def unexpected():
        pytest.fail('validated cold node ID traversed all legacy labels')
    monkeypatch.setattr(c.storage, 'category_labels', unexpected)
    location = 'deleted-node' if mode == 'invalid-id' else c.parent
    relative = c.child if mode == 'relative' else c.other if mode == 'invalid-relative' else None
    g = c.open(location, relative)
    assert g.current_node == (ROOT if mode == 'invalid-id' else c.parent)
    assert g.sidebar.tree.current_node_id == g.current_node
    assert g.content_scope_node() == (c.child if mode == 'relative' else g.current_node)
    paths = {row['path'] for row in g._entries if row['kind'] == 'resource'}
    assert paths == (set(c.resources.values()) if mode == 'invalid-id' else {c.resources[g.content_scope_node()]})


def test_legacy_sidebar_labels_still_resolve_names_and_breadcrumbs(catalogue):
    c = catalogue
    g = c.open(ROOT)
    g.sidebar.refresh_list('Parent')
    assert g.sidebar.tree.current_node_id == c.parent
    g.sidebar.refresh_list('Parent / Child')
    assert g.sidebar.tree.current_node_id == c.child
    g.sidebar.refresh_list(node_id='not-in-catalogue')
    assert g.sidebar.tree.current_node_id == ROOT
