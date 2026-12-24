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
        self.bindings=[]
        self.intents=[]
        self.target_observations=0
        self.last_outcome=None
    def capture_foreground(self):
        return False

    def capture_quick_gesture(self, hwnd):
        self.target_observations += 1
        return None
    def retire_edit(self, *_):
        pass
    def send(self,path, unused, storage, complete, limit, **guard):
        from services.send_intent import SendIntent
        self.bindings.append(guard.pop('expected_binding',None))
        intent=guard.pop('intent',None)
        guard.pop('source_hwnd',None)
        self.intents.append(intent)
        self.calls.append((path, guard))
        result = SendResult.COPIED_ONLY if intent is SendIntent.COPY_ONLY else SendResult.SENT
        self.last_outcome = SimpleNamespace(reason='copy_only' if result is SendResult.COPIED_ONLY else 'input_submitted')
        complete(result)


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
    config.config.update(ocr_auto=False, delivery_mode='quick_send',
                         send_mode_needs_choice=False, quick_panel_presentation='persistent',
                         preview_delay=60_000, thumbnail_size=145)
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
    observations=s.sender.target_observations
    s.config.config['delivery_mode']='copy_only'
    qt_click(gallery,selected)
    assert len(s.sender.calls)==2 and gallery.get_selected_paths()==[selected.image_path]
    qt_second_click(gallery,selected)
    assert s.sender.calls==[expected, expected, expected]
    assert [x.value for x in s.sender.intents]==['quick_send','quick_send','copy_only']
    assert s.sender.target_observations==observations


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


def test_quick_recent_reorder_waits_for_valid_release_and_coalesces(session):
    s=session
    for path in s.paths:
        s.storage.add_recent_image(path,60)
    s.config.config['recent_limit']=60
    panel=QuickPanel(s.storage,object(),s.config,send_target_service=s.sender)
    s.windows.append(panel)
    panel._search_executor.shutdown(wait=True)
    reads=panel._search_executor=DeferredRead()
    panel.show()
    panel._perform_search()
    reads.finish()
    visible=[card for card in panel._all_card_widgets if isinstance(card,EmojiCard) and
             card.isVisible() and panel.childAt(panel.mapFromGlobal(card.mapToGlobal(card.rect().center()))) is card]
    A,B,C=visible[:3]
    old=tuple(panel._all_card_widgets)
    qt_click(panel,B)
    point=panel.mapFromGlobal(A.mapToGlobal(A.rect().center()))
    QTest.mousePress(panel.windowHandle(),Qt.LeftButton,pos=point)
    assert A._pressed_resource is not None
    s.storage.add_recent_image(B.image_path,60)
    reads.finish()
    assert tuple(panel._all_card_widgets)==old
    assert A._pressed_resource is not None
    s.storage.add_recent_image(C.image_path,60)
    assert not reads.pending  # latest revision is merged while a result is held
    QTest.mouseRelease(panel.windowHandle(),Qt.LeftButton,pos=point)
    assert [call[0] for call in s.sender.calls]==[B.image_path,A.image_path]
    wait(lambda:bool(reads.pending))
    reads.finish()
    wait(lambda:panel._search_future is None)
    while reads.pending: reads.finish()
    assert panel._all_card_widgets[0] is C
    assert panel._all_card_widgets.index(A)>0
    qt_click(panel,A)
    assert [call[0] for call in s.sender.calls]==[B.image_path,A.image_path,A.image_path]


@pytest.mark.parametrize('lens',['recent','frequent'])
def test_main_usage_reorder_waits_for_release_then_applies(session,lens):
    s=session
    from time import time_ns
    s.config.config.update(recent_limit=60,thumbnail_size=60)
    for path in s.paths:
        s.storage.record_resource_usage((s.storage.index.resource(path)['id'],),60,used_at=time_ns())
    gallery=make_gallery(s)
    if lens=='recent':
        gallery.toggle_recent_view(True)
    else:
        gallery.toggle_frequent_view(True)
    wait(lambda:gallery._recent_future is None and gallery._frequent_future is None and
         gallery._location_future is None and gallery._entries and gallery._loaded_count==gallery._target_load_count)
    gallery._location_executor.shutdown(wait=True)
    reads=gallery._location_executor=DeferredRead()
    visible=[card for card in gallery._all_card_widgets if isinstance(card,EmojiCard) and
             card.isVisible() and gallery.childAt(gallery.mapFromGlobal(card.mapToGlobal(card.rect().center()))) is card]
    A,B=visible[:2]
    old_order=[entry['id'] for entry in gallery._entries]
    old_rect=A._renderer.geometry()
    qt_click(gallery,B)
    point=gallery.mapFromGlobal(A.mapToGlobal(A.rect().center()))
    QTest.mousePress(gallery.windowHandle(),Qt.LeftButton,pos=point)
    assert A._pressed_resource is not None
    s.storage.record_resource_usage((B.entry_id,),60,used_at=time_ns())
    assert reads.pending
    while reads.pending: reads.finish()
    assert [entry['id'] for entry in gallery._entries]==old_order
    assert A._pressed_resource is not None and A._renderer.geometry()==old_rect
    QTest.mouseRelease(gallery.windowHandle(),Qt.LeftButton,pos=point)
    assert [call[0] for call in s.sender.calls]==[B.image_path,A.image_path]
    wait(lambda:gallery._entries[0]['id']==B.entry_id)
    wait(lambda:gallery._loaded_count==gallery._target_load_count)
    assert A._renderer.geometry()!=old_rect
    qt_click(gallery,A)
    assert [call[0] for call in s.sender.calls]==[B.image_path,A.image_path,A.image_path]


@pytest.mark.parametrize('surface',['gallery','quick'])
def test_same_identity_resource_version_change_never_commits_old_press(session,surface):
    s=session
    if surface=='gallery':
        window=make_gallery(s)
    else:
        for path in s.paths:s.storage.add_recent_image(path,30)
        window=QuickPanel(s.storage,object(),s.config,send_target_service=s.sender)
        s.windows.append(window)
        window.show()
        window._perform_search()
        wait(lambda:window._search_future is None and bool(window._all_card_widgets))
    card=viewport_card(window,window.scroll_area,window._all_card_widgets)
    identity=card.interaction_identity()
    point=window.mapFromGlobal(card.mapToGlobal(card.rect().center()))
    QTest.mousePress(window.windowHandle(),Qt.LeftButton,pos=point)
    assert card._pressed_resource is not None
    # Same catalog ID/path and same display position, but a real resource
    # mutation generation (the storage replacement contract) changed.
    with s.storage.index.changing_resource_binding(card.entry_id):
        pass
    assert card.interaction_identity()==identity
    QTest.mouseRelease(window.windowHandle(),Qt.LeftButton,pos=point)
    assert not s.sender.calls
    qt_click(window,card)
    assert [call[0] for call in s.sender.calls]==[card.image_path]
    binding, version=s.sender.bindings[-1]
    assert binding is s.storage.index.watch_resource_binding(card.entry_id)
    assert binding.unchanged(version)


def test_plain_scroll_cancels_press_even_without_recycling(session):
    s=session
    gallery=make_gallery(s)
    card=viewport_card(gallery,gallery.scroll_area,gallery._all_card_widgets)
    point=gallery.mapFromGlobal(card.mapToGlobal(card.rect().center()))
    QTest.mousePress(gallery.windowHandle(),Qt.LeftButton,pos=point)
    assert card._pressed_resource is not None
    gallery.scroll_area.verticalScrollBar().setValue(1)
    assert card._pressed_resource is None
    QTest.mouseRelease(gallery.windowHandle(),Qt.LeftButton,pos=point)
    assert not s.sender.calls


def test_quick_only_copy_entry_never_observes_target(session):
    s=session
    s.config.config['delivery_mode']='copy_only'
    for path in s.paths[:3]:
        s.storage.add_recent_image(path,30)
    panel=QuickPanel(s.storage,object(),s.config,send_target_service=s.sender)
    s.windows.append(panel)
    panel._search_executor.shutdown(wait=True)
    reads=panel._search_executor=DeferredRead()
    panel.show();panel._perform_search();reads.finish()
    card=viewport_card(panel,panel.scroll_area,panel._all_card_widgets)
    qt_click(panel,card)
    assert [x.value for x in s.sender.intents]==['copy_only']
    assert s.sender.target_observations==0
    assert panel.isVisible()


def test_temporary_quick_panel_waits_for_batch_and_retains_failures(session):
    from services.send_intent import SendIntent
    s=session
    s.config.config['quick_panel_presentation']='temporary'
    callbacks=[]
    def send(path,unused,storage,complete,limit,**guard):
        callbacks.append(complete)
    s.sender.send=send
    panel=QuickPanel(s.storage,object(),s.config,send_target_service=s.sender)
    s.windows.append(panel)
    panel.show()
    panel._on_card_clicked(s.paths[0])
    panel._on_card_clicked(s.paths[1])
    s.sender.last_outcome=SimpleNamespace(reason='input_submitted')
    callbacks[0](SendResult.SENT)
    assert panel.isVisible()
    callbacks[1](SendResult.SENT)
    assert not panel.isVisible()
    panel.show()
    panel._on_card_clicked(s.paths[0])
    s.sender.last_outcome=SimpleNamespace(reason='no_target')
    callbacks[2](SendResult.COPIED_ONLY)
    assert panel.isVisible()
    # A real outside press is tested independently with an injected watcher.

@pytest.mark.parametrize('surface',['gallery','quick'])
def test_editor_focusout_does_not_consume_held_gesture(session, surface):
    from fluent_ui.components import browse_focus
    s=session
    if surface=='gallery':
        host=make_gallery(s)
        browse_focus.watch_editor_exit(host, host.search_box)
    else:
        for path in s.paths[:4]:s.storage.add_recent_image(path,30)
        host=QuickPanel(s.storage,object(),s.config,send_target_service=s.sender)
        s.windows.append(host)
        host._search_executor.shutdown(wait=True)
        reads=host._search_executor=DeferredRead()
        host.show();host._perform_search();reads.finish()
    events=[]
    s.sender.finish_edit=lambda *_: events.append('finish-edit')
    original=s.sender.send
    def admit(*args,**kwargs):
        events.append('admit')
        original(*args,**kwargs)
    s.sender.send=admit
    host._mouse_browsing=False
    host.activateWindow()
    host.search_box.setFocus(Qt.OtherFocusReason)
    QTest.qWait(15)
    assert QApplication.focusWidget() is host.search_box or host.search_box.isAncestorOf(QApplication.focusWidget())
    card=viewport_card(host, host.scroll_area, host._all_card_widgets)
    point=host.mapFromGlobal(card.mapToGlobal(card.rect().center()))
    QTest.mousePress(host.windowHandle(),Qt.LeftButton,pos=point)
    assert host._pointer_projection.active is card
    # Offscreen focus dispatch may differ from Windows; reproduce the same
    # actual Qt StrongFocus transition while the pointer gesture is active.
    card.setFocus(Qt.MouseFocusReason)
    assert not host.search_box.hasFocus()
    QTest.qWait(30)
    assert events==[] and card._pressed_resource is not None
    QTest.mouseRelease(host.windowHandle(),Qt.LeftButton,pos=point)
    assert events and events[0]=='admit'
    assert len(s.sender.calls)==1


def test_main_auto_hide_waits_for_pointer_and_visibility_generation(session):
    from fluent_ui.main_window import MainWindow
    s=session
    gallery=make_gallery(s)
    s.config.config['hide_main_after_paste']=True
    callbacks=[]
    def send(path,unused,storage,complete,limit,**guard):
        callbacks.append(complete)
    s.sender.send=send
    hidden=[]
    host=SimpleNamespace(gallery_interface=gallery,send_target_service=s.sender,
                         clear_transient_button_states=lambda:None,
                         hide_window_group=lambda:(hidden.append(True),gallery.hide()))
    gallery.hide_after_paste_requested.connect(lambda: MainWindow._hide_after_paste(host))
    card=viewport_card(gallery,gallery.scroll_area,gallery._all_card_widgets)
    qt_click(gallery,card)
    point=gallery.mapFromGlobal(card.mapToGlobal(card.rect().center()))
    QTest.mousePress(gallery.windowHandle(),Qt.LeftButton,pos=point)
    assert gallery._pointer_projection.active is card
    callbacks[0](SendResult.SENT)
    assert not hidden and gallery.isVisible() and card._pressed_resource is not None
    QTest.mouseRelease(gallery.windowHandle(),Qt.LeftButton,pos=point)
    callbacks[1](SendResult.SENT)
    assert hidden and not gallery.isVisible()
    gallery.show()
    card=viewport_card(gallery,gallery.scroll_area,gallery._all_card_widgets)
    qt_click(gallery,card)
    gallery.hide();gallery.show()
    callbacks[2](SendResult.SENT)
    assert len(hidden)==1 and gallery.isVisible()
    card=viewport_card(gallery,gallery.scroll_area,gallery._all_card_widgets)
    qt_click(gallery,card)
    s.sender.delivery_pending=True
    callbacks[3](SendResult.SENT)
    s.sender.delivery_pending=False
    assert len(hidden)==1 and gallery.isVisible()


@pytest.mark.parametrize('surface', ['gallery', 'quick'])
def test_deferred_mode_applies_to_actual_explicit_send_menu(session, monkeypatch, surface):
    from fluent_ui.components.safe_round_menu import SafeRoundMenu
    from services.send_intent import SendIntent
    s = session
    s.config.config.update(delivery_mode='copy_only', send_mode_needs_choice=True)
    s.config._send_mode_deferred = True
    if surface == 'gallery':
        host = make_gallery(s)
    else:
        for path in s.paths[:4]:
            s.storage.add_recent_image(path, 30)
        host = QuickPanel(s.storage, object(), s.config, send_target_service=s.sender)
        s.windows.append(host)
        host._search_executor.shutdown(wait=True)
        reads = host._search_executor = DeferredRead()
        host.show()
        host._perform_search()
        reads.finish()
    card = viewport_card(host, host.scroll_area, host._all_card_widgets)
    actions = {}
    original_add = SafeRoundMenu.addAction

    def add_action(menu, action):
        actions.setdefault(menu, []).append(action)
        return original_add(menu, action)

    monkeypatch.setattr(SafeRoundMenu, 'addAction', add_action)
    # Exercise the actual QAction and connected admission, not a fabricated
    # sender call. The popup position/OS focus is not part of this regression.
    monkeypatch.setattr(SafeRoundMenu, '_show_menu',
                        lambda menu, *_: actions[menu][1].trigger())

    def explicit_send():
        if surface == 'gallery':
            menu = host._build_resource_menu(card)
            actions[menu][1].trigger()
            menu.deleteLater()
        else:
            host._show_resource_menu(card, card.rect().center())
        QApplication.processEvents()

    explicit_send()
    assert s.sender.intents == [SendIntent.COPY_ONLY]
    assert s.sender.target_observations == 0
    # A later formal preference supersedes the process-only postponement.
    s.config.config.update(delivery_mode='copy_only', send_mode_needs_choice=False)
    explicit_send()
    assert s.sender.intents == [SendIntent.COPY_ONLY, SendIntent.QUICK_SEND]
    assert len(s.sender.calls)==2
