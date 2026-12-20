"""Offscreen QuickPanel regressions with a real catalog, no system clipboard."""
import os
import threading
from pathlib import Path
from unittest.mock import Mock

import pytest
from PIL import Image
from PySide6.QtWidgets import QApplication

from fluent_ui import visual
from fluent_ui.components import browse_focus, quick_panel
from services.config import ConfigService
from services.storage import StorageService
from test_phase2_interaction import wait_until


@pytest.mark.parametrize('route', ['committed', 'reopen'])
def test_same_path_thumbnail_replacement_does_not_paint_cached_source(tmp_path, monkeypatch, route):
    app = QApplication.instance() or QApplication([])
    monkeypatch.setenv('NEKORI_APP_DATA', str(tmp_path / 'app'))
    monkeypatch.setenv('NEKORI_LIBRARY', str(tmp_path / 'library'))
    config = ConfigService()
    config.config[browse_focus.KEY] = True
    visual.theme.configure(config)
    storage = StorageService(config=config)
    source = tmp_path / 'source.png'
    Image.new('RGB', (48, 48), 'red').save(source)
    path, _ = storage.save_file(str(source))
    index = storage.index
    rid = index.resource(path)['id']
    storage.add_recent_image(path)
    gui_thread = threading.get_ident()
    stamp_threads = []
    stamp = quick_panel.thumbnail_source_stamp

    def track(p):
        stamp_threads.append(threading.get_ident())
        return stamp(p)

    monkeypatch.setattr(quick_panel, 'thumbnail_source_stamp', track)
    panel = quick_panel.QuickPanel(storage, object(), config)
    panel.resize(520, 540)
    panel.show()
    panel._perform_search()
    try:
        assert wait_until(lambda: panel._all_card_widgets and panel._all_card_widgets[0]._is_loaded)
        card = panel._all_card_widgets[0]

        def swatch():
            image = card.pixmap().toImage()
            return image.pixelColor(image.rect().center()).name() if not image.isNull() else None

        assert swatch() == '#ff0000'
        if route == 'reopen':
            # Exercise the cached-query path after an out-of-band edit.
            recent = Mock(side_effect=AssertionError('recheck should reuse recent rows'))
            monkeypatch.setattr(storage, 'recent_records', recent)
            previous = Path(path).stat()
            Image.new('RGB', (48, 48), 'blue').save(path)
            os.utime(path, ns=(previous.st_atime_ns, previous.st_mtime_ns + 2_000_000_000))
            panel._perform_search(recheck_source=True)
        else:
            Image.new('RGB', (48, 48), 'blue').save(source)
            # Use actual atomic same-path replacement and its catalog commit.
            changed = storage.replace_normalized(path, (source.read_bytes(), '.png', 'blue-test'))
            assert changed == path
            panel.imports.resources_committed.emit({path}, set())
            assert not card._is_loaded

        assert wait_until(lambda: card._is_loaded and swatch() == '#0000ff')
        assert panel._all_card_widgets[0] is card and card.entry_id == rid
        assert len(stamp_threads) >= 2 and gui_thread not in stamp_threads
        if route == 'reopen':
            recent.assert_not_called()
    finally:
        panel.shutdown()
        panel.close()
        panel.deleteLater()
        app.processEvents()
