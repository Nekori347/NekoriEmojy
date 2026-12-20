from threading import Event
from unittest.mock import Mock
from PIL import Image
from PySide6.QtTest import QTest
from fluent_ui.components.quick_panel import QuickPanel
from test_phase2_interaction import surface, wait_until

def panel(s, keyword=''):
    q=QuickPanel(s.storage,s.clipboard,s.config,representative_source=s.g)
    q._activation_guard = True
    q.show()
    q.search_box.setText(keyword)
    q.search_timer.stop()
    q._perform_search(force=True)
    assert wait_until(lambda:q._search_future is None and q._cached_query is not None)
    assert q.isVisible()
    return q

def test_visible_search_receives_committed_gallery_tag(surface):
    s=surface
    path=s.paths[0]
    q=panel(s,'quick-audit-needle')
    try:
        assert not q._all_card_widgets
        before=s.storage.index.search_revision
        s.g._quick_tag(path,'quick-audit-needle')
        assert s.storage.index.search_revision>before
        assert s.storage.search_images('quick-audit-needle')==[path]
        assert wait_until(lambda:[c.image_path for c in q._all_card_widgets]==[path])
        assert q.isVisible()
    finally:
        q.shutdown(); q.close(); q.deleteLater()

def test_visible_recent_receives_recovered_missing_card(surface):
    s=surface
    path=s.paths[2]
    s.storage.add_recent_image(path,30)
    q=panel(s)
    try:
        assert not q._all_card_widgets
        Image.new('RGB',(16,16),'maroon').save(path)
        before=s.storage.index.recent_revision
        s.storage.availability.refresh()
        assert s.storage.index.recent_revision>before
        assert s.storage.get_recent_images()==[path]
        assert wait_until(lambda:[c.image_path for c in q._all_card_widgets]==[path])
        assert q.isVisible()
    finally:
        q.shutdown(); q.close(); q.deleteLater()


def test_quick_panel_search_receives_first_import_before_terminal(surface, monkeypatch):
    s=surface
    q=panel(s,'auditneedle')
    entered, release=Event(),Event()
    paths=[s.tmp/'auditneedle-a.png',s.tmp/'auditneedle-b.png']
    for i,p in enumerate(paths):
        Image.new('RGB',(23+i,30),('violet','teal')[i]).save(p)
    real=s.storage.importer.file
    def gate(path,*args,**kw):
        if path==str(paths[1]):
            entered.set()
            assert release.wait(20)
        return real(path,*args,**kw)
    monkeypatch.setattr(s.storage.importer,'file',gate)
    reads=Mock(wraps=s.storage.search_records)
    monkeypatch.setattr(s.storage,'search_records', reads)
    try:
        q._import_external_payload(('file',[str(p) for p in paths]))
        assert wait_until(lambda:entered.is_set() and len(q._all_card_widgets)==1,10)
        first=q._all_card_widgets[0]
        assert first.isVisible() and first.isEnabled() and q.imports.worker is not None
        assert reads.call_count==1
        release.set()
        assert wait_until(lambda:q.imports.worker is None and len(q._all_card_widgets)==2,10)
        QTest.qWait(150)
        assert reads.call_count==2
        assert first in q._all_card_widgets
    finally:
        release.set()
        wait_until(lambda:q.imports.worker is None,10)
        q.shutdown(); q.close(); q.deleteLater()


def test_quick_projection_ignores_noop_and_coalesces_related_tags(surface,monkeypatch):
    s=surface
    q=panel(s,'needle')
    reads=Mock(wraps=s.storage.search_records)
    monkeypatch.setattr(s.storage,'search_records', reads)
    try:
        a,b=s.paths[:2]
        assert s.storage.apply_tags([a], ['unrelated'])
        assert not s.storage.apply_tags([a], ['unrelated'])
        q.imports.resources_committed.emit(set(), {s.parent})
        QTest.qWait(100)
        reads.assert_not_called()
        assert s.storage.rename_tag('unrelated','needle-a')
        assert s.storage.apply_tags([b], ['needle-b'])
        assert wait_until(lambda:len(q._all_card_widgets)==2)
        QTest.qWait(100)
        assert reads.call_count==1
        assert set(c.image_path for c in q._all_card_widgets)=={a,b}
        assert s.storage.delete_tags(['needle-a'])
        assert wait_until(lambda:[card.image_path for card in q._all_card_widgets]==[b])
        assert reads.call_count==2
    finally:
        q.shutdown(); q.close(); q.deleteLater()


def test_unmatched_import_event_does_not_refresh_recent(surface,monkeypatch):
    s=surface
    q=panel(s)
    reads=Mock(wraps=s.storage.recent_records)
    monkeypatch.setattr(s.storage,'recent_records', reads)
    try:
        p=s.tmp/'ordinary-import.png'
        Image.new('RGB',(18,28),'violet').save(p)
        q._import_external_payload(('file',[str(p)]))
        assert wait_until(lambda:q.imports.worker is None and not q.imports.waiting,10)
        QTest.qWait(150)
        assert not q._all_card_widgets
        reads.assert_not_called()
    finally:
        q.shutdown(); q.close(); q.deleteLater()

