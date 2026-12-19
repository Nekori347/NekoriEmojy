"""Gesture and refresh regressions at Qt input → send admission, with no OS input."""
import os
os.environ['QT_QPA_PLATFORM']='offscreen'

from concurrent.futures import Future
import sqlite3
from pathlib import Path
from types import SimpleNamespace
import pytest
from PySide6.QtCore import QPoint, Qt, QEvent, QCoreApplication
from PySide6.QtGui import QImage, QColor, QMouseEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from fluent_ui import visual
from fluent_ui.components.emoji_card import EmojiCard, _thumbnail_pool
from fluent_ui.components.quick_panel import QuickPanel
from fluent_ui.views.gallery_view import GalleryInterface
from services.config import ConfigService
from services.storage import StorageService
from services.i18n import i18n_engine
from services.resource_import import ImportTarget
from services.send_target import SendResult


def wait(check):
    for _ in range(300):
        if check():
            return
        QTest.qWait(10)
    assert check()


class ReceiptSender:
    def __init__(self):
        self.calls=[]
        self.last_outcome=None
    def capture_foreground(self):
        return False

    def send(self,path, unused, storage, complete, limit, **guard):
        self.calls.append((path, guard))
        complete(SendResult.SENT)


class DeferredRead:
    def __init__(self):
        self.pending=[]

    def submit(self, function, *args, **kwargs):
        request=Future()
        assert request.set_running_or_notify_cancel()
        self.pending.append((request,function,args,kwargs))
        return request

    def finish(self, error=None):
        request,func,args,kwargs=self.pending.pop(0)
        if error:
            request.set_exception(error)
        else:
            request.set_result(func(*args,**kwargs))
        QApplication.processEvents()

    def shutdown(self, **kwargs):
        pass


@pytest.fixture
def session(tmp_path, monkeypatch):
    app=QApplication.instance() or QApplication([])
    assert app.platformName()=='offscreen'
    monkeypatch.setenv('NEKORI_APP_DATA',str(tmp_path/'app'))
    monkeypatch.setenv('NEKORI_LIBRARY',str(tmp_path/'library'))
    config=ConfigService()
    config.config.update(ocr_auto=False, gallery_click_action='send',
                         nonactivating_browse=True, preview_delay=60_000, thumbnail_size=145)
    visual.theme.configure(config)
    i18n_engine.init(config)
    storage=StorageService(config=config)
    node=storage.create_node('Test category')
    paths=[]
    for i in range(32):
        source=tmp_path/f'test-{i:02}.png'
        image=QImage(16,16,QImage.Format_RGB32)
        image.fill(QColor(7*i,120,90))
        assert image.save(str(source))
        paths.append(storage.save_file(str(source),target=ImportTarget(node))[0])
    sender=ReceiptSender()
    windows=[]
    yield SimpleNamespace(app=app,storage=storage,config=config,node=node,
                          paths=paths,sender=sender,windows=windows)
    for w in windows:
        if isinstance(w, QuickPanel):
            w.shutdown()
        else:
            w.stop_location_reads()
            w.focus_timer.stop()
            w.preview_controller.shutdown()
        w.close()
        w.deleteLater()
    if windows:
        windows[0].imports.shutdown()
    storage.availability.stop()
    if getattr(storage, 'ocr', None):
        storage.ocr.close()
    _thumbnail_pool.waitForDone()
    QCoreApplication.sendPostedEvents(None,QEvent.DeferredDelete)
    app.processEvents()


def make_gallery(s):
    gallery=GalleryInterface(s.storage,SimpleNamespace(has_importable_data=lambda *_:False),s.config,send_target_service=s.sender)
    s.windows.append(gallery)
    gallery.resize(610,430)
    gallery.show()
    gallery.set_node(s.node)
    wait(lambda: gallery._location_future is None and
         len(gallery._entries)==len(s.paths) and gallery.scroll_area.verticalScrollBar().maximum()>0)
    return gallery


def viewport_card(window, scroll, cards):
    vp=scroll.viewport()
    return next(c for c in cards if isinstance(c,EmojiCard) and c.isVisible() and
                vp.rect().contains(vp.mapFromGlobal(c.mapToGlobal(c.rect().center()))) and
                window.childAt(window.mapFromGlobal(c.mapToGlobal(c.rect().center()))) is c)


def qt_click(window,card):
    p=window.mapFromGlobal(card.mapToGlobal(card.rect().center()))
    QTest.mouseClick(window.windowHandle(),Qt.LeftButton,pos=p)


def qt_second_click(window,card):
    local=card.rect().center()
    point=card.mapToGlobal(local)
    assert window.childAt(window.mapFromGlobal(point)) is card
    # QTest.mouseDClick(QWindow) generates a complete two-click sequence,
    # not the second native press alone. Deliver the exact event pair here.
    for event_type, buttons in [(QEvent.MouseButtonDblClick,Qt.LeftButton),
                                (QEvent.MouseButtonRelease,Qt.NoButton)]:
        event=QMouseEvent(event_type,local.toPointF(),point.toPointF(),Qt.LeftButton,buttons,Qt.NoModifier)
        QApplication.sendEvent(card,event)


def test_gallery_press_cannot_follow_recycled_card(session):
    s=session
    gallery=make_gallery(s)
    scrollbar=gallery.scroll_area.verticalScrollBar()
    card=viewport_card(gallery,gallery.scroll_area,gallery._all_card_widgets)
    orig=card.image_path
    center=gallery.mapFromGlobal(card.mapToGlobal(card.rect().center()))
    QTest.mousePress(gallery.windowHandle(),Qt.LeftButton,pos=center)
    scrollbar.setValue(scrollbar.maximum())
    wait(lambda: gallery._loaded_count==gallery._target_load_count)
    assert card.image_path!=orig or not card.isVisible()
    QTest.mouseRelease(gallery.windowHandle(),Qt.LeftButton,pos=center)
    assert s.sender.calls==[]
    scrollbar.setValue(0)
    wait(lambda: gallery._loaded_count==gallery._target_load_count)
    selected=viewport_card(gallery,gallery.scroll_area,gallery._all_card_widgets)
    qt_click(gallery,selected)
    expected=(selected.image_path, {'expected_resource_id':selected.entry_id,'expected_library':s.storage.index})
    assert s.sender.calls==[expected]
    qt_second_click(gallery, selected)
    assert s.sender.calls==[expected, expected]
    s.config.config['gallery_click_action']='select'
    qt_click(gallery,selected)
    assert len(s.sender.calls)==2 and gallery.get_selected_paths()==[selected.image_path]
    qt_second_click(gallery,selected)
    assert s.sender.calls==[expected, expected, expected]


@pytest.mark.parametrize('recent_limit',[30,60])
def test_quick_recent_refresh_keeps_effective_cards(session, recent_limit):
    s=session
    s.config.config['recent_limit']=recent_limit
    for p in s.paths:
        s.storage.add_recent_image(p, recent_limit)
    panel=QuickPanel(s.storage,object(),s.config,send_target_service=s.sender)
    s.windows.append(panel)
    panel._search_executor.shutdown(wait=True)
    reads=panel._search_executor=DeferredRead()
    panel.show()
    panel._perform_search()
    reads.finish()
    assert len(panel._all_card_widgets)==min(recent_limit,len(s.paths))
    card=viewport_card(panel,panel.scroll_area,panel._all_card_widgets)
    qt_click(panel,card)
    assert len(s.sender.calls)==1

    s.storage.recent_changed.emit()
    qt_click(panel,card)
    assert len(s.sender.calls)==2
    reads.finish(sqlite3.OperationalError("injected isolated query failure"))
    qt_click(panel,card)
    assert len(s.sender.calls)==3

    s.storage.recent_changed.emit()
    reads.finish()
    assert card in panel._all_card_widgets
    qt_click(panel,card)
    qt_second_click(panel,card)
    assert len(s.sender.calls)==5
    card.setFocus()
    QTest.keyClick(card,Qt.Key_Return)
    assert len(s.sender.calls)==6
    point=panel.mapFromGlobal(card.mapToGlobal(card.rect().center()))
    QTest.mousePress(panel.windowHandle(),Qt.LeftButton,pos=point)
    s.storage.recent_changed.emit()
    reads.finish()
    assert card in panel._all_card_widgets
    QTest.mouseRelease(panel.windowHandle(),Qt.LeftButton,pos=point)
    assert len(s.sender.calls)==7
    assert all(call==(card.image_path, {
        'expected_resource_id':card.entry_id,'expected_library':s.storage.index}) for call in s.sender.calls)

def test_location_read_failure_does_not_lock_or_relabel_visible_cards(session, monkeypatch):
    s=session
    gallery=make_gallery(s)
    gallery._location_executor.shutdown(wait=True)
    reads=gallery._location_executor=DeferredRead()
    reported=[]
    monkeypatch.setattr(gallery, 'show_error', lambda *args: reported.append(args))
    card=viewport_card(gallery,gallery.scroll_area,gallery._all_card_widgets)

    gallery.set_node(s.node, force=True)
    qt_click(gallery,card)
    reads.finish(OSError('isolated same-location read failure'))
    qt_click(gallery,card)
    assert [path for path, _ in s.sender.calls]==[card.image_path]*2

    other=s.storage.create_node('A new category')
    gallery.sidebar.refresh_list()
    gallery.set_node(other)
    reads.finish(OSError('isolated different-location read failure'))
    assert gallery.scroll_area.isEnabled() and gallery.command_bar.isEnabled() and gallery.tag_panel.isEnabled()
    assert not gallery._entries and not gallery._all_card_widgets and len(reported)==2
    gallery.set_node(other)
    assert len(reads.pending)==1
    reads.finish()
    assert gallery.current_node==other and gallery.scroll_area.isEnabled() and not gallery._entries
