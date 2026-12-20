"""Exercise old-view retirement and rejected candidate cleanup through Settings Save."""
from contextlib import contextmanager
from threading import Event

from PySide6.QtCore import QTimer
from test_phase2_interaction import wait_until
from test_v026_library_switch import assert_bound, case, save_to


def held_statistics(gallery, monkeypatch):
    """Hold a completed real statistics read at the return-to-Qt boundary."""
    assert wait_until(lambda: gallery._location_future is None
                      and gallery._statistics_future is None
                      and gallery._view_signature_at_build == gallery._view_signature())
    entered, release, returned = Event(), Event(), Event()
    retired_writes = []
    read = gallery.entry_model.read_statistics
    accept = gallery.entry_model.accept_statistics

    def hold(*args):
        data = read(*args)
        entered.set()
        if not release.wait(4):
            raise RuntimeError("GUI did not deliver the test gate")
        returned.set()
        return data

    def observed_accept(*args):
        if getattr(gallery.storage, "_library_switching", False):
            retired_writes.append(True)
        return accept(*args)

    monkeypatch.setattr(gallery.entry_model, "read_statistics", hold)
    monkeypatch.setattr(gallery.entry_model, "accept_statistics", observed_accept)
    # Cold cache at the current, already-rendered location.
    gallery.entry_model._statistics_epoch = None
    gallery._request_context_statistics()
    assert wait_until(entered.is_set)
    return release, returned, retired_writes


def test_switch_drains_all_old_view_reads_before_preparing_candidate(case, monkeypatch):
    from services import library_switch
    app, window, old, new, _ = case
    previous = window.gallery_interface
    release, returned, stale = held_statistics(previous, monkeypatch)
    entered_candidate = []
    ticks = []
    prepare = library_switch._prepare_candidate

    @contextmanager
    def observed_prepare(*args):
        entered_candidate.append(returned.is_set())
        # Fail without leaving the GUI blocked on a regressed build.
        release.set()
        with prepare(*args) as storage:
            yield storage

    def beat():
        if getattr(old, "_library_switching", False) and not release.is_set():
            ticks.append(window.storage is old)
            if len(ticks) == 3:
                release.set()

    monkeypatch.setattr(library_switch, "_prepare_candidate", observed_prepare)
    timer = QTimer()
    timer.timeout.connect(beat)
    timer.start(20)
    try:
        assert save_to(window, new)
    finally:
        timer.stop()
        release.set()
    assert entered_candidate == [True], "candidate prepared while an old statistics read still owned the library"
    assert ticks == [True, True, True] and not stale
    assert window.storage.library_root == new.library_root
    assert_bound(window, window.storage)
    assert previous._statistics_executor is None


def test_failed_switch_drains_rejected_candidate_without_freezing_old_gui(case, monkeypatch):
    from services import library_switch
    app, window, old, new, cfg = case
    prepare = library_switch._prepare_views
    candidate = []
    gates = []
    observed = []
    failure = []
    disposing = Event()
    dispose = library_switch._dispose

    def observe_dispose(*args, **kwargs):
        disposing.set()
        return dispose(*args, **kwargs)
    timer = QTimer()
    timer.setInterval(20)

    def observed_prepare(*args):
        bundle = prepare(*args)
        candidate.append(bundle[1])
        return bundle

    def fail_save(*args):
        gates.extend(held_statistics(candidate[0], monkeypatch))
        timer.start()
        raise OSError("controlled failed save")

    def heartbeat():
        if disposing.is_set() and gates and not gates[0].is_set():
            observed.append(window.storage is old)
            if len(observed) == 3:
                gates[0].set()

    timer.timeout.connect(heartbeat)
    monkeypatch.setattr(library_switch, "_dispose", observe_dispose)
    monkeypatch.setattr(library_switch, "_prepare_views", observed_prepare)
    monkeypatch.setattr(cfg, "_save_config", fail_save)
    monkeypatch.setattr(window.setting_interface, "show_error", lambda *args: failure.append(args))
    try:
        assert not save_to(window, new)
    finally:
        timer.stop()
        if gates:
            gates[0].set()
    assert failure and len(gates) == 3
    assert observed == [True, True, True], "rolling back waited for candidate statistics on the GUI thread"
    assert gates[1].is_set() and not gates[2]
    assert_bound(window, old)
    assert candidate[0]._statistics_executor is None
