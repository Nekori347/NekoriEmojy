"""Production clipboard prepare/publish using an isolated Qt clipboard port."""
import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier, get_ident
from time import time

import pytest
from PIL import Image
from PySide6.QtCore import QEventLoop, QObject, QMimeData, QTimer, Signal
from PySide6.QtWidgets import QApplication

from services.clipboard import ClipboardService
from services.config import ConfigService
from services.send_format import configured_send_format


class ClipboardPort(QObject):
    dataChanged = Signal()

    def __init__(self):
        super().__init__()
        self.payload = QMimeData()
        self.writes = 0
        self.owns = False

    def ownsClipboard(self):
        return self.owns

    def mimeData(self):
        return self.payload

    def setMimeData(self, payload):
        self.payload = payload
        self.writes += 1
        self.owns = True
        self.dataChanged.emit()

    def replace_externally(self):
        self.payload = QMimeData()
        self.owns = False
        self.dataChanged.emit()


@pytest.fixture
def service(tmp_path, monkeypatch):
    monkeypatch.setenv('NEKORI_APP_DATA', str(tmp_path / 'app'))
    app = QApplication.instance() or QApplication([])
    port = ClipboardPort()
    return ClipboardService(clipboard_port=port), port, app


def _sample(path):
    image = Image.new('RGBA', (32, 32))
    image.putdata([(i % 256, i * 3 % 256, 255, i * 5 % 256) for i in range(1024)])
    image.save(path)
    return path


def _offer(port):
    assert port.mimeData().hasImage()
    return Path(port.mimeData().urls()[0].toLocalFile())


def test_modes_real_qt_mime_and_renamed_private_cache(service, tmp_path, monkeypatch):
    clipboard, port, _ = service
    path = _sample(tmp_path / 'source.png')
    for mode in ('original', 'gif', 'webp', 'original', 'gif', 'webp'):
        prepared = clipboard.prepare_image(path, mode)
        assert clipboard.publish_prepared(prepared)
        out = _offer(port)
        assert out.parent.parent == clipboard._payload_cache.exports
        assert out.suffix == ('.png' if mode == 'original' else '.' + mode)
        assert clipboard._publication.requested_format == clipboard._publication.effective_format == mode
        assert clipboard._publication.fallback_reason is None
        assert not port.mimeData().hasFormat('image/gif')
        assert not port.mimeData().hasFormat('image/webp')
        if mode == 'webp':
            with Image.open(out) as a, Image.open(path) as b:
                assert a.convert('RGBA').tobytes() == b.convert('RGBA').tobytes()
        if mode == 'original':
            assert out.read_bytes() == path.read_bytes()

    private = next(clipboard._payload_cache.derivatives.glob('*.webp'))
    out = _offer(port)
    previous = out.read_bytes()
    # Simulate a receiver modifying the offered file in place. This cannot
    # contaminate the private derivative or be reused as the next file offer.
    out.write_bytes(b'external tampering')
    assert private.read_bytes() == previous
    new = clipboard.prepare_image(path, 'webp')
    assert clipboard.publish_prepared(new)
    assert _offer(port) != out
    assert _offer(port).read_bytes() == previous
    assert out.read_bytes() == b'external tampering'

    for malformed in (b'', b'random bad data', path.read_bytes()):
        # A zero-byte file, undecodable bytes and an incorrect codec all miss.
        private.write_bytes(malformed)
        renewed = clipboard.prepare_image(path, 'webp')
        assert renewed.effective_format == 'webp'
        assert private.read_bytes() == previous


def test_fallback_metadata_and_source_version(service, tmp_path, monkeypatch):
    clipboard, port, _ = service
    path = _sample(tmp_path / 'source.png')
    monkeypatch.setattr(clipboard, '_convert_static_to_1frame_gif', lambda *_args: None)
    data = clipboard.prepare_image(path, 'gif')
    assert (data.requested_format, data.effective_format, data.fallback_reason) == (
        'gif', 'original', 'conversion_failed')
    assert clipboard.publish_prepared(data)
    assert clipboard._publication.fallback_reason == 'conversion_failed'
    assert _offer(port).read_bytes() == path.read_bytes()
    Image.new('RGB', (40, 40), 'white').save(path)
    updated = clipboard.prepare_image(path, 'gif')
    assert not data.still_current(path)
    assert data[0] != updated[0]


def test_native_animation_formats_stay_exact(service, tmp_path):
    clipboard, port, _ = service
    for ext in ('gif', 'png', 'webp'):
        path = tmp_path / ('animated.' + ext)
        first = Image.new('RGBA', (24, 24), 'red')
        second = Image.new('RGBA', (24, 24), 'blue')
        first.save(path, save_all=True, append_images=[second], duration=90, loop=0)
        for mode in ('original','gif','webp'):
            data = clipboard.prepare_image(path, mode)
            assert data.effective_format == 'original' and data.fallback_reason is None
            assert clipboard.publish_prepared(data)
            out = _offer(port)
            assert out.read_bytes() == path.read_bytes()
            with Image.open(out) as im:
                assert im.n_frames == 2


def test_single_flight_and_restart_hit(service, tmp_path, monkeypatch):
    clipboard, _port, _ = service
    path = _sample(tmp_path / 'source.png')
    # Instantiate service-owned cache before testing same-key worker races.
    clipboard.prepare_image(path, 'original')
    count = []
    original = clipboard._convert_static_to_1frame_gif
    def observe(*args):
        count.append(1)
        return original(*args)
    monkeypatch.setattr(clipboard, '_convert_static_to_1frame_gif', observe)
    barrier = Barrier(8)
    def request(_):
        barrier.wait()
        return clipboard.prepare_image(path, 'gif')
    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(request, range(8)))
    assert len(count) == 1
    assert len(results) == 8 and len({r[0] for r in results}) == 1
    second = ClipboardService(clipboard_port=ClipboardPort())
    def forbidden(*args):
        pytest.fail('Valid private derivative must survive a restart')
    monkeypatch.setattr(second, '_convert_static_to_1frame_gif', forbidden)
    assert second.prepare_image(path, 'gif').effective_format == 'gif'


def test_publication_refuses_stale_precommit_clipboard_ticket(service, tmp_path):
    clipboard, port, _ = service
    data = clipboard.prepare_image(_sample(tmp_path / 'source.png'), 'webp')
    data.expected_clipboard_ticket = clipboard.delivery_revision()
    port.replace_externally()
    assert not clipboard.publish_prepared(data)
    assert data.publication_refusal == 'clipboard_changed'
    assert port.writes == 0



def test_adapter_checks_target_at_commit_without_stat(service, tmp_path):
    clipboard, port, _ = service
    path = _sample(tmp_path / 'source.png')
    data = clipboard.prepare_image(path, 'webp')
    data.still_current = lambda *_: pytest.fail('No source stat in native GUI publication')
    data.prepublication_target_change = lambda: 'focus_changed'
    assert not clipboard.publish_prepared(data)
    assert data.publication_refusal == 'focus_changed'
    assert port.writes == 0
    data.prepublication_target_change = None
    assert clipboard.publish_prepared(data)


def test_delayed_worker_revalidates_unmanaged_source_and_offer(service, tmp_path):
    clipboard, port, _ = service
    gui_id = get_ident()
    class Availability:
        def verify_prepared(self, path, data):
            assert get_ident() != gui_id
            return data.still_current(path)

    for change in ('source', 'offer'):
        path = _sample(tmp_path / (change + '.png'))
        data = clipboard.prepare_image(path, 'webp')
        if change == 'source':
            Image.new('RGBA', (48, 48), 'orange').save(path)
        else:
            Path(data[0]).write_bytes(b'changed while waiting for handoff')
        results = []
        loop = QEventLoop()
        def completed(payload, error):
            results.append((payload, error))
            loop.quit()
        clipboard.revalidate_prepared_async(path, data, completed, availability=Availability())
        QTimer.singleShot(3000, loop.quit)
        loop.exec()
        assert results == [(None, '')]
        assert port.writes == 0


def test_export_cleanup_keeps_pending_and_retired_offers(service, tmp_path):
    clipboard, port, _ = service
    first = clipboard.prepare_image(_sample(tmp_path / 'first.png'), 'gif')
    second = clipboard.prepare_image(_sample(tmp_path / 'second.png'), 'webp')
    assert clipboard.publish_prepared(first)
    first_file, second_file = Path(first[0]), Path(second[0])
    cache = clipboard._payload_cache
    now = time()
    for file in (first_file, second_file):
        os.utime(file.parent, (now - 8*86400, now - 8*86400))
    cache.sweep(allow_exports=True)
    assert first_file.exists() and second_file.exists()
    del first
    port.replace_externally()
    cache._next_scan.clear()
    cache.sweep(allow_exports=True)
    assert first_file.exists()
    clipboard._retired_pins.clear()  # Simulate end of grace.
    del second
    cache._next_scan.clear()
    cache.sweep(allow_exports=True)
    assert not first_file.exists() and not second_file.exists()


@pytest.mark.parametrize('loaded,expected,legacy', [
    ({},'gif',True),
    ({'convert_static_to_gif':True},'gif',True),
    ({'convert_static_to_gif':False},'original',False),
    ({'static_send_format':'unknown','convert_static_to_gif':False},'original',False),
    ({'static_send_format':'webp','convert_static_to_gif':True},'webp',False),
])
def test_settings_restore_and_legacy_projection(tmp_path, loaded, expected, legacy):
    path = tmp_path / 'config.json'
    path.write_text(json.dumps(loaded), encoding='utf-8')
    config = ConfigService(tmp_path)
    assert configured_send_format(config) == expected
    assert config.get('convert_static_to_gif') is legacy
    assert json.loads(path.read_text(encoding='utf-8')) == loaded
    config.set('static_send_format','webp')
    # Some fixtures already entered WebP through a lazy-load migration.
    config.set('language','en')
    stored = json.loads(path.read_text(encoding='utf-8'))
    assert stored['static_send_format']=='webp'
    assert stored['convert_static_to_gif'] is False
