"""List input and statistics must finish independently, using actual Qt views."""
import threading

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from test_phase2_interaction import surface, wait_until


def _paths(view):
    return [e['path'] for e in view._entries if e['kind']=='resource']


def _tags(view):
    return {tag.name:tag.count for tag in view.tag_panel._source_items}


def _settled(view):
    return view._location_future is None and getattr(view, '_statistics_future', None) is None


def test_category_clicks_and_next_location_do_not_wait_for_statistics(surface, monkeypatch):
    s=surface;g=s.g
    assert wait_until(lambda: _settled(g))
    s.storage.move_resources_to([s.paths[1]],s.other,copy=False,source_node=s.parent)
    s.storage.apply_tags([s.paths[1]],['other-only'],'add')
    g.tag_model.create('other-only')
    g.entry_model.invalidate()

    entered=threading.Event();release=threading.Event()
    original=s.storage.subtree_resource_counts
    def blocked():
        entered.set()
        if not release.wait(6):
            raise RuntimeError('test statistics gate timed out')
        return original()
    monkeypatch.setattr(s.storage,'subtree_resource_counts',blocked)
    try:
        g.set_node(s.other)
        assert wait_until(entered.is_set, timeout=3)
        assert wait_until(lambda: g.scroll_area.isEnabled() and _paths(g)==[s.paths[1]], timeout=1.5)
        assert wait_until(lambda: any(getattr(c,'image_path',None)==s.paths[1]
                                      for c in g._all_card_widgets), timeout=1.5)
        card=next(c for c in g._all_card_widgets if getattr(c,'image_path',None)==s.paths[1])
        QTest.mouseClick(card,Qt.LeftButton, pos=card.rect().center())
        assert g.get_selected_paths()==[s.paths[1]]
        g.set_node(s.parent)
        assert wait_until(lambda: g.scroll_area.isEnabled() and s.paths[0] in _paths(g)
                                  and s.paths[1] not in _paths(g), timeout=1.5)
    finally:
        release.set()
    assert wait_until(lambda: _settled(g) and 'Cat' in _tags(g))
    assert 'other-only' not in _tags(g)
    assert s.paths[1] not in _paths(g)

def test_statistics_cache_is_reused_until_a_real_mutation(surface, monkeypatch):
    s=surface;g=s.g
    assert wait_until(lambda: _settled(g))
    view_path=s.paths[1]
    s.storage.move_resources_to([view_path], s.other, copy=False, source_node=s.parent)
    s.storage.apply_tags([view_path], ['other-only'], 'add')
    g.entry_model.invalidate()
    calls=[]
    real_counts=s.storage.subtree_resource_counts
    real_tags=s.storage.tag_usage
    def read_counts():
        calls.append(('counts', None))
        return real_counts()
    def read_tags(*, node_id=None):
        calls.append(('tags', node_id))
        return real_tags(node_id=node_id)
    monkeypatch.setattr(s.storage,'subtree_resource_counts',read_counts)
    monkeypatch.setattr(s.storage,'tag_usage',read_tags)
    for scope in (s.other,s.parent,s.other,s.parent):
        g.set_node(scope)
        assert wait_until(lambda: _settled(g) and g.current_node==scope)
    assert calls.count(('counts',None))==calls.count(('tags',None))==1
    assert calls.count(('tags',s.other))==calls.count(('tags',s.parent))==1
    assert 'Cat' in _tags(g) and 'other-only' not in _tags(g)
    assert wait_until(lambda: any(getattr(c,'image_path',None)==s.paths[0] for c in g._all_card_widgets))
    existing=next(c for c in g._all_card_widgets if getattr(c,'image_path',None)==s.paths[0])
    s.storage.apply_tags([s.paths[0]],['added-now'],'add')
    g.refresh_content_incremental(reason='quick_tag', paths=[s.paths[0]], parents=set())
    assert wait_until(lambda: _settled(g) and _tags(g).get('added-now')==1)
    assert existing in g._all_card_widgets
    assert calls.count(('counts',None))==calls.count(('tags',None))==2


def test_stale_statistics_payload_cannot_publish_after_commit(surface, monkeypatch):
    s=surface;g=s.g
    assert wait_until(lambda: _settled(g))
    s.storage.apply_tags([s.paths[0]], ['first-revision'], 'add')
    entered=threading.Event();release=threading.Event()
    read_statistics=g.entry_model.read_statistics
    def held(*args):
        result=read_statistics(*args)
        if not entered.is_set():
            entered.set()
            assert release.wait(6)
        return result
    monkeypatch.setattr(g.entry_model,'read_statistics',held)
    try:
        g.refresh_content_incremental(reason='quick_tag', paths=[s.paths[0]], parents=set())
        assert wait_until(entered.is_set, timeout=3)
        s.storage.apply_tags([s.paths[0]], ['first-revision'], 'remove')
        s.storage.apply_tags([s.paths[0]], ['committed-revision'], 'add')
        shown=[]
        original=g._show_tag_items
        def show(items):
            shown.extend(t.name for t in items if t.count)
            original(items)
        monkeypatch.setattr(g,'_show_tag_items',show)
        g.refresh_content_incremental(reason='quick_tag', paths=[s.paths[0]], parents=set())
        assert g.scroll_area.isEnabled() and s.paths[0] in _paths(g)
    finally:
        release.set()
    assert wait_until(lambda: _settled(g) and _tags(g).get('committed-revision')==1)
    assert 'first-revision' not in shown


def test_gallery_only_refreshes_on_committed_import_delta(surface, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock
    from services.library_index import ROOT
    s=surface;g=s.g
    assert wait_until(lambda: _settled(g))
    refresh=Mock(wraps=g.refresh_content_incremental)
    invalidate=Mock(wraps=g.renderer.loader.invalidate)
    monkeypatch.setattr(g,'refresh_content_incremental',refresh)
    monkeypatch.setattr(g.renderer.loader,'invalidate',invalidate)
    s.storage.index.add_membership(s.storage._resource_id(s.paths[1]),s.other)
    paths={s.paths[1]}
    parents={s.other,ROOT}
    g.imports.resources_committed.emit(paths,parents)
    request=SimpleNamespace(paths=list(paths),target=SimpleNamespace(parent_node=s.other),operation=None)
    g.imports.files_finished.emit(request)
    assert refresh.call_count==1 and refresh.call_args.kwargs['parents']==parents
    invalidate.assert_called_once_with(paths)
