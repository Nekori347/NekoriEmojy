"""Keep the existing Settings split command without an unused startup pane."""
from zipfile import ZipFile

from PIL import Image
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QFileDialog

from fluent_ui.components.controls import PushButton
from fluent_ui.views.exchange_view import ExchangeInterface
from services.exchange_export import ExchangeExportService
from services.i18n import t
from test_v026_library_switch import case


def test_main_window_does_not_build_a_hidden_exchange_pane(case):
    _, window, *_ = case
    assert window.findChild(ExchangeInterface) is None
    assert window.stacked_widget.currentWidget() is window.gallery_interface


def test_settings_visible_split_button_keeps_settings_as_owner(case, tmp_path, monkeypatch):
    from fluent_ui.components import exchange_task_dialog
    app, window, storage, *_ = case
    source_image = tmp_path / 'sample.png'
    Image.new('RGBA', (10, 10), 'red').save(source_image)
    storage.save_file(str(source_image))
    source = tmp_path / 'source.zip'
    ExchangeExportService(storage.library_root).export_zip(source)
    output = tmp_path / 'output'
    output.mkdir()
    source_bytes = source.read_bytes()
    calls = []
    settings = window.settings_window
    monkeypatch.setattr(QFileDialog, 'getOpenFileName',
                        lambda owner, *_: (calls.append(('file', owner)) or str(source), ''))
    monkeypatch.setattr(QFileDialog, 'getExistingDirectory',
                        lambda owner, *_: calls.append(('out', owner)) or str(output))
    monkeypatch.setattr(exchange_task_dialog, 'run_exchange_task',
                        lambda owner, _title, run: (calls.append(('task', owner)) or run(None)))

    window.gallery_interface.exchange_requested.emit()
    assert settings.isVisible()
    center = settings.center
    assert center._current_page == 3
    center._show_tab(2)
    app.processEvents()
    button, = [x for x in center.scroll.widget().findChildren(PushButton)
               if x.text() == t('拆分…')]
    center.scroll.ensureWidgetVisible(button)
    app.processEvents()
    QTest.mouseClick(button, Qt.LeftButton)
    assert calls == [('file', settings), ('out', settings), ('task', settings)]
    parts = list(output.rglob('*.zip'))
    assert len(parts) == 1
    with ZipFile(parts[0]) as archive:
        assert archive.testzip() is None and 'catalog.json' in archive.namelist()
    assert source.read_bytes() == source_bytes

def test_saved_sound_and_preview_delay_do_not_restyle_quick_panel(case, monkeypatch):
    from unittest.mock import Mock
    _, window, *_ = case
    restyle = Mock()
    monkeypatch.setattr(window.quick_panel, 'update_theme', restyle)
    window.config.config.update(sound_volume=48, send_sound_enabled=False, preview_delay=731)
    for key in ('sound_volume', 'send_sound_enabled', 'preview_delay'):
        window.setting_interface.settings_changed.emit(key)
    restyle.assert_not_called()
    assert window.quick_panel.preview_controller.delay == 731
    assert window.gallery_interface.preview_controller.delay == 731
