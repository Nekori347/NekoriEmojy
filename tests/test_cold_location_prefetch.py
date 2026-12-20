"""Initial read parity and cancellation through real SQLite / offscreen Qt."""
import os
from threading import Event, get_ident
from types import SimpleNamespace

import pytest
from PIL import Image
from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import QApplication

from fluent_ui import visual
from fluent_ui.components.gallery_model import GalleryEntryModel
from fluent_ui.views.gallery_view import GalleryInterface
from services.config import ConfigService
from services.library_index import ROOT
from services.resource_import import ImportTarget
from services.storage import StorageService
from test_phase2_interaction import wait_until


@pytest.fixture
def cold(tmp_path, monkeypatch):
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
    nested = storage.create_node('Nested', child)
    other = storage.create_node('Not a relative child')
    for n, scope in enumerate((ROOT, parent, child, nested, other)):
        path = tmp_path / f'{n}.png'
        Image.new('RGB', (20, 20), (n * 40, 65, 85)).save(path)
        storage.save_file(str(path), target=ImportTarget(scope))
    return SimpleNamespace(app=app, storage=storage, config=config, parent=parent, child=child,
                           nested=nested, other=other, clipboard=SimpleNamespace(has_importable_data=lambda *_: False))


def settle(g, app):
    g.stop_location_reads()
    g.imports.shutdown()
    g.ocr.close()
    g.close()
    g.deleteLater()
    app.processEvents()


@pytest.mark.parametrize('kind', ['default', 'restored', 'invalid-relative'])
def test_resolved_startup_scope_is_read_once_before_workbench_without_publishing_early(cold, monkeypatch, kind):
    location, scope, expanded = ROOT, ROOT, frozenset()
    if kind != 'default':
        location = cold.parent
        relative = cold.child if kind == 'restored' else cold.other
        scope = cold.child if kind == 'restored' else cold.parent
        expanded = frozenset([cold.nested]) if kind == 'restored' else frozenset()
        key = os.path.normcase(os.path.abspath(cold.storage.library_root))
        cold.config.config['library_view_states'] = {key: {
            'location': location, 'active_relative_view_node_id': relative,
            'inline_expanded_by_scope': {cold.child: [cold.nested]}}}
    incoming, calls, ui, main_thread = Event(), [], [], get_ident()
    real_read = GalleryEntryModel.read_location
    real_ui = GalleryInterface._initialize_workspace

    def read(model, loc, src, branches, cached):
        calls.append((loc, src, branches, dict(cached), get_ident()))
        rows = real_read(model, loc, src, branches, cached)
        incoming.set()
        return rows

    def build(g):
        assert incoming.wait(3), 'initial read did not overlap workbench construction'
        # Even a finished worker has nowhere to publish until the UI is ready.
        assert g._location_future is None and not g._entries
        ui.append(True)
        return real_ui(g)

    monkeypatch.setattr(GalleryEntryModel, 'read_location', read)
    monkeypatch.setattr(GalleryInterface, '_initialize_workspace', build)
    g = GalleryInterface(cold.storage, cold.clipboard, cold.config, defer_background=True)
    try:
        assert wait_until(lambda: g._location_future is None and bool(g._entries))
        assert ui and len(calls) == 1
        assert calls[0][:-1] == (location, scope, expanded, {})
        assert calls[0][-1] != main_thread
        assert g.current_node == location and g.content_scope_node() == scope
    finally:
        settle(g, cold.app)


def test_preworkbench_result_is_discarded_if_the_catalog_commits(cold, monkeypatch):
    finished, read_revisions = Event(), []
    real_read = GalleryEntryModel.read_location
    real_ui = GalleryInterface._initialize_workspace

    def read(model, *args):
        read_revisions.append(model.storage.index.catalog_revision)
        rows = real_read(model, *args)
        finished.set()
        return rows

    def build(g):
        assert finished.wait(3)
        cold.storage.create_node('Concurrent catalogue commit')
        return real_ui(g)

    monkeypatch.setattr(GalleryEntryModel, 'read_location', read)
    monkeypatch.setattr(GalleryInterface, '_initialize_workspace', build)
    g = GalleryInterface(cold.storage, cold.clipboard, cold.config, defer_background=True)
    try:
        assert wait_until(lambda: g._location_future is None and bool(g._entries))
        assert len(read_revisions) == 2 and read_revisions[1] > read_revisions[0]
        assert g._rendered_location == (cold.storage.index, read_revisions[1], ROOT)
    finally:
        settle(g, cold.app)


def test_broken_workbench_does_not_wait_for_or_publish_running_bootstrap_read(cold, monkeypatch):
    entered, release, exited = Event(), Event(), Event()
    controllers = []

    def blocked(*_):
        entered.set()
        try:
            assert release.wait(5)
            return {}
        finally:
            exited.set()

    def broken(g):
        controllers.append(g)
        assert entered.wait(3)
        raise ValueError('synthetic workbench failure')

    def never_publishes(*_):
        pytest.fail('discarded constructor read tried to touch Qt view')

    monkeypatch.setattr(GalleryEntryModel, 'read_location', blocked)
    monkeypatch.setattr(GalleryInterface, '_initialize_workspace', broken)
    monkeypatch.setattr(GalleryInterface, '_apply_location_read', never_publishes)
    try:
        with pytest.raises(ValueError, match='synthetic workbench failure'):
            GalleryInterface(cold.storage, cold.clipboard, cold.config, defer_background=True)
        assert controllers and not exited.is_set()
        assert not controllers[0].library_read_executors()
    finally:
        release.set()
    assert exited.wait(4)
    cold.app.processEvents()
    controllers[0].deleteLater()
