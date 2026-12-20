"""Hover through production cards and owners; only substitute the OS pointer."""
from pathlib import Path

import pytest
from PySide6.QtCore import QEvent, QPointF
from PySide6.QtGui import QEnterEvent
from PySide6.QtWidgets import QApplication
from fluent_ui.components import hover_preview_controller as hover
from fluent_ui.components.quick_panel import QuickPanel
from test_phase2_interaction import surface, wait_until


@pytest.mark.parametrize('source', ['quick', 'gallery'])
def test_real_card_hover_displays_catalog_image(surface, monkeypatch, source):
    s = surface
    path = s.paths[0]
    index = s.storage.index
    index.set_search_fields(index.resource(path)['id'], ocr_text='Saved preview text')
    panel = None
    try:
        if source == 'quick':
            # Offscreen Qt may activate the floating tool even with native
            # no-activate flags. Use the real non-activating browse mode;
            # Windows native activation now has its own acceptance boundary.
            from fluent_ui.components.browse_focus import KEY
            s.config.config[KEY] = True
            panel = QuickPanel(s.storage, s.clipboard, s.config)
            panel.resize(520, 540)
            panel.show()
            panel.search_box.setText('alpha')
            owner = panel
        else:
            owner = s.g
        assert wait_until(lambda: any(c.image_path == path for c in owner._all_card_widgets if hasattr(c, 'image_path')))
        card = next(c for c in owner._all_card_widgets if getattr(c, 'image_path', None) == path)
        controller = owner.preview_controller
        assert card.isVisible() and controller._owner_is_visible()
        center = card.rect().center()
        point = card.mapToGlobal(center)
        # Preserve real viewport geometry, card visibility and preview timing; no physical mouse moves.
        monkeypatch.setattr(hover.QCursor, 'pos', lambda: point)
        monkeypatch.setattr(QApplication, 'widgetAt', lambda p: card)
        controller.settle_timer.stop()
        QApplication.sendEvent(card, QEvent(QEvent.Leave))
        QApplication.sendEvent(card, QEnterEvent(QPointF(center), QPointF(card.mapTo(owner.window(), center)), QPointF(point)))
        assert controller.current_hover_card is card and controller.hover_timer.isActive()
        # Run the actual timer slot synchronously so Qt cannot swallow a missing owner contract.
        controller.hover_timer.stop()
        controller._on_delay_timeout()
        popup = owner.preview_popup
        assert wait_until(popup.isVisible)
        image = popup.image_label.pixmap().toImage()
        assert not image.isNull() and image.pixelColor(image.rect().center()).name() == '#ff0000'
        assert popup.current_name_str == Path(path).name
        assert popup.current_path_str == index.relative_path(path)
        assert popup.ocr_label.isVisible() and popup.ocr_label.text() == 'Saved preview text'
        QApplication.sendEvent(card, QEvent(QEvent.Leave))
        assert not popup.isVisible()
    finally:
        if panel is not None:
            panel.shutdown()
            panel.close()
            panel.deleteLater()
