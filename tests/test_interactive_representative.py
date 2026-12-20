"""A real optimistic UI edit stays pending until SQLite really commits."""
import sqlite3
import threading
import time
from contextlib import contextmanager

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication

from fluent_ui.components.dialogs import FramePickerDialog
from services.interactive_write import interactive_writes
from test_phase2_interaction import surface, wait_until


@contextmanager
def held_writer(index):
    ready, release = threading.Event(), threading.Event()
    problems = []

    def lock():
        db = sqlite3.connect(index.path)
        try:
            db.execute('BEGIN IMMEDIATE')
            ready.set()
            release.wait(2.5)
            db.rollback()
        except sqlite3.Error as error:
            problems.append(error)
            ready.set()
        finally:
            db.close()

    thread = threading.Thread(target=lock)
    thread.start()
    assert ready.wait(1) and not problems
    try:
        yield
    finally:
        release.set()
        thread.join(2)
        assert not thread.is_alive() and not problems


def tick_while_pending():
    ticks = []
    timer = QTimer()
    timer.setInterval(12)
    timer.timeout.connect(lambda: ticks.append(time.monotonic()))
    timer.start()
    assert wait_until(lambda: len(ticks) >= 3, timeout=.6)
    timer.stop()


def test_frame_editor_does_not_accept_until_persisted(surface):
    s = surface
    path = s.paths[-1]
    picker = FramePickerDialog(s.g, s.storage, path)
    picker.show()
    stage = interactive_writes(s.storage)
    try:
        picker.slider.setValue(1)
        with held_writer(s.storage.index):
            picker._apply_action.click()
            assert stage.busy and picker.isVisible() and not picker.saved
            tick_while_pending()
            assert not picker.saved
        assert wait_until(lambda: picker.saved and not stage.busy)
        assert picker.changed and s.storage.resource_metadata(path)['thumb_frame'] == 1
    finally:
        stage.close()
        picker.deleteLater()


def test_frame_waiting_cancel_never_updates_metadata(surface):
    s = surface
    path = s.paths[-1]
    picker = FramePickerDialog(s.g, s.storage, path)
    picker.show()
    stage = interactive_writes(s.storage)
    old = s.storage.resource_metadata(path)
    try:
        picker.slider.setValue(1)
        with held_writer(s.storage.index):
            picker._apply_action.click()
            assert stage.busy
            picker.reject()
            assert wait_until(lambda: not stage.busy)
            assert not picker.saved and not picker.isVisible()
        assert s.storage.resource_metadata(path) == old
    finally:
        stage.close()
        picker.deleteLater()


def test_hover_seen_pending_writes_once_and_changes_only_overlay(surface,monkeypatch):
    s = surface
    markers = s.g.new_markers
    card = next(c for c in s.g._all_card_widgets if getattr(c,'image_path',None)==s.paths[0])
    ident = card.entry_id
    assert ident in markers.ids and ident in s.storage.unseen_resource_ids()
    monkeypatch.setattr(QApplication, 'widgetAt', lambda *_:card)
    stage = interactive_writes(s.storage)
    try:
        revision = s.storage.index.catalog_revision
        with held_writer(s.storage.index):
            for _ in range(2):
                markers.pending = (card, ident, card.mapToGlobal(card.rect().topLeft()))
                markers.confirm()
            assert stage.busy and markers._writing == {ident}
            assert ident in markers.ids
            tick_while_pending()
        assert wait_until(lambda: ident not in markers.ids and not stage.busy)
        assert ident not in s.storage.unseen_resource_ids()
        assert revision == s.storage.index.catalog_revision
    finally:
        stage.close()

