"""No preparation for requests already invalidated by an external clipboard copy."""
from pathlib import Path
import pytest
from PySide6.QtCore import QMimeData
from services.send_target import SendResult
from test_publish_hold_400 import make_lab
from test_send_delivery_transactions import transaction


@pytest.mark.parametrize('during', ['first_prepare', 'distinct_hold'])
def test_external_copy_cancels_stale_queue_before_next_payload_preparation(
        transaction, monkeypatch, during):
    t = transaction
    _, send, injector, published, inputs, _, _ = make_lab(t, monkeypatch)
    injector(0)
    actual = t.clipboard.prepare_image_async
    preparations = []
    foreign = QMimeData()
    foreign.setText('external clipboard')
    def external():
        t.port.data, t.port.owner = foreign, False
        t.port.dataChanged.emit()

    def prepare(path, complete, *, availability):
        label = Path(path).stem
        preparations.append(label)
        def prepared(data, error):
            if during == 'first_prepare' and label == 'a':
                external()
            complete(data, error)
        return actual(path, prepared, availability=availability)
    monkeypatch.setattr(t.clipboard, 'prepare_image_async', prepare)
    old_hold = t.service._respect_publish_hold
    injected = []
    def hold(request, data):
        result = old_hold(request, data)
        if during == 'distinct_hold' and request.held_for_previous and not injected:
            injected.append(True)
            external()
        return result
    monkeypatch.setattr(t.service, '_respect_publish_hold', hold)
    for label in 'abc':
        send(label)
    t.until(lambda: len(t.outcomes) == 3 and not t.service.busy)
    if during == 'first_prepare':
        assert preparations == ['a']
        assert t.outcomes == [(SendResult.CANCELLED, 'clipboard_changed')] * 3
        assert not inputs and not published
    else:
        assert preparations == ['a', 'b']
        assert t.outcomes == [(SendResult.SENT, 'input_submitted')] + [
            (SendResult.CANCELLED, 'clipboard_changed')] * 2
        assert [label for label, *_ in published] == ['a'] and len(inputs) == 1
    assert t.port.mimeData() is foreign
