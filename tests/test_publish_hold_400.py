"""Offscreen experiment: verify FIFO file/bitmap delivery, never the system clipboard."""
from pathlib import Path
from time import monotonic
import os

import pytest
from PySide6.QtCore import QMimeData, QTimer
from PySide6.QtGui import QColor, QImage

from services.send_target import SendResult
from test_send_delivery_transactions import install_real_catalog, transaction


_PALETTE = {'a': '#21a6b8', 'b': '#e133df', 'c': '#1a8a37'}


class _SmallCatalog:
    def __init__(self, paths):
        self.entries = {file: {'id': f'test-{label}'} for label, file in paths.items()}

    def resource(self, path):
        return self.entries.get(path)

    def available_resource_id(self, path, *, revalidate):
        item = self.resource(path)
        return item['id'] if item and Path(path).is_file() else None


def make_lab(t, monkeypatch, window_ms=400, *, real_catalog=False):
    paths = {label: t.path(label) for label in _PALETTE}
    for label, path in paths.items():
        img = QImage(17, 18, QImage.Format.Format_RGBA8888)
        img.fill(QColor(_PALETTE[label]))
        assert img.save(path, 'PNG')
    if real_catalog:
        index, _ = install_real_catalog(t, paths['a'])
        for label in 'bc':
            index.register(paths[label])
    else:
        index = t.storage.index = t.storage.availability = _SmallCatalog(paths)
    # Use a fast available-resource port to isolate the protected timing.
    # The product's worker, actual bitmap/file preparation and FIFO are live.
    t.service._publish_hold_seconds = window_ms / 1000
    published, inputs, received, gestures = [], [], [], []

    def send(label):
        gestures.append((label, monotonic()))
        path = paths[label]
        t.service.send(path, t.clipboard, t.storage,
                       lambda result: t.outcomes.append((result, t.service.last_outcome.reason)),
                       expected_resource_id=index.resource(path)['id'], expected_library=index)

    real_publish = t.clipboard.publish_prepared

    def publish(data):
        result = real_publish(data)
        if result:
            published.append((Path(data[0]).stem, monotonic(), t.clipboard.publication_ticket()))
        return result
    monkeypatch.setattr(t.clipboard, 'publish_prepared', publish)

    def read():
        mime = t.port.mimeData()
        path = Path(mime.urls()[0].toLocalFile())
        bitmap = mime.imageData()
        decode = QImage(str(path))
        received.append((path, bitmap.pixelColor(0, 0).name(),
                         decode.pixelColor(16, 17).name(), monotonic(), bitmap.size()))

    def injector(delay_ms, then=None):
        def paste():
            inputs.append((monotonic(), t.clipboard.publication_ticket()))
            QTimer.singleShot(delay_ms, t.service, read)
            if then:
                then(len(inputs))
            return True
        t.service.injector.paste = paste
    return paths, send, injector, published, inputs, received, gestures


def expect_outputs(received, sequence):
    assert [p.stem for p, *_ in received] == list(sequence)
    assert [bitmap for _, bitmap, *_ in received] == [_PALETTE[l] for l in sequence]
    assert [decoded for _, _, decoded, *_ in received] == [_PALETTE[l] for l in sequence]
    assert [(size.width(), size.height()) for *_, size in received] == [(17, 18)] * len(sequence)


@pytest.mark.parametrize(('delay','window','second_click','expected'), [
    (10, 0, 50, 'ab'),
    (10, 400, 50, 'ab'),
    (320, 0, 100, 'bb'),
    (320, 400, 100, 'ab'),
    (535, 400, 100, 'bb'),
])
def test_quick_and_slow_mixed_images(transaction, monkeypatch, delay, window, second_click, expected):
    t = transaction
    _, send, injector, published, inputs, received, gestures = make_lab(t, monkeypatch, window)
    injector(delay, lambda count: QTimer.singleShot(second_click, t.service, lambda: send('b'))
             if count == 1 else None)
    send('a')
    t.until(lambda: len(received) == len(t.outcomes) == 2 and not t.service.busy)
    expect_outputs(received, expected)
    assert [name for name, *_ in published] == ['a', 'b']
    assert t.outcomes == [(SendResult.SENT, 'input_submitted')] * 2
    gap = 1000 * (inputs[1][0] - inputs[0][0])
    wait = 1000 * (inputs[1][0] - gestures[1][1])
    if window:
        assert gap >= 399.5
        assert gap < 1000
    if delay > second_click and not window:
        assert gap < delay
    actual_read_times = [f'{1000*(item[3]-inputs[i][0]):.1f}' for i,item in enumerate(received)]
    print(f'window={window} first_read={delay} click={second_click}: received={expected}; '
          f'input_gap={gap:.1f}ms click_to_B={wait:.1f}ms received_at={actual_read_times}')


def test_burst_mixed_items_keep_each_publication_separate(transaction, monkeypatch):
    t = transaction
    _, send, injector, published, inputs, received, _ = make_lab(t, monkeypatch)
    injector(320)
    for label in 'abcb':
        send(label)
    t.until(lambda: len(received) == len(t.outcomes) == 4 and not t.service.busy)

    expect_outputs(received, 'abcb')
    assert t.outcomes == [(SendResult.SENT, 'input_submitted')] * 4
    assert [label for label, *_ in published] == list('abcb')
    assert len({ticket for _, _, ticket in published}) == 4
    gaps = [1000 * (b[0] - a[0]) for a,b in zip(inputs, inputs[1:])]
    assert all(gap >= 399.5 for gap in gaps)
    print('abcb input gaps:', ', '.join(f'{gap:.1f}ms' for gap in gaps))


def test_same_publish_identity_reuses_clipboard_and_extends_only_until_last_paste(transaction, monkeypatch):
    t = transaction
    _, send, injector, published, inputs, received, _ = make_lab(t, monkeypatch)
    def then(count):
        if count == 1:
            QTimer.singleShot(90, t.service, lambda: send('a'))
        elif count == 2:
            QTimer.singleShot(90, t.service, lambda: send('a'))
            QTimer.singleShot(110, t.service, lambda: send('b'))
    injector(320, then)
    send('a')
    t.until(lambda: len(received) == len(t.outcomes) == 4 and not t.service.busy)

    expect_outputs(received, 'aaab')
    assert [label for label, *_ in published] == ['a', 'b']
    assert inputs[0][1] == inputs[1][1] == inputs[2][1] != inputs[3][1]
    gaps = [1000 * (b[0] - a[0]) for a,b in zip(inputs, inputs[1:])]
    assert gaps[0] < 300 and gaps[1] < 300 and gaps[2] >= 399.5
    print('aaab input gaps:', ', '.join(f'{gap:.1f}ms' for gap in gaps))


@pytest.mark.parametrize(('obstacle','reason'), [
    ('foreign_copy','clipboard_changed'), ('different_focus','foreground_changed'),
    ('changed_library','library_changed'), ('changed_source','resource_changed'),
])
def test_held_successor_cancels_instead_of_overwriting_a_user_change(transaction, monkeypatch, obstacle, reason):
    t = transaction
    paths, send, injector, published, inputs, received, _ = make_lab(t, monkeypatch)

    def intervene():
        assert t.service._active.held_for_previous
        if obstacle == 'foreign_copy':
            external = QMimeData()
            external.setText('synthetic-user-copy')
            t.port.data, t.port.owner = external, False
            t.port.dataChanged.emit()
        elif obstacle == 'different_focus':
            monkeypatch.setattr(t.service.api, 'foreground', lambda: 201)
        elif obstacle == 'changed_library':
            t.storage.index = object()
        elif obstacle == 'changed_source':
            # Deliberately don't bump catalog revision: source generation differs.
            p = Path(paths['b'])
            s = p.stat()
            os.utime(p, ns=(s.st_atime_ns, s.st_mtime_ns + 1_000_000_000))

    real_hold = t.service._respect_publish_hold
    mutated = []
    def hold_and_intervene(req, data):
        result = real_hold(req, data)
        if req.held_for_previous and not mutated:
            mutated.append(True)
            intervene()
        return result
    monkeypatch.setattr(t.service, '_respect_publish_hold', hold_and_intervene)
    # Observe A before deliberately overwriting it with a user copy.
    injector(10, lambda count: QTimer.singleShot(40, t.service, lambda: send('b'))
             if count == 1 else None)
    send('a')
    t.until(lambda: len(t.outcomes) == 2 and not t.service.busy)

    assert mutated and len(inputs) == 1
    expect_outputs(received, 'a')
    assert t.outcomes == [(SendResult.SENT, 'input_submitted'), (SendResult.CANCELLED, reason)]
    assert [name for name, *_ in published] == ['a']
    assert t.kept == [paths['a']]
    if obstacle == 'foreign_copy':
        assert t.port.mimeData().text() == 'synthetic-user-copy'


def test_setting_changes_actual_format_of_same_library_image_does_not_reuse(transaction, monkeypatch):
    t = transaction
    _,send,injector,published,inputs,received,_ = make_lab(t, monkeypatch)
    target_formats = []
    def then(count):
        mime = t.port.mimeData()
        target_formats.append(Path(mime.urls()[0].toLocalFile()).suffix)
        if count == 1:
            t.clipboard.config_service.get = lambda key, default=None: True if key=='convert_static_to_gif' else default
            QTimer.singleShot(50, t.service, lambda: send('a'))
    injector(10, then)
    send('a')
    t.until(lambda: len(received) == len(t.outcomes) == 2 and not t.service.busy)
    assert target_formats == ['.png','.gif']
    assert len(published) == 2 and inputs[0][1] != inputs[1][1]
    assert (inputs[1][0] - inputs[0][0]) * 1000 >= 399.5

def test_real_catalog_same_resource_is_still_one_publication(transaction, monkeypatch):
    t = transaction
    _, send, injector, published, inputs, received, _ = make_lab(t, monkeypatch, real_catalog=True)
    injector(10)
    for label in 'aa':
        send(label)
    t.until(lambda: len(received) == len(t.outcomes) == 2 and not t.service.busy)
    expect_outputs(received, 'aa')
    assert [name for name, *_ in published] == ['a']
    assert inputs[0][1] == inputs[1][1]
    print(f'real catalog same image, no hold added: input gap={(inputs[1][0]-inputs[0][0])*1000:.1f}ms')

@pytest.mark.parametrize('change', ['ocr', 'import'])
def test_held_payload_ignores_unrelated_writes_between_worker_and_publish(transaction, monkeypatch, change):
    t = transaction
    paths, send, injector, published, inputs, received, _ = make_lab(t, monkeypatch, window_ms=1800, real_catalog=True)
    index = t.storage.index
    changes = []

    def write_unrelated():
        if change == 'ocr':
            rid = index.resource(paths['b'])['id']
            state = index.ocr_info(rid)
            assert index.commit_ocr(rid, {'text': 'Text ' + str(len(changes))}, revision=state['revision'],
                                    source='test-source', version='test-version')
        else:
            index.register(t.path('other-' + str(len(changes))))
        changes.append(change)

    original_hold = t.service._respect_publish_hold

    def advance_hold(request, data):
        result = original_hold(request, data)
        if request.held_for_previous and not changes:
            write_unrelated()
        return result

    original_queue = t.clipboard._queue_preparation

    def queue(prepare, complete):
        def after_worker(data, error):
            if t.service._active is not None and t.service._active.held_for_previous:
                write_unrelated()
            complete(data, error)
        original_queue(prepare, after_worker)

    monkeypatch.setattr(t.service, '_respect_publish_hold', advance_hold)
    monkeypatch.setattr(t.clipboard, '_queue_preparation', queue)
    injector(10, lambda count: QTimer.singleShot(40, t.service, lambda: send('b'))
             if count == 1 else None)
    send('a')
    t.until(lambda: len(t.outcomes) == 2 and not t.service.busy)
    assert len(changes) >= 2  # writes both during the hold and just before publication
    assert t.outcomes == [(SendResult.SENT, 'input_submitted')] * 2
    t.until(lambda: len(received) == 2)
    expect_outputs(received, 'ab')
    assert [name for name, *_ in published] == ['a', 'b']
    assert (inputs[1][0] - inputs[0][0]) * 1000 >= 1799.5


def test_catalog_rebind_after_prepare_callback_does_not_publish_old_path(transaction, monkeypatch):
    t = transaction
    path = t.path('a')
    index, identity = install_real_catalog(t, path)
    new_path = t.path('replacement')
    queue = t.clipboard._queue_preparation
    calls = []

    def rebind_before_delivery(prepare, complete):
        def after_worker(data, error):
            calls.append(data)
            if len(calls) == 1:
                index.rebind(identity, new_path)
            complete(data, error)
        queue(prepare, after_worker)

    monkeypatch.setattr(t.clipboard, '_queue_preparation', rebind_before_delivery)
    t.service.send(path, t.clipboard, t.storage,
                   lambda result: t.outcomes.append((result, t.service.last_outcome.reason)),
                   expected_resource_id=identity, expected_library=index)
    t.until(lambda: bool(t.outcomes) and not t.service.busy)
    assert calls[0] is not None and Path(path).is_file()
    assert index.resource(new_path)['id'] == identity
    assert t.outcomes == [(SendResult.CANCELLED, 'resource_changed')]
    assert not t.seen and not t.kept
