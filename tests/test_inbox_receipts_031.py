
"""Real Inbox polling and decisions against an offscreen disposable library."""
from pathlib import Path
from shutil import copyfile
from threading import Event

from PIL import Image
from PySide6.QtCore import QEvent
from test_phase2_interaction import surface, wait_until


def inbox_file(surface, name='waiting.png'):
    directory = Path(surface.storage.inbox_dir)
    directory.mkdir(exist_ok=True)
    return directory / name


def poll_one(gallery):
    queue = gallery.imports
    previous = set(queue.requests)
    gallery._check_inbox()
    assert wait_until(lambda: len(set(queue.requests)-previous)==1, timeout=12)
    return next(iter(set(queue.requests)-previous))


def wait_terminal(queue, rid):
    assert wait_until(lambda: not queue.busy and queue.requests[rid].state=='completed', timeout=18)


def test_hidden_duplicate_is_deferred_and_explicit_skip_stays_suppressed(surface):
    g, queue = surface.g, surface.g.imports
    source = inbox_file(surface)
    copyfile(surface.paths[0],source)
    g.hide()
    rid = poll_one(g)
    assert wait_until(lambda: queue.requests[rid].state=='decision' and bool(queue._pending_batches), timeout=16)
    assert not queue._dialogs and source.is_file()
    assert queue.requests[rid].background
    g._check_inbox()
    assert len(queue.requests)==1 and not g._inbox_scanning
    g.show()
    surface.app.sendEvent(g,QEvent(QEvent.WindowActivate))
    assert wait_until(lambda: bool(queue._dialogs))
    dialog, = queue._dialogs.values()
    dialog.close_button.click()
    wait_terminal(queue,rid)
    assert queue.requests[rid].skipped==1 and source.is_file()
    assert not queue._inbox_claims
    g._check_inbox()
    assert len(queue.requests)==1 and not g._inbox_scanning

    # The same Inbox path may hold a newly delivered file on the next scan.
    Image.new('RGB',(29,21),'orange').save(source)
    next_id = poll_one(g)
    wait_terminal(queue,next_id)
    assert queue.requests[next_id].saved==1 and not source.exists()
    assert not queue._inbox_claims


def test_repeated_scans_do_not_share_a_source_with_a_live_worker(surface,monkeypatch):
    g, queue = surface.g, surface.g.imports
    source = inbox_file(surface)
    Image.new('RGB',(19,17),'purple').save(source)
    enter,release=Event(),Event()
    real=surface.storage.import_paths
    def blocked(*args,**kwargs):
        enter.set()
        assert release.wait(20)
        return real(*args,**kwargs)
    monkeypatch.setattr(surface.storage,'import_paths',blocked)
    try:
        rid = poll_one(g)
        assert wait_until(enter.is_set)
        assert source.is_file() and len(queue._inbox_claims)==1
        for _ in range(4):
            g._check_inbox()
            assert len(queue.requests)==1 and not g._inbox_scanning
    finally:
        release.set()
    wait_terminal(queue,rid)
    assert queue.requests[rid].saved==1 and not source.exists()
    assert not queue._inbox_claims


def test_replacement_arrival_is_never_discarded_by_older_receipt(surface,monkeypatch):
    g, queue = surface.g, surface.g.imports
    source = inbox_file(surface)
    Image.new('RGB',(19,17),'purple').save(source)
    after_commit,release=Event(),Event()
    real=surface.storage.import_paths
    def paused(*args,**kwargs):
        result=real(*args,**kwargs)
        after_commit.set()
        assert release.wait(20)
        return result
    monkeypatch.setattr(surface.storage,'import_paths',paused)
    try:
        rid = poll_one(g)
        assert wait_until(after_commit.is_set)
        Image.new('RGB',(23,21),'orange').save(source)
        g._check_inbox()
        assert len(queue.requests)==1 and not g._inbox_scanning
    finally:
        release.set()
    wait_terminal(queue,rid)
    assert queue.requests[rid].saved==1 and source.is_file()
    second=poll_one(g)
    wait_terminal(queue,second)
    assert queue.requests[second].saved==1 and not source.exists()
    assert queue.requests[second].paths[0] != queue.requests[rid].paths[0]

