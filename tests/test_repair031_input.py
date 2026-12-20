"""A rendered projection only admits new gestures for its active user context."""
from test_phase2_interaction import wait_until
import os
os.environ['QT_QPA_PLATFORM'] = 'offscreen'

import pytest
from PySide6.QtCore import QEvent, Qt
from PySide6.QtGui import QKeyEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from fluent_ui.components.quick_panel import QuickPanel
from test_send_ingress_gestures import DeferredRead, make_gallery, qt_click, session, viewport_card


def test_quick_new_query_cannot_send_the_previous_projection(session):
    s = session
    index = s.storage.index
    for path, term in zip(s.paths, ('alpha', 'beta')):
        index.edit_ocr_text(index.resource_ids([path])[0], term)
    panel = QuickPanel(s.storage, object(), s.config, send_target_service=s.sender)
    s.windows.append(panel)
    panel._search_executor.shutdown(wait=True)
    reads = panel._search_executor = DeferredRead()
    panel.show()

    def submit_query(term):
        panel.search_box.setText(term)
        panel.search_timer.stop()
        panel._perform_search(force=True)

    submit_query('alpha')
    reads.finish()
    alpha = viewport_card(panel, panel.scroll_area, panel._all_card_widgets)
    # The refresh of this same keyword keeps the selected card live.
    submit_query('alpha')
    qt_click(panel, alpha)
    assert [path for path, _ in s.sender.calls] == [s.paths[0]]
    reads.finish()
    assert alpha.isEnabled() and alpha in panel._all_card_widgets

    point = panel.mapFromGlobal(alpha.mapToGlobal(alpha.rect().center()))
    QTest.mousePress(panel.windowHandle(), Qt.LeftButton, pos=point)
    panel.search_box.setText('beta')
    QTest.mouseRelease(panel.windowHandle(), Qt.LeftButton, pos=point)
    QTest.mouseClick(panel.windowHandle(), Qt.LeftButton, pos=point)  # debounce gap
    panel.search_timer.stop()
    panel._perform_search()
    QTest.mouseClick(panel.windowHandle(), Qt.LeftButton, pos=point)  # worker pending
    assert len(s.sender.calls) == 1
    reads.finish(OSError('new query failed'))
    QTest.mouseClick(panel.windowHandle(), Qt.LeftButton, pos=point)
    QTest.keyClick(panel.windowHandle(), Qt.Key_Return)
    assert len(s.sender.calls) == 1
    assert not panel._all_card_widgets and panel.empty_label.isVisible()
    submit_query('beta')
    reads.finish()
    beta = viewport_card(panel, panel.scroll_area, panel._all_card_widgets)
    qt_click(panel, beta)
    assert [path for path, _ in s.sender.calls] == [s.paths[0], s.paths[1]]


@pytest.mark.parametrize('key', [Qt.Key_Return, Qt.Key_Enter])
def test_gallery_held_send_key_is_one_action_until_a_new_press(session, key):
    s = session
    s.config.config['gallery_click_action'] = 'select'
    gallery = make_gallery(s)
    card = viewport_card(gallery, gallery.scroll_area, gallery._all_card_widgets)
    qt_click(gallery, card)
    gallery.activateWindow()
    gallery.setFocus()
    QApplication.processEvents()

    def event(kind, repeat=False):
        QApplication.sendEvent(gallery.windowHandle(), QKeyEvent(kind, key, Qt.NoModifier, '\r', repeat, 1))

    event(QEvent.KeyPress)
    assert len(s.sender.calls) == 1
    for _ in range(2):
        event(QEvent.KeyPress, repeat=True)
    assert len(s.sender.calls) == 1
    event(QEvent.KeyRelease)
    event(QEvent.KeyPress)
    event(QEvent.KeyRelease)
    assert [path for path, _ in s.sender.calls] == [card.image_path] * 2


def test_gallery_pending_keyword_cannot_send_previous_row(session):
    s = session
    gallery = make_gallery(s)
    card = viewport_card(gallery, gallery.scroll_area, gallery._all_card_widgets)
    point = gallery.mapFromGlobal(card.mapToGlobal(card.rect().center()))
    QTest.mousePress(gallery.windowHandle(), Qt.LeftButton, pos=point)
    gallery.search_box.setText('transient')
    gallery.search_box.clear()
    gallery._search_timer.stop()
    QTest.mouseRelease(card, Qt.LeftButton, pos=card.rect().center())
    assert not s.sender.calls  # leaving then returning to the painted scope retired the press
    gallery.search_box.setText('no-matching-resource')
    gallery._search_timer.stop()  # hold the actual debounce boundary
    QApplication.processEvents()
    card = viewport_card(gallery, gallery.scroll_area, gallery._all_card_widgets)
    qt_click(gallery, card)
    assert not s.sender.calls
    gallery._execute_search()
    assert wait_until(lambda: gallery._location_future is None)
    assert not gallery._entries
    gallery.search_box.clear()
    gallery._search_timer.stop()
    gallery._execute_search()
    assert wait_until(lambda: gallery._location_future is None)
    card = viewport_card(gallery, gallery.scroll_area, gallery._all_card_widgets)
    qt_click(gallery, card)
    assert [path for path, _ in s.sender.calls] == [card.image_path]
