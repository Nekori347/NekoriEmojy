"""Startup checks share the real service, UI worker and saved preferences."""
import os
os.environ.setdefault('QT_QPA_PLATFORM','offscreen')
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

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
    response=Mock(status_code=404 if outcome=='unpublished' else 200)
    response.json.return_value={'tag_name':'v0.3.0' if outcome=='available' else 'v0.2.1','body':'test','assets':[]}
    context=MagicMock();context.__enter__.return_value=response
    def get(*args,**kwargs):
        entered.set();assert gate.wait(30)
        if outcome=='error':raise OSError('offline')
        return context
    monkeypatch.setattr('services.update_service.requests.get',get)
    service.check=Mock(wraps=service.check)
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
        # Manual checks still use the same service without the daily gate.
        owner = QWidget()
        dialog = center.open(owner)
        dialog.check()
        wait(app,lambda:center.auto_worker is None)
        assert service.check.call_count==2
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
        assert center._check_timer.interval() == 86400000

        outcome = 'error'
        now += 86399
        center._check_timer.timeout.emit()
        assert center._check_timer.interval() == 1000
        assert service.check.call_count == 1
        now += 1
        center._check_timer.timeout.emit()
        wait(app, lambda: center.auto_worker is None)
        assert center.state == 'error' and center.release == release
        assert center._check_timer.interval() == 3600000

        outcome = 'current'
        now += 3600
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
