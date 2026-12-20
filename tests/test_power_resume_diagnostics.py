"""Controlled Windows power messages and diagnostic clock boundary."""
import logging
import os
import time
from types import SimpleNamespace

from services import crash_evidence as evidence


def test_recovery_deduplicates_optional_interactive_resume(monkeypatch):
    from fluent_ui import main_window

    scheduled, called = [], []
    center = SimpleNamespace(wake=lambda: called.append('update'))
    app = SimpleNamespace(_nekori_update_center=center)
    monkeypatch.setattr(main_window, 'QApplication', SimpleNamespace(instance=lambda: app))
    monkeypatch.setattr(main_window, 'QTimer', SimpleNamespace(
        singleShot=lambda ms, owner, callback: scheduled.append((ms, callback))))
    window = SimpleNamespace(
        _reapply_window_flags_after_show=lambda: called.append('flags'),
        bind_global_hotkey=lambda: called.append('hotkey'),
    )
    event = main_window.MainWindow._handle_power_message

    for code in (0x04, 0x12, 0x07, 0x07, 0x12):
        event(window, code)
    assert called == ['update']
    assert [ms for ms, _ in scheduled] == [500, 2000]
    for _, callback in scheduled:
        callback()
    assert called == ['update', 'flags', 'hotkey']

    event(window, 0x04)
    event(window, 0x12)  # A remote/automatic wake may have no second notification.
    assert len(scheduled) == 4 and called[-1] == 'update'
    event(window, 0x04)
    for _, callback in scheduled[-2:]:
        callback()
    assert called == ['update', 'flags', 'hotkey', 'update']
    event(window, 0x07)  # Preserve the previous interactive-only fallback.
    assert len(scheduled) == 6


def test_active_clock_ignores_simulated_suspend_and_samples_next_real_stall(monkeypatch, caplog):
    import threading
    monkeypatch.setattr(evidence, 'GUI_STALL_SECONDS', .08)
    started = time.monotonic()
    sleep_duration = [0.0]
    watch = evidence.GuiHeartbeat('session', clock=lambda: time.monotonic()-started-sleep_duration[0])
    observer = threading.Thread(target=watch.observe)
    observer.start()
    try:
        # A 180ms simulated sleep is longer than the configured hang limit,
        # but active time remains negative until those 180ms have elapsed.
        sleep_duration[0] = .18
        time.sleep(.18)
        watch.beat()
        assert not caplog.records
        deadline = time.monotonic()+1
        with caplog.at_level(logging.WARNING, logger='nekori.crash_evidence'):
            while not caplog.records and time.monotonic() < deadline:
                time.sleep(.01)
        assert len(caplog.records) == 1
        assert 'gui_unresponsive_sample' in caplog.text
        assert observer.is_alive()
        time.sleep(.12)
        assert len(caplog.records) == 1  # No repeated samples for the same hang.
    finally:
        watch.stop()
        observer.join(1)
    assert not observer.is_alive()


def test_previous_python_records_require_exact_session_with_reused_pid(tmp_path):
    now = time.time()
    stamp = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(now))
    wrong = f'{stamp} INFO pid={os.getpid()} session=abc1 foreign\nforeign frame'
    wrong_legacy = f'{stamp} INFO pid={os.getpid()} unidentified'
    right = f'{stamp} INFO pid={os.getpid()} session=abc own\nown frame'
    (tmp_path/'exceptions.log').write_text(f'{wrong}\n{wrong_legacy}\n{right}', encoding='utf-8')
    report = evidence._previous_evidence(tmp_path, dict(
        native_log='missing.log', id='abc', pid=os.getpid(), started_at=now-1))
    assert report['evidence_kind'] == 'python_log'
    content = report['evidence'][0]['text']
    assert 'own frame' in content and 'foreign' not in content and 'unidentified' not in content
