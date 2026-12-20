
"""Exercise real Telegram Submit with an offline, deliberately gated downloader."""
from io import BytesIO
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest
from PIL import Image
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from fluent_ui.views.tg_sticker_view import TGStickerInterface
from services.library_index import ROOT
from test_phase2_interaction import surface, wait_until


class OfflineTool:
    current_pack = SimpleNamespace(name='fixture', title='Fixture', total_count=2)
    all_stickers = [SimpleNamespace(index=i,file_id=str(i)) for i in range(2)]

    def __init__(self, gallery, fetch):
        self.gallery = gallery
        self.downloader = SimpleNamespace(get_file_path=lambda s:s, download_file_bytes=fetch)

    def _has_running_task(self):
        return False

    def window(self):
        return self.gallery

    def _get_configured_downloader(self):
        return self.downloader


@pytest.mark.parametrize('after_first', ['rename', 'replace'])
def test_actual_tg_import_first_category_card_usable_before_tail(surface, after_first):
    g, storage = surface.g, surface.storage
    target = storage.create_node('TG_fixture')
    g.sidebar.refresh_list(node_id=target)
    g.set_node(target)
    assert wait_until(lambda: g._location_future is None and g.scroll_area.isEnabled(), timeout=8)
    queue = g.imports
    entered, release = Event(), Event()

    def fetch(which):
        if which == '1':
            entered.set()
            assert release.wait(20)
        buf = BytesIO()
        Image.new('RGB',(18,16),('black','purple')[int(which)]).save(buf,'PNG')
        return buf.getvalue()

    notices = []
    queue.resources_committed.connect(lambda p,n:notices.append((p,n)))
    rid = TGStickerInterface._executeImport(OfflineTool(g,fetch),None)
    try:
        assert wait_until(entered.is_set, timeout=14)
        def first_card():
            cards = (card for card in g._all_card_widgets if getattr(card,'image_path',None) and card.isVisible())
            return next(cards,None)
        assert wait_until(first_card, timeout=14)
        card = first_card()
        first = card.image_path
        first_id = storage._resource_id(first)
        assert storage.index.content(target)[0]['id'] == first_id
        assert queue.worker is not None and not queue.worker.isFinished()
        assert any(first in paths and parents == {ROOT,target} for paths,parents in notices)
        QTest.mouseClick(card, Qt.LeftButton)
        assert g.get_selected_paths() == [first]
        if after_first == 'rename':
            storage.rename_node(target,'Renamed during import')
        else:
            storage.delete_node(target)
            replacement = storage.create_node('TG_fixture')
    finally:
        release.set()

    expected = 'completed' if after_first == 'rename' else 'failed'
    assert wait_until(lambda: queue.requests[rid].state == expected and queue.worker is None, timeout=15)
    assert Path(first).is_file() and storage.index.resource(first)['id'] == first_id
    if after_first == 'rename':
        assert storage.index.node(target)['name'] == 'Renamed during import'
        assert len(storage.index.content(target)) == 2
        assert queue.requests[rid].saved == 2
    else:
        assert storage.index.content(replacement) == []
        assert queue.requests[rid].saved == 1 and queue.requests[rid].result['target_lost']

