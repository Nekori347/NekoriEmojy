"""Startup checks share the real service, UI worker and saved preferences."""
import os
os.environ.setdefault('QT_QPA_PLATFORM','offscreen')
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PySide6.QtWidgets import QApplication, QWidget
from PySide6.QtTest import QTest
import fluent_ui.components.update_center as updates
from fluent_ui.components.update_center import UpdateCenter
from services.config import ConfigService
from services.update_service import UpdateService
from test_l1_l3_interaction import settings
from test_phase2_interaction import surface


def wait(app, predicate):
    for _ in range(400):
        app.processEvents()
        if predicate():return
        QTest.qWait(5)
    raise AssertionError('update did not complete')


@pytest.mark.parametrize('outcome',['available','current','error','unpublished'])
def test_background_results_and_persistent_throttle(tmp_path, monkeypatch, outcome):
    app=QApplication.instance() or QApplication([])
    config=ConfigService(tmp_path/'app')
    center=UpdateCenter(app)
    service=UpdateService(tmp_path)
    (tmp_path / 'version.json').write_text('{"version":"0.2.6"}')
    release={'version':'0.3.0','notes':'test','date':'','size':0,'manual_only':True} if outcome=='available' else None
    entered=threading.Event();gate=threading.Event()
    def check():
        entered.set()
        assert gate.wait(30)
        if outcome=='error':
            raise OSError('offline')
        service.last_check_status = outcome
        return release
    service.check=Mock(side_effect=check)
    service.download=Mock(side_effect=AssertionError('automatic download'))
    monkeypatch.setattr(center,'service',lambda:service)
    try:
        center.check_on_startup(config)
        wait(app,entered.is_set)
        # GUI dispatch remains available while the simulated HTTP is blocked.
        w=QWidget();w.show();app.processEvents();assert w.isVisible();w.close()
        assert config.get(center.CACHE_KEY) is None
        gate.set();wait(app,lambda:center.auto_worker is None)
        assert center.state==outcome
        assert center.release==release
        assert not center.dialogs,'background check opened a dialog'
        stored = config.get(center.CACHE_KEY)
        assert stored['source'] == [service.channel, service.api_url, service.asset_name]
        assert ('last_failure' if outcome == 'error' else 'last_success') in stored
        assert stored.get('version') == (release['version'] if release else None)
        config=ConfigService(tmp_path/'app')
        center.check_on_startup(config)
        service.check.assert_called_once()
        service.download.assert_not_called()
        # Multiple completed manual clicks reuse the recent result.
        owner = QWidget()
        dialog = center.open(owner)
        wait(app,lambda:center.auto_worker is None)
        # A persisted pre-feed hint lacks the authenticated ZIP description:
        # it is checked once after restart, then all repeating clicks share it.
        expected = 2 if outcome == 'available' else 1
        for _ in range(3):
            dialog.check()
            wait(app,lambda:center.auto_worker is None)
        assert service.check.call_count==expected
        dialog.close();owner.deleteLater()
    finally:
        gate.set();center.shutdown();center.deleteLater();app.processEvents()


def test_resident_schedule_manual_join_and_failure_recovery(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    config = ConfigService(tmp_path / 'app')
    config.set('auto_check_updates', False)
    center = UpdateCenter(app)
    owner = QWidget()
    service = UpdateService()
    now = 200000
    monkeypatch.setattr(updates, 'time', SimpleNamespace(time=lambda: now))
    monkeypatch.setattr(center, 'service', lambda: service)
    entered = threading.Event()
    unblock = threading.Event()
    outcome = 'available'
    release = {'version': '0.3.0', 'notes': 'New', 'manual_only': True}

    def check():
        entered.set()
        assert unblock.wait(30)
        if outcome == 'error':
            raise OSError('offline')
        service.last_check_status = outcome
        return release if outcome == 'available' else None

    service.check = Mock(side_effect=check)
    try:
        center.check_on_startup(config)
        service.check.assert_not_called()
        config.set('auto_check_updates', True)
        center.check_on_startup(config)
        wait(app, entered.is_set)
        dialog = center.open(owner)
        assert dialog._checking and not dialog.action_button.isEnabled()
        service.check.assert_called_once()
        unblock.set()
        wait(app, lambda: center.auto_worker is None)
        assert dialog.release == center.release == release
        assert center._check_timer.interval() == 900000

        outcome = 'error'
        now += 899
        center._check_timer.timeout.emit()
        assert center._check_timer.interval() == 1000
        assert service.check.call_count == 1
        now += 1
        center._check_timer.timeout.emit()
        wait(app, lambda: center.auto_worker is None)
        assert center.state == 'error' and center.release == release
        assert center._check_timer.interval() == 900000

        outcome = 'current'
        now += 900
        center._check_timer.timeout.emit()
        wait(app, lambda: center.auto_worker is None)
        assert center.state == 'current' and center.release is None
        assert dialog.release is None and not dialog.action_button.isEnabled()
        assert config.get(center.CACHE_KEY)['version'] is None
        assert 'last_failure' not in config.get(center.CACHE_KEY)
        assert service.check.call_count == 3
        config.set('auto_check_updates', False)
        center.check_on_startup(config)
        assert not center._check_timer.isActive()
    finally:
        unblock.set()
        wait(app, lambda: center.auto_worker is None)
        owner.deleteLater()
        center.shutdown()
        center.deleteLater()


@pytest.mark.parametrize('changed', [None, 'channel', 'repository', 'version'])
def test_restart_restores_only_a_version_hint(tmp_path, monkeypatch, changed):
    app = QApplication.instance() or QApplication([])
    config = ConfigService(tmp_path / 'app')
    config.set('auto_check_updates', False)
    service = UpdateService(tmp_path)
    (tmp_path / 'version.json').write_text('{"version":"0.2.7"}')
    config.set(UpdateCenter.CACHE_KEY, {
        'source': [service.channel, service.api_url, service.asset_name],
        'last_success': time.time(),
        'version': '0.3.0',
    })
    if changed == 'channel':
        service = UpdateService(tmp_path, channel='preview')
    if changed == 'repository':
        service = UpdateService(tmp_path, repository='test/other')
    if changed == 'version':
        (tmp_path / 'version.json').write_text('{"version":"0.3.0"}')
    center = UpdateCenter(app)
    owner = QWidget()
    service.last_check_status = 'current'
    service.check = Mock(return_value=None)
    monkeypatch.setattr(center, 'service', lambda: service)
    try:
        center.check_on_startup(ConfigService(config.base_dir))
        service.check.assert_not_called()
        if changed:
            assert center.release is None
            assert ConfigService(config.base_dir).get(center.CACHE_KEY).get('version') is None
        else:
            assert center.release == {'version': '0.3.0', 'manual_only': True}
            dialog = center.open(owner)
            assert dialog._checking and not dialog.action_button.isEnabled()
            wait(app, lambda: center.auto_worker is None)
            service.check.assert_called_once()
            assert center.release is None
    finally:
        owner.deleteLater()
        center.shutdown()
        center.deleteLater()


def test_discovery_notifications_distinguish_visible_delivery_from_tray_attempt(tmp_path):
    app = QApplication.instance() or QApplication([])
    config = ConfigService(tmp_path / 'app')
    center = UpdateCenter(app)
    feedback = SimpleNamespace(notice=Mock(return_value='update-notice'), named_tasks={'update-notice':{}})
    host = SimpleNamespace(isVisible=Mock(return_value=False), isMinimized=lambda:False,
                           gallery_interface=SimpleNamespace(feedback_host=feedback))
    tray = SimpleNamespace(isVisible=lambda:True, isSystemTrayAvailable=lambda:True,
                           supportsMessages=Mock(return_value=False), showMessage=Mock())
    center.config = config
    center.attach(host, tray)
    try:
        center.release = {'version':'0.3.0'}
        center._notify_available()
        assert config.get(center.CACHE_KEY) is None
        tray.supportsMessages.return_value = True
        center._notify_available()
        center._notify_available()
        assert config.get(center.CACHE_KEY)['notices'] == {'0.3.0':'tray_attempted'}
        tray.showMessage.assert_called_once()
        host.isVisible.return_value = True
        center._notify_available()
        feedback.notice.assert_not_called()
        center.release = {'version':'0.3.1'}
        center._notify_available()
        center._notify_available()
        feedback.notice.assert_called_once()
        assert '0.3.1' not in config.get(center.CACHE_KEY)['notices']
        assert callable(feedback.notice.call_args.kwargs['action'])
        feedback.notice.call_args.kwargs['on_presented']()
        assert config.get(center.CACHE_KEY)['notices']['0.3.1']=='presented'
        config.set('auto_check_updates', False)
        center.release = {'version':'0.3.2'}
        center._notify_available()
        feedback.notice.assert_called_once()
    finally:
        center.shutdown()
        center.deleteLater()


def test_caption_acks_only_a_visible_notice_not_a_queued_one():
    from fluent_ui.components.feedback import FeedbackHost
    app = QApplication.instance() or QApplication([])
    host = QWidget()
    host.resize(820, 460)
    feedback = FeedbackHost(host)
    feedback.dock_to_caption(host)
    host.show()
    app.processEvents()
    try:
        first = feedback.notice('Earlier test notice')
        ack = Mock()
        second = feedback.notice('Update test notice', on_presented=ack)
        assert feedback._caption_ui.overlay == first
        ack.assert_not_called()
        feedback._caption_ui.expire_overlay()
        assert feedback._caption_ui.overlay == second
        assert feedback._caption_ui.cover.isVisible()
        ack.assert_called_once()
        feedback._caption_ui.reposition()
        ack.assert_called_once()
    finally:
        host.close()
        host.deleteLater()


def test_persisted_static_retry_avoids_restarting_the_worker(tmp_path, monkeypatch):
    app=QApplication.instance() or QApplication([])
    cfg=ConfigService(tmp_path/'app')
    service=UpdateService(tmp_path)
    (tmp_path/'version.json').write_text('{"version":"0.2.9"}')
    clock=SimpleNamespace(time=lambda: 2000)
    monkeypatch.setattr(updates,'time',clock)
    cfg.set(UpdateCenter.CACHE_KEY, {'source':[service.channel,service.api_url,service.asset_name],
                                   'discovery':{'static_retry_at':2400},'version':'0.3.0'})
    service.check=Mock(side_effect=AssertionError('static deadline missed'))
    center=UpdateCenter(app)
    monkeypatch.setattr(center,'service',lambda:service)
    try:
        center.check_on_startup(cfg)
        center.request_check(service)
        service.check.assert_not_called()
        assert center._check_timer.interval()==400000
        assert center.release=={'version':'0.3.0','manual_only':True}
    finally:
        center.shutdown()
        center.deleteLater()


def test_auto_check_setting_uses_existing_save_and_discard(settings):
    c=settings
    c._select_page(4)
    row=c._all_rows['auto_check_updates'][0]
    assert c.config.get('auto_check_updates') is True
    row.set_value(False);row.changed.emit()
    assert c.pending['auto_check_updates'] is False
    assert c.config.get('auto_check_updates') is True
    c.discard();assert row.value() is True
    row.set_value(False);row.changed.emit();c.save()
    assert ConfigService(c.config.base_dir).get('auto_check_updates') is False
