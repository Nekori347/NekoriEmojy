"""Regression cases: real sqlite commits and gated Qt item projections."""
import time
from collections import Counter
from threading import Event
from concurrent.futures import ThreadPoolExecutor
import pytest

from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication
from test_phase2_interaction import surface, wait_until
from test_send_ingress_gestures import session


def settles(g):
    return g._location_future is None and g._statistics_future is None


def scope(g):
    return [row['path'] for row in g._entries if row['kind']=='resource']


def test_history_and_ocr_do_not_requery_warm_categories_and_statistics(surface, monkeypatch):
    s=surface;g=s.g
    assert wait_until(lambda:settles(g))
    g.set_node(s.other)
    assert wait_until(lambda:settles(g) and g.current_node == s.other)
    g.set_node(s.parent)
    assert wait_until(lambda:settles(g) and g.current_node == s.parent)
    hits=Counter()
    for name in ('entries_of','subtree_resource_counts','tag_usage'):
        real=getattr(s.storage,name)
        def spy(*args,_name=name,_real=real,**kwargs):
            hits[_name]+=1
            return _real(*args,**kwargs)
        monkeypatch.setattr(s.storage,name,spy)
    def round_trip():
        for place in (s.other,s.parent):
            g.set_node(place)
            assert wait_until(lambda:settles(g) and g.current_node == place)
    round_trip()
    assert not hits,hits
    markers_before=s.storage.index.search_revision
    ids=s.storage.index.resource_ids([s.paths[0]])
    s.storage.mark_resource_seen(ids[0])
    s.storage.index.set_meta('crosscheck-metadata','dummy')
    assert s.storage.index.search_revision==markers_before
    round_trip()
    assert not hits,hits
    # Dedupe feature cache writes do not affect any visible projection.
    s.storage._persist_sync_key(s.paths[0], 'synthetic', 10, 11, strict=True)
    s.storage._save_hashes(strict=True)
    assert s.storage.index.search_revision==markers_before
    round_trip()
    assert not hits,hits
    # Exact successful send history write, including usage/recency ranking.
    s.storage.add_recent_image(s.paths[0],60,resource_id=ids[0],used_at=time.time_ns())
    assert s.storage.index.search_revision==markers_before
    round_trip()
    assert not hits,hits
    # OCR-only writes are relevant to text search, but not category tags/counts.
    s.storage.index.set_search_fields(ids[0],ocr_text='only searchable text changed')
    round_trip()
    assert not hits,hits
    assert s.storage.index.search_revision==markers_before+1
    # Active and previously visited keyword views must still see OCR updates.
    def search(text):
        g.set_search_keyword(text)
        g._search_timer.stop()
        g._execute_search()
        assert wait_until(lambda: g._location_future is None)
    search('changed')
    assert scope(g)==[s.paths[0]]
    search('')
    s.storage.index.edit_ocr_text(ids[0], 'replacement')
    search('changed')
    assert not scope(g)
    search('replacement')
    assert scope(g)==[s.paths[0]]
    search('')
    s.storage.apply_tags([s.paths[0]], ['fresh-tag'], 'add')
    round_trip()
    assert hits['entries_of']>0
    assert hits['subtree_resource_counts']>0 and hits['tag_usage']>0
    assert any(entry['path']==s.paths[0] and 'fresh-tag' in entry['tags']
               for entry in g._entries if entry['kind']=='resource')


def test_cold_location_does_not_disable_previous_warm_location(surface, monkeypatch):
    s=surface;g=s.g
    assert wait_until(lambda:settles(g))
    warm=scope(g)
    assert s.paths[0] in warm and g.scroll_area.isEnabled()
    real=s.storage.entries_of
    entered,open_gate=Event(),Event()
    def blocked(parent):
        if parent==s.other:
            entered.set()
            assert open_gate.wait(8)
        return real(parent)
    monkeypatch.setattr(s.storage,'entries_of',blocked)
    try:
        g.set_node(s.other)
        assert wait_until(entered.is_set)
        assert not g.scroll_area.isEnabled()
        g.set_node(s.parent)
        QApplication.processEvents()
        assert g.current_node==s.parent and g._view_signature()==g._view_signature_at_build
        assert scope(g)==warm and g.scroll_area.isEnabled()
        assert g._location_future is None and g.command_bar.isEnabled()
        card=next(c for c in g._all_card_widgets if getattr(c,'image_path',None)==s.paths[0])
        QTest.mouseClick(card,Qt.LeftButton,pos=card.rect().center())
        assert g.get_selected_paths()==[s.paths[0]]

    finally:
        open_gate.set()
    assert wait_until(lambda:settles(g) and g.scroll_area.isEnabled())


def test_recent_retains_last_good_order_while_superseding_an_old_read(surface, monkeypatch):
    s=surface;g=s.g
    a,b,c=s.paths[0],s.paths[1],s.paths[3]
    aid=s.storage.index.resource(a)['id']
    s.storage.add_recent_image(a,60)
    g._set_resource_lens('recent')
    assert wait_until(lambda:g._recent_future is None and g._recent_ids==(aid,))
    real=s.storage.recent_records
    begun=[Event(),Event()]
    gates=[Event(),Event()]
    reads=[]
    def blocked(limit):
        values=real(limit)
        slot=len(reads)
        reads.append([s.storage.index.absolute_path(row) for row in values])
        if slot<2:
            begun[slot].set()
            assert gates[slot].wait(8)
        return values
    monkeypatch.setattr(s.storage,'recent_records',blocked)
    try:
        s.storage.add_recent_image(b,60)
        assert wait_until(begun[0].is_set)
        s.storage.add_recent_image(c,60)
        assert wait_until(lambda:g._recent_again)
        assert scope(g)==[a]
        gates[0].set()
        assert wait_until(begun[1].is_set)
        assert reads[1]==[c,b,a]
        assert g._recent_ids==(aid,) and scope(g)==[a]
        assert g.scroll_area.isEnabled()
    finally:
        for gate in gates:
            gate.set()
    assert wait_until(lambda:g._recent_future is None and scope(g)==[c,b,a])

def test_concurrent_commits_advance_only_dependent_revisions(tmp_path):
    from services.library_index import LibraryIndex
    idx=LibraryIndex(tmp_path)
    def revisions():
        return idx.catalog_revision,idx.search_revision,idx.recent_revision
    start=revisions()
    def commit(scope):
        with idx.connect(change=scope) as db:
            db.execute("INSERT OR REPLACE INTO library_meta VALUES(?,?)",(scope,'test'))
    scopes=['text','catalog','history']*12
    with ThreadPoolExecutor(max_workers=6) as worker:
        list(worker.map(commit,scopes))
    observed=revisions()
    assert tuple(b-a for a,b in zip(start,observed))==(12,24,24)
    with pytest.raises(RuntimeError):
        with idx.connect(change='text') as db:
            db.execute("INSERT INTO library_meta VALUES('rollback-test', 'value')")
            raise RuntimeError('rollback')
    assert revisions()==observed


def test_quick_panel_text_and_recent_follow_their_own_revisions(session):
    from fluent_ui.components.quick_panel import QuickPanel
    from test_send_ingress_gestures import DeferredRead
    s=session
    panel=QuickPanel(s.storage,object(),s.config,send_target_service=s.sender)
    s.windows.append(panel)
    panel._search_executor.shutdown(wait=True)
    reader=panel._search_executor=DeferredRead()
    index=s.storage.index
    rid=index.resource_ids([s.paths[0]])[0]
    panel.search_box.setText('needle')
    panel.search_timer.stop()
    panel._perform_search()
    reader.finish()
    assert panel._cached_results==()
    s.storage.add_recent_image(s.paths[1])
    panel._perform_search()
    assert not reader.pending
    index.edit_ocr_text(rid,'needle')
    panel._perform_search()
    reader.finish()
    assert panel._cached_results==(s.paths[0],)
    panel.search_box.clear()
    panel.search_timer.stop()
    panel._perform_search()
    reader.finish()
    assert panel._cached_results==(s.paths[1],)
    index.edit_ocr_text(rid,'other')
    panel._perform_search()
    assert not reader.pending
    s.storage.add_recent_image(s.paths[0])
    panel._perform_search()
    reader.finish()
    assert panel._cached_results==(s.paths[0],s.paths[1])


def test_hot_return_after_catalog_mutation_cannot_show_old_membership(surface, monkeypatch):
    s=surface;g=s.g
    assert wait_until(lambda:settles(g))
    real=s.storage.entries_of
    entered,release=Event(),Event()
    def blocked(parent):
        if parent==s.other and not entered.is_set():
            entered.set()
            assert release.wait(8)
        return real(parent)
    monkeypatch.setattr(s.storage,'entries_of',blocked)
    try:
        g.set_node(s.other)
        assert wait_until(entered.is_set)
        s.storage.move_resources_to([s.paths[0]],s.other,copy=False,source_node=s.parent)
        g.set_node(s.parent)
        assert not g.scroll_area.isEnabled()
    finally:
        release.set()
    assert wait_until(lambda:settles(g) and g.scroll_area.isEnabled())
    assert s.paths[0] not in scope(g)


def test_slow_search_uses_worker_and_does_not_publish_the_obsolete_result(surface, monkeypatch):
    import threading
    from PySide6.QtCore import QTimer
    s, g = surface, surface.g
    read = s.storage.index.search_projections
    entered, release = Event(), Event()
    threads, heartbeats = [], []
    def gated():
        threads.append(threading.get_ident())
        if len(threads) == 1:
            entered.set()
            assert release.wait(8)
        return read()
    monkeypatch.setattr(s.storage.index, 'search_projections', gated)
    def search(term):
        g.search_box.setText(term)
        g._search_timer.stop()
        g._execute_search()

    timer = QTimer(g)
    timer.setInterval(10)
    timer.timeout.connect(lambda: heartbeats.append(1))
    timer.start()
    try:
        search('alpha')
        assert wait_until(entered.is_set)
        assert threads[0] != threading.get_ident()
        assert wait_until(lambda: len(heartbeats) >= 3)
        search('beta')
        assert not g.scroll_area.isEnabled()
    finally:
        release.set()
        timer.stop()
    assert wait_until(lambda: g._location_future is None)
    assert g.scroll_area.isEnabled() and scope(g) == [s.paths[1]]
