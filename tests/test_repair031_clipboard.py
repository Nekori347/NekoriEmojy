"""A send has one resource version at its actual publication boundary."""
from pathlib import Path
import hashlib
import os

import pytest
from PySide6.QtGui import QImage
from services.config import ConfigService
from services.storage import StorageService
from services.send_target import SendResult
from test_send_delivery_transactions import transaction


@pytest.mark.parametrize('phase', ['before_publish', 'after_publish'])
def test_normalized_replacement_crossing_clipboard_publication(transaction, tmp_path, monkeypatch, phase):
    t = transaction
    root = StorageService(tmp_path / 'gallery', config=ConfigService(tmp_path / 'conf'))
    path, duplicate = root.save_file(t.path('a'), strict=True)
    assert path and not duplicate
    before = Path(path).read_bytes()
    after = Path(t.path('b')).read_bytes()
    rid = root.index.resource(path)['id']
    t.service._publish_hold_seconds = .4
    actual = t.clipboard.publish_prepared
    previous = t.port.mimeData()
    previous.setText('preserve this clipboard')
    observed = []

    def replace():
        root.replace_normalized(path, (after, '.png', hashlib.md5(after).hexdigest()))
        assert root.index.resource(path)['id'] == rid
        assert Path(path).read_bytes() == after

    def at_boundary(data):
        if phase == 'before_publish':
            replace()
        accepted = actual(data)
        if phase == 'after_publish':
            replace()
        return accepted

    monkeypatch.setattr(t.clipboard, 'publish_prepared', at_boundary)
    t.service.send(path, t.clipboard, root,
                   lambda result: observed.append((result, t.service.last_outcome.reason)),
                   expected_resource_id=rid, expected_library=root.index)
    t.until(lambda: observed and not t.service.busy)
    if phase == 'before_publish':
        assert observed == [(SendResult.CANCELLED, 'resource_changed')]
        assert t.port.mimeData() is previous and previous.text() == 'preserve this clipboard'
    else:
        assert observed == [(SendResult.COPIED_ONLY, 'resource_changed')]
        mime = t.port.mimeData()
        url_file = Path(mime.urls()[0].toLocalFile())
        assert url_file.read_bytes() == before
        assert mime.imageData().pixelColor(0, 0) == QImage(str(url_file)).pixelColor(0, 0)
    assert not t.seen



def test_copy_only_url_remains_usable_after_edit_delete_and_subsequent_send(transaction, monkeypatch):
    t = transaction
    source = Path(t.path('a'))
    next_path = Path(t.path('b'))
    original_bytes = source.read_bytes()
    t.service._publish_hold_seconds = .4
    monkeypatch.setattr(t.service.api, 'foreground', lambda: 0)
    t.send(str(source))
    t.until(lambda: len(t.outcomes) == 1 and not t.service.busy)
    assert t.outcomes == [(SendResult.COPIED_ONLY, 'no_target')]
    offered = Path(t.port.mimeData().urls()[0].toLocalFile())
    assert offered != source
    source.write_bytes(next_path.read_bytes())
    source.unlink()
    t.send(str(next_path))
    t.until(lambda: len(t.outcomes) == 2 and not t.service.busy)
    assert t.outcomes[-1] == (SendResult.COPIED_ONLY, 'no_target')
    assert not t.seen
    assert offered.read_bytes() == original_bytes


def test_snapshot_retention_pins_live_offer_and_does_not_accumulate_old_versions(transaction, monkeypatch):
    from time import time
    from services.send_payload_cache import EXPORT_GRACE_SECONDS
    t = transaction
    clock = [1.0]
    monkeypatch.setattr('services.clipboard.monotonic', lambda: clock[0])
    paths = [t.path(n) for n in ('a', 'b', 'c')]
    prepared = [t.clipboard.prepare_image(path, False) for path in paths[:2]]
    assert t.clipboard.publish_prepared(prepared[0])
    now = time()
    folders = [Path(data[0]).parent for data in prepared]
    for folder in folders:
        os.utime(folder, (now - 8 * 86400, now - 8 * 86400))
    # The second prepared payload is deliberately released before sweeping;
    # an in-flight worker result is pinned until no request can publish it.
    prepared.pop()
    clock[0] += EXPORT_GRACE_SECONDS + 1
    t.clipboard.prepare_image(paths[2], False)
    # Preparing a successor no longer executes cache retirement on its worker.
    assert folders[1].exists()
    t.clipboard._maintain_payload_cache()
    t.until(lambda: t.clipboard._maintenance_task is None)
    assert Path(prepared[0][0]).read_bytes() == Path(paths[0]).read_bytes()
    assert not folders[1].exists()


@pytest.mark.parametrize('replace_other', [False, True])
def test_held_second_delivery_is_rechecked_inside_publication(transaction, tmp_path, monkeypatch, replace_other):
    t = transaction
    storage = StorageService(tmp_path / 'gallery', config=ConfigService(tmp_path / 'conf'))
    paths = [storage.save_file(t.path(label), strict=True)[0] for label in ('a', 'b')]
    ids = [storage.index.resource(path)['id'] for path in paths]
    t.service._publish_hold_seconds = .4
    entered_hold = []
    hold = t.service._respect_publish_hold
    def track_hold(req, data):
        # Inject B at the start of a real 400ms window, irrespective of how
        # long this host needed to prepare B. Leave the timer, version
        # revalidation, actual publication and real storage mutation intact.
        if req.path == paths[1] and not entered_hold:
            from dataclasses import replace
            from time import monotonic
            previous = t.service._held_publication
            assert previous is not None
            t.service._held_publication = replace(previous, until=monotonic() + .4)
        waiting = hold(req, data)
        if req.path == paths[1] and req.held_for_previous:
            entered_hold.append(True)
        return waiting
    monkeypatch.setattr(t.service, '_respect_publish_hold', track_hold)
    publish = t.clipboard.publish_prepared
    first_offer = []
    def intervene(data):
        if data.source_stamp[0] == os.path.normcase(os.path.abspath(paths[1])):
            assert entered_hold
            path = paths[0] if replace_other else paths[1]
            incoming = Path(t.path('a' if not replace_other else 'b')).read_bytes()
            storage.replace_normalized(path, (incoming, '.png', hashlib.md5(incoming).hexdigest()))
        accepted = publish(data)
        if not first_offer:
            first_offer.append(t.port.mimeData())
        return accepted
    monkeypatch.setattr(t.clipboard, 'publish_prepared', intervene)
    for path, rid in zip(paths, ids):
        t.service.send(path, t.clipboard, storage,
                       lambda r: t.outcomes.append((r, t.service.last_outcome.reason)),
                       expected_resource_id=rid, expected_library=storage.index)
    t.until(lambda: len(t.outcomes) == 2 and not t.service.busy)
    assert entered_hold and t.outcomes[0] == (SendResult.SENT, 'input_submitted')
    if not replace_other:
        assert t.outcomes[1] == (SendResult.CANCELLED, 'resource_changed')
        assert len(t.seen) == 1 and t.port.mimeData() is first_offer[0]
    else:
        assert t.outcomes[1] == (SendResult.SENT, 'input_submitted')
        assert len(t.seen) == 2 and t.port.mimeData() is not first_offer[0]
        assert Path(t.seen[1]).read_bytes() == Path(paths[1]).read_bytes()



@pytest.mark.parametrize('ext', ['GIF', 'WEBP'])
def test_conversion_setting_preserves_existing_animation_in_file_offer(transaction, tmp_path, ext):
    from PIL import Image
    t = transaction
    source = tmp_path / ('animated.' + ext.lower())
    a, b = (Image.new('RGB', (6, 6), c) for c in ('red', 'blue'))
    a.save(source, format=ext, save_all=True, append_images=[b], duration=100, loop=0)
    t.clipboard.config_service.get = lambda key, default=None: True if key == 'convert_static_to_gif' else default
    t.service._publish_hold_seconds = .4
    t.send(str(source))
    t.until(lambda: t.outcomes and not t.service.busy)
    assert t.outcomes == [(SendResult.SENT, 'input_submitted')]
    offer = Path(t.seen[0])
    assert offer != source and offer.suffix == source.suffix and offer.read_bytes() == source.read_bytes()
    with Image.open(offer) as animation:
        assert animation.n_frames == 2
