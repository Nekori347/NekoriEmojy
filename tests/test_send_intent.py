"""Explicit delivery intents: no desktop input or real clipboard in these tests."""
from unittest.mock import Mock
import pytest
from services.send_target import SendResult, SendTargetService
from services.send_intent import SendIntent, configured_intent
from test_send_focus_boundary import Inputs, Clipboard
from test_phase1_logic import app


@pytest.fixture
def context(app):
    api, clip, storage, injector = Inputs(), Clipboard(), Mock(), Mock()
    storage.config = None
    clock, callbacks, results = [10.0], [], []
    sender = SendTargetService(api=api, injector=injector, schedule=callbacks.append,
                               monotonic=lambda: clock[0])
    api.current = 101
    def send(intent, **kwargs):
        sender.send('synthetic.gif', clip, storage, results.append, intent=intent, **kwargs)
        clip.callback('image', '')
    yield sender, api, clip, injector, clock, callbacks, results, send
    sender.cancel_requests()


def test_pending_migration_is_not_silently_reinterpreted():
    assert configured_intent({'gallery_click_action': 'select',
                              'nonactivating_browse': True}) is None
    assert configured_intent({'delivery_mode': 'quick_send'}) is SendIntent.QUICK_SEND
    assert configured_intent({'delivery_mode': 'copy_only'}) is SendIntent.COPY_ONLY


def test_copy_only_never_touches_target_api(context):
    sender, api, clip, injector, _, pending, results, send = context
    sender.capture_foreground()
    sender.api = Mock(spec_set=[])
    send(SendIntent.COPY_ONLY)
    assert results == [SendResult.COPIED_ONLY]
    assert sender.last_outcome.reason == 'copy_only'
    assert clip.payloads == ['image']
    assert sender.api.mock_calls == []
    assert not pending and not api.restored
    injector.paste.assert_not_called()


def test_quick_direct_uses_pointer_snapshot_not_history(context):
    sender, api, _, injector, _, pending, results, send = context
    sender.capture_foreground()
    api.current = 102
    pointer = sender.capture_quick_target()
    send(SendIntent.QUICK_SEND, pointer_target=pointer)
    assert results == [SendResult.SENT]
    assert sender.last_outcome.hwnd == 102
    assert not pending and not api.restored
    injector.paste.assert_called_once()


def test_quick_no_target_does_not_restore_legacy_history(context):
    sender, api, clip, injector, _, pending, results, send = context
    sender.capture_foreground()
    api.current = 201
    send(SendIntent.QUICK_SEND, source_hwnd=201)
    assert results == [SendResult.COPIED_ONLY]
    assert sender.last_outcome.reason == 'no_target'
    assert clip.payloads == ['image']
    assert not pending and not api.restored
    injector.paste.assert_not_called()


def test_quick_unknown_focus_stays_copy_only(context):
    sender, api, clip, injector, _, pending, results, send = context
    api.focus = None
    pointer = sender.capture_quick_target()
    api.focus = 99
    send(SendIntent.QUICK_SEND, pointer_target=pointer)
    assert results == [SendResult.COPIED_ONLY]
    assert sender.last_outcome.reason == 'no_target'
    assert not pending and not api.restored
    injector.paste.assert_not_called()


@pytest.mark.parametrize('change,reason', [('foreign','foreground_changed'),
                                                 ('focus','focus_changed'),
                                                 ('missing_focus','focus_unavailable')])
def test_bound_direct_changed_before_publication(context, change, reason):
    sender, api, clip, injector, _, pending, results, _ = context
    pointer = sender.capture_quick_target()
    sender.send('synthetic.gif', clip, Mock(), results.append,
                intent=SendIntent.QUICK_SEND, pointer_target=pointer)
    if change == 'foreign':
        api.current = 102
    elif change == 'focus':
        api.focus = 19
    else:
        api.focus = None
    clip.callback('image', '')
    assert results == [SendResult.CANCELLED]
    assert sender.last_outcome.reason == reason
    assert not pending and not api.restored and not clip.payloads
    injector.paste.assert_not_called()


def test_quick_modifiers_do_not_hold_queue(context):
    sender, api, _, injector, _, pending, results, send = context
    pointer = sender.capture_quick_target()
    api.held = True
    send(SendIntent.QUICK_SEND, pointer_target=pointer)
    assert results == [SendResult.COPIED_ONLY]
    assert sender.last_outcome.reason == 'modifiers_held'
    assert not api.restored and not pending
    injector.paste.assert_not_called()


def test_edits_lease_one_source_one_use_and_not_periodic_history(context):
    sender, api, _, injector, _, pending, results, send = context
    assert sender.begin_edit(201)
    # Historical observer may still be running until migration. It cannot mutate the lease.
    api.current = 102
    sender.capture_foreground()
    api.current = 201
    send(SendIntent.QUICK_SEND, source_hwnd=201)
    assert results == [SendResult.SENT] and api.restored == [101]
    api.current = 201
    send(SendIntent.QUICK_SEND, source_hwnd=201)
    assert results == [SendResult.SENT, SendResult.COPIED_ONLY]
    assert api.restored == [101] and not pending
    injector.paste.assert_called_once()


@pytest.mark.parametrize('why',['different_surface','retired','expired'])
def test_edit_lease_cannot_transfer_or_outlive_session(context, why):
    sender, api, _, injector, clock, pending, results, send = context
    assert sender.begin_edit(201)
    source = 202 if why == 'different_surface' else 201
    api.current = source
    if why == 'retired':
        sender.retire_edit(201)
    if why == 'expired':
        clock[0] += 61
    send(SendIntent.QUICK_SEND, source_hwnd=source)
    assert results == [SendResult.COPIED_ONLY]
    assert not pending and not api.restored
    injector.paste.assert_not_called()


def test_edit_focus_deadline_uses_elapsed_time_not_callbacks(context):
    sender, api, _, injector, clock, pending, results, send = context
    assert sender.begin_edit(201)
    api.current = 201
    api.held = True
    send(SendIntent.QUICK_SEND, source_hwnd=201)
    assert len(pending) == 1 and not results
    # One callback arrives late, and modifiers were released meanwhile.
    clock[0] += 1.6
    api.held = False
    pending.pop(0)()
    assert results == [SendResult.COPIED_ONLY]
    assert sender.last_outcome.reason == 'modifiers_held'
    assert not pending and not api.restored
    injector.paste.assert_not_called()


def test_edit_revocation_before_publish_cancels_bound_target(context):
    sender, api, clip, injector, _, pending, results, _ = context
    assert sender.begin_edit(201)
    api.current = 201
    storage=Mock();storage.config=None
    sender.send('synthetic.gif',clip,storage,results.append,
                intent=SendIntent.QUICK_SEND,source_hwnd=201)
    sender.retire_edit(201)
    clip.callback('image','')
    assert results == [SendResult.CANCELLED]
    assert sender.last_outcome.reason == 'edit_lease_expired'
    assert not pending and not api.restored and not clip.payloads
    injector.paste.assert_not_called()

def test_new_direct_press_revokes_waiting_edit_before_release(context):
    sender, api, clip, injector, _, pending, results, send = context
    assert sender.begin_edit(201)
    api.current = 201
    api.held = True
    send(SendIntent.QUICK_SEND, source_hwnd=201)
    assert pending
    api.current, api.held = 102, False
    target = sender.capture_quick_gesture(202)
    # B is pressed but not yet submitted. A must already stop restoring.
    pending.pop(0)()
    assert results == [SendResult.COPIED_ONLY] and not api.restored
    assert sender.last_outcome.reason == 'edit_lease_expired'
    send(SendIntent.QUICK_SEND, pointer_target=target)
    assert results == [SendResult.COPIED_ONLY, SendResult.SENT]
    injector.paste.assert_called_once()


def test_edit_gesture_retains_only_its_single_lease(context):
    sender, api, _, injector, _, pending, results, send = context
    assert sender.begin_edit(201)
    api.current = 201
    target = sender.capture_quick_gesture(201)
    send(SendIntent.QUICK_SEND, source_hwnd=201, pointer_target=target)
    assert results == [SendResult.SENT]
    assert api.restored == [101] and not pending
    injector.paste.assert_called_once()


def test_external_click_watcher_lifetime_and_generation(app):
    from fluent_ui.components.external_click import ExternalClickWatcher
    listeners=[]
    class Listener:
        def __init__(self,on_click):
            self.press=on_click;self.started=False;self.stopped=False;listeners.append(self)
        def start(self): self.started=True
        def stop(self): self.stopped=True
    watcher=ExternalClickWatcher(factory=Listener,
        classify=lambda x,y,source,internal: x not in (source,*internal))
    hits=[]
    watcher.clicked.connect(hits.append)
    assert not listeners
    watcher.start(101)
    assert len(listeners)==1 and listeners[0].started
    watcher.include(301)
    listeners[0].press(101,0,None,True)
    listeners[0].press(301,0,None,True)
    listeners[0].press(202,0,None,False)
    assert not hits
    listeners[0].press(202,0,None,True)
    assert hits==[watcher.generation]
    watcher.stop()
    assert listeners[0].stopped
    listeners[0].press(202,0,None,True)
    assert len(hits)==1

def test_no_target_press_does_not_revoke_existing_edit_recovery(context):
    sender, api, _, injector, _, pending, results, send = context
    assert sender.begin_edit(201)
    api.current, api.held = 201, True
    send(SendIntent.QUICK_SEND, source_hwnd=201)
    assert pending
    target = sender.capture_quick_gesture(201)
    assert target.hwnd is None
    api.held = False
    pending.pop(0)()
    assert results == [SendResult.SENT]
    assert api.restored == [101]
    send(SendIntent.QUICK_SEND, pointer_target=target)
    assert results == [SendResult.SENT, SendResult.COPIED_ONLY]
    assert not pending
    injector.paste.assert_called_once()
