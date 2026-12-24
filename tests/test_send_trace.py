"""Sanitized, bounded send timelines in the existing diagnostic facility."""
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor

from services import crash_evidence, send_trace


SOURCE = Path(__file__).resolve().parents[1]


def test_complete_trace_is_relative_to_one_monotonic_clock_and_emits_once(monkeypatch):
    records = []
    now = [send_trace._ORIGIN_NS + 125000000]
    monkeypatch.setattr(send_trace.time, 'monotonic_ns', lambda: now[0])
    monkeypatch.setattr(crash_evidence, '_record_send_timeline', records.append)
    trace = send_trace.SendTrace('gallery')
    trace.mark('press')
    now[0] += 1500000
    trace.mark('release')
    trace.mark('admitted')
    now[0] += 11000000
    trace.mark('queued')
    now[0] += 2000000
    trace.mark('prepare_start')
    now[0] += 4400000
    trace.mark('prepare_done')
    now[0] += 300000
    trace.mark('callback')
    trace.mark('publish')
    trace.mark('focus_check')
    trace.mark('paste_submit')
    now[0] += 700000
    trace.mark('paste_done', 'input_submitted')
    assert records == []
    trace.finish('sent', 'input_submitted')
    trace.mark('release')
    trace.finish('cancelled', 'resource_changed')
    assert len(records) == 1
    data = records[0]
    assert re.fullmatch(r'op[a-f0-9]{32}', data['operation'])
    assert data['source'] == 'gallery'
    assert data['start'] == '125000us'
    assert data['duration'] == '19900us'
    assert data['result'] == 'sent'
    assert data['reason'] == 'input_submitted'
    assert data['marks'][0] == ('press', '0us')
    assert data['marks'][1] == ('release', '1500us')
    assert data['marks'][-1] == ('paste_done', '19900us', 'input_submitted')
    assert data['dropped'] == 0


def test_unadmitted_gesture_cancellation_is_reported_without_fake_admission(monkeypatch):
    records = []
    monkeypatch.setattr(crash_evidence, '_record_send_timeline', records.append)
    first = send_trace.SendTrace('quick_panel')
    first.mark('press')
    first.finish('cancelled', 'navigation')
    second = send_trace.SendTrace('quick_panel')
    second.mark('release', 'gesture_cancelled')
    second.finish('cancelled', 'resource_changed')
    assert records[0]['marks'][0][0] == 'press'
    assert [mark[0] for mark in records[0]['marks']] == ['press']
    assert records[0]['result'] == 'cancelled'
    assert records[0]['reason'] == 'navigation'
    assert records[0]['operation'] != records[1]['operation']


def test_only_allowlisted_codes_and_generated_identifiers_survive(monkeypatch):
    records = []
    monkeypatch.setattr(crash_evidence, '_record_send_timeline', records.append)
    private = r'C:\Users\name\private.png'
    # Strings resembling internals must still be allowlisted.
    private_code = 'PRIVATE_RESOURCE'
    class Secret:
        def __str__(self):
            raise AssertionError('Do not stringify arbitrary objects')
    trace = send_trace.SendTrace(private)
    trace.mark(private_code, private)
    trace.mark(Secret(), Secret())
    trace.finish(private_code, private)
    payload = records[0]
    serialized = json.dumps(payload)
    assert private not in serialized
    assert private_code not in serialized
    assert payload['source'] == payload['result'] == payload['reason'] == 'unknown'
    assert payload['marks'] == (('unknown', payload['marks'][0][1], 'unknown'),)


def test_repeated_retry_marks_are_compact_and_long_sequences_keep_head_and_tail(monkeypatch):
    records = []
    monkeypatch.setattr(crash_evidence, '_record_send_timeline', records.append)
    trace = send_trace.SendTrace('service')
    trace.mark('press')
    for _ in range(10000):
        trace.mark('focus_wait', 'modifiers_held')
    for _ in range(100):
        trace.mark('hold_wait')
        trace.mark('hold_end')
    trace.mark('paste_submit')
    trace.finish('sent', 'input_submitted')
    out = records[0]
    assert len(out['marks']) == send_trace.MAX_MARKS
    assert out['marks'][0][0] == 'press'
    assert out['marks'][1][0] == 'focus_wait'
    assert out['marks'][-1][0] == 'paste_submit'
    assert out['dropped'] == 203 - send_trace.MAX_MARKS
    assert len(json.dumps(out)) < 4096


def test_workers_and_gui_can_complete_one_trace_without_duplicate_records(monkeypatch):
    records = []
    monkeypatch.setattr(crash_evidence, '_record_send_timeline', records.append)
    trace = send_trace.SendTrace('service')
    trace.mark('queued')
    with ThreadPoolExecutor(max_workers=4) as executor:
        list(executor.map(lambda _: trace.mark('prepare_done'), range(16)))
        list(executor.map(lambda _: trace.finish('copy_failed', 'clipboard_failed'), range(16)))
    assert len(records) == 1
    assert [m[0] for m in records[0]['marks']] == ['queued', 'prepare_done']


def test_unavailable_diagnostics_cannot_break_send(monkeypatch):
    def unavailable(_payload):
        raise OSError('unavailable')
    monkeypatch.setattr(crash_evidence, '_record_send_timeline', unavailable)
    trace = send_trace.SendTrace('service')
    trace.mark('admitted')
    trace.finish('sent', 'input_submitted')


def test_existing_log_and_redacted_export_keep_real_stage_timings(tmp_path):
    code = """
from services import crash_evidence, send_trace
import time
assert crash_evidence.install()
trace = send_trace.SendTrace('gallery')
trace.mark('press')
time.sleep(.015)
trace.mark('release')
trace.finish('cancelled', 'navigation')
"""
    env = os.environ.copy()
    env['NEKORI_APP_DATA'] = str(tmp_path / 'app')
    result = subprocess.run([sys.executable, '-c', code], cwd=SOURCE, env=env,
                            capture_output=True, text=True, timeout=25)
    assert result.returncode == 0, result.stderr
    log = (tmp_path / 'app' / 'diagnostics' / 'exceptions.log').read_text(encoding='utf-8')
    line = next(line for line in log.splitlines() if 'send_trace=' in line)
    from services.diagnostic_export import redact
    payload = lambda text: json.loads(text.split('send_trace=', 1)[1].split(' pid=', 1)[0])
    raw = payload(line)
    assert raw == payload(redact(line))
    assert re.fullmatch(r'\d+us', raw['marks'][1][1])
    assert int(raw['marks'][1][1][:-2]) >= 10000
    assert raw['reason'] == 'navigation'

def test_service_completion_preserves_legacy_record_without_extra_disk_write(monkeypatch):
    import logging
    from unittest.mock import Mock
    logger = logging.getLogger('nekori.crash_evidence')
    captured = Mock()
    monkeypatch.setattr(crash_evidence, '_installed', True)
    monkeypatch.setattr(crash_evidence, '_recent', __import__('collections').deque(maxlen=64))
    monkeypatch.setattr(logger, 'info', captured)
    trace = send_trace.SendTrace('service')
    trace.mark('admitted')
    trace.mark('publish')
    trace.finish('SENT', 'input_submitted', route='direct', service_elapsed_ms=44)
    args = captured.call_args.args
    record = args[0] % args[1:]
    assert record.startswith('send_result kind=direct phase=input_submitted state=SENT elapsed_ms=44 pid=')
    assert captured.call_count == 1
    assert 'send_trace=' in record
    assert json.loads(record.split('send_trace=',1)[1])['service_duration'] == '44ms'
    row = [r for r in crash_evidence.context_snapshot()['recent'] if r['event'] == 'send_result'][-1]
    assert set(row) == {'event','time','state','kind','phase','duration_ms'}
    assert row['duration_ms'] == 44 and row['state'] == 'SENT'


def test_invalid_service_metadata_cannot_leak_arbitrary_values(monkeypatch):
    records = []
    monkeypatch.setattr(crash_evidence, '_record_send_timeline', records.append)
    trace = send_trace.SendTrace('service')
    trace.finish('cancelled','resource_changed',route='PRIVATE_HANDLE',service_elapsed_ms='PRIVATE_TEXT')
    payload = records[0]
    assert payload['service_route'] == 'unknown'
    assert payload['service_duration'] == '0ms'
    assert 'PRIVATE' not in json.dumps(payload)