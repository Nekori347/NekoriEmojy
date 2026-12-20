"""Isolated Qt and catalog tests for delayed or unavailable library storage."""
import threading

import pytest
from PySide6.QtCore import QTimer


from test_phase1_logic import app
from test_phase2_interaction import surface, wait_until


def test_delayed_category_read_allows_input_and_discards_old_result(surface, monkeypatch):
    g = surface.g
    entered = threading.Event()
    release = threading.Event()
    original = g.entry_model.read_location

    def read(location, *args):
        if location == surface.other:
            entered.set()
            release.wait(5)
        return original(location, *args)

    monkeypatch.setattr(g.entry_model, 'read_location', read)
    g.set_node(surface.other)
    responsive = []
    QTimer.singleShot(0, lambda: responsive.append(True))
    try:
        assert wait_until(lambda: entered.is_set() and bool(responsive))
        g.set_node(surface.child)
    finally:
        release.set()
    assert wait_until(lambda: g._location_future is None and g.scroll_area.isEnabled())
    assert [e['path'] for e in g._entries] == [surface.paths[3]]


def test_unreachable_parent_preserves_index_and_missing_leaf(surface):
    index = surface.storage.index
    rows = index.resources()
    directory = index.root / rows[0]['relative_path']
    directory = directory.parent
    detached = directory.with_name(directory.name + '-offline')
    directory.rename(detached)
    try:
        with pytest.raises(OSError):
            surface.storage.availability.refresh()
        assert index.resources() == rows
    finally:
        detached.rename(directory)
    assert not surface.storage.availability.exists(surface.paths[2], revalidate=True)


@pytest.mark.parametrize("case", ["present", "missing", "offline"])
def test_gallery_send_checks_availability_once_off_gui(surface, monkeypatch, case):
    from unittest.mock import Mock
    from test_phase1_logic import sender
    from services.send_target import SendResult
    g=surface.g;clipboard=surface.clipboard
    service,api,_,injector=sender()
    g.send_target_service=service;api.current=101
    # Real preparation thread and request completion, no operating-system paste.
    monkeypatch.setattr(clipboard,'publish_prepared',Mock(return_value=True))
    monkeypatch.setattr(clipboard,'delivery_revision',lambda:1)
    monkeypatch.setattr(clipboard,'delivery_matches',lambda _:True)
    missing_dialog=Mock();monkeypatch.setattr(g,'_handle_missing_click',missing_dialog)
    path=surface.paths[2 if case=='missing' else 0]
    entered=threading.Event();release=threading.Event();ticks=[];calls=[]
    from services import resource_availability
    gui=threading.get_ident();available=resource_availability.resource_file_present
    def delayed(value):
        if str(value).casefold() != str(path).casefold():
            return available(value)
        calls.append(threading.get_ident())
        assert calls[-1]!=gui, "send entry performed a library check on the GUI thread"
        entered.set();assert release.wait(4)
        if case=='offline':raise PermissionError("test library unavailable")
        return available(value)
    monkeypatch.setattr(resource_availability,'resource_file_present',delayed)
    try:
        g.use_resource(path)
        QTimer.singleShot(0,lambda:ticks.append(True))
        assert wait_until(lambda:bool(ticks) and entered.is_set())
    finally:
        release.set()
    assert wait_until(lambda:service.last_outcome is not None)
    assert len(calls)==1
    outcome=service.last_outcome
    assert outcome.result==(SendResult.SENT if case=='present' else SendResult.COPY_FAILED)
    if case=='missing':
        assert outcome.reason=='resource_missing'
        missing_dialog.assert_called_once_with(path)
    else:
        missing_dialog.assert_not_called()
    assert injector.paste.call_count==int(case=='present')
    assert wait_until(lambda:not service.busy)
    service.cancel_requests()


def test_quick_panel_discards_search_that_finishes_after_new_query(surface, monkeypatch):
    from fluent_ui.components.quick_panel import QuickPanel
    panel = QuickPanel(surface.storage, surface.clipboard, surface.config)
    entered, release = threading.Event(), threading.Event()
    original = surface.storage.search_records

    def search(keyword, **args):
        if keyword == 'alpha':
            entered.set()
            release.wait(5)
        return original(keyword, **args)

    monkeypatch.setattr(surface.storage, 'search_records', search)
    try:
        panel.search_box.setText('alpha')
        panel.search_timer.stop()
        panel._perform_search()
        assert wait_until(entered.is_set)
        panel.search_box.setText('beta')
        panel.search_timer.stop()
        panel._perform_search()
        release.set()
        assert wait_until(lambda: panel._cached_results == (surface.paths[1],))
        assert [card.image_path for card in panel._all_card_widgets] == [surface.paths[1]]
    finally:
        release.set()
        panel.shutdown()
        panel.close()


def test_slow_recent_history_preserves_send_order_and_does_not_block_quit(app):
    from unittest.mock import Mock
    from PySide6.QtCore import QTimer
    from services.send_target import SendResult
    from test_phase1_logic import sender

    service, api, pending, injector = sender()
    api.current = 101
    api.acquire_foreground = Mock(side_effect=AssertionError("target already active"))
    first, second = Mock(), Mock()
    first.config = second.config = None
    entered, release, writes = threading.Event(), threading.Event(), []
    def delayed(path, limit):
        entered.set()
        assert release.wait(3)
        writes.append(path)
    first.add_recent_image.side_effect = delayed
    second.add_recent_image.side_effect = lambda path, limit: writes.append(path)
    service.history_drained.disconnect(app.quit)
    drained = []
    service.history_drained.connect(lambda: drained.append(True))
    results = []
    try:
        service.send("one.png", Mock(), first, results.append)
        assert entered.wait(2)
        service.send("two.png", Mock(), second, results.append)
        assert results == [SendResult.SENT, SendResult.SENT] and not writes
        assert service.defer_quit()
        ticks = []
        QTimer.singleShot(0, lambda: ticks.append(True))
        assert wait_until(lambda: bool(ticks)) and not writes and not drained
    finally:
        release.set()
    assert wait_until(lambda: bool(drained))
    assert writes == ["one.png", "two.png"] and not service.defer_quit()

@pytest.mark.parametrize('enabled', [False, True])
def test_experimental_quick_panel_stays_open_after_send_or_focus_loss(surface, monkeypatch, enabled):
    from unittest.mock import Mock
    from PySide6.QtCore import QEvent
    from fluent_ui.components import browse_focus
    from fluent_ui.components.quick_panel import QuickPanel
    from services.send_target import SendResult
    panel = QuickPanel(surface.storage, surface.clipboard, surface.config)
    surface.config.config[browse_focus.KEY] = enabled
    hide = Mock()
    monkeypatch.setattr(panel, 'hide_panel', hide)
    try:
        panel._on_send_finished(SendResult.SENT)
        assert hide.call_count == (0 if enabled else 1)
        panel._activation_guard = False
        # After explicit search/editing, the next click on a visible panel must again
        # preserve the external keyboard focus; the stable mode keeps its old behavior.
        monkeypatch.setattr(panel, 'isVisible', lambda: True)
        monkeypatch.setattr(panel, 'isActiveWindow', lambda: False)
        browse_focus.set_browsing(panel, False)
        panel.changeEvent(QEvent(QEvent.ActivationChange))
        assert bool(getattr(panel, '_mouse_browsing', False)) is enabled
        assert hide.call_count == (0 if enabled else 2)
    finally:
        panel.shutdown()
        panel.deleteLater()


def test_availability_scan_delivers_one_committed_delta_to_gallery(surface, monkeypatch):
    from pathlib import Path
    from unittest.mock import Mock
    storage = surface.storage
    gallery = surface.g
    service = storage.availability
    assert wait_until(lambda: not service.scan_in_flight)
    paths = surface.paths[:2]
    ids = {storage.index.resource(path)['id'] for path in paths}
    seen = []
    service.changed.connect(seen.append)
    refresh = Mock(wraps=gallery.refresh_content_incremental)
    monkeypatch.setattr(gallery, 'refresh_content_incremental', refresh)
    for path in paths:
        Path(path).unlink()
    service.start_scan()
    assert wait_until(lambda: not service.scan_in_flight and bool(seen))
    assert wait_until(lambda: refresh.call_count > 0)
    assert len(seen) == 1
    assert {identity for identity, _, _ in seen[0]} == ids
    assert {path for _, path, _ in seen[0]} == set(paths)
    assert all(storage.index.resource_by_id(identity)['status'] == 'missing' for identity in ids)
    assert [call.kwargs['reason'] for call in refresh.call_args_list].count('availability') == 1
    assert {entry['id'] for entry in gallery._entries if entry.get('status') == 'missing'} >= ids
    assert isinstance(seen[0], tuple)
    service.refresh()
    assert len(seen) == 1
