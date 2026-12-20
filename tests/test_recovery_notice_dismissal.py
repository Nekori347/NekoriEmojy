"""Dismissed import recovery is durable but keeps the existing recovery flow."""
from PySide6.QtWidgets import QListWidget
from services.resource_import import ImportTarget
from services.task_recovery import ImportCheckpoint
from test_phase2_interaction import surface, settle


def test_dismissed_import_recovery_stays_quiet_and_recoverable(surface):
    g, storage, app = surface.g, surface.storage, surface.app
    for key in ('old-a','old-b','new'):
        ImportCheckpoint(storage,key).create([surface.paths[0]],ImportTarget(surface.parent),None,False)
    g.imports.restore(g)
    g._sync_background_tasks()
    host=g.feedback_host
    for key in ('old-a','old-b'):
        host._named_widgets[key][-1].click()
    settle(app)
    g._sync_background_tasks()
    assert ImportCheckpoint.dismissed_notifications(storage.index)=={'old-a','old-b'}
    assert {key for key,_ in ImportCheckpoint.discover(storage.index)}=={'old-a','old-b','new'}
    assert not {'old-a','old-b'}&host.named_tasks.keys()
    group='deferred_import_recovery'
    assert group in host.named_tasks and 'new' in host.named_tasks
    assert host.named_tasks[group]['announce'] is False
    assert group != host._caption_ui.overlay and group not in host._caption_ui.pending
    host._task_action(group)
    dialog=g._deferred_recovery_dialog
    assert dialog.isVisible() and dialog.findChild(QListWidget).count()==2
    dialog.close()
    g.imports.abandon('old-a')
    g.imports.abandon('old-b').result(timeout=3)
    settle(app)
    g._sync_background_tasks()
    assert group not in host.named_tasks
    assert ImportCheckpoint.dismissed_notifications(storage.index)==set()
    assert {key for key,_ in ImportCheckpoint.discover(storage.index)}=={'new'}

def test_abandon_is_reachable_from_notice_and_deferred_list(surface):
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication, QPushButton
    g, storage, app = surface.g, surface.storage, surface.app
    for key in ('direct','deferred','other'):
        ImportCheckpoint(storage,key).create([surface.paths[0]],ImportTarget(surface.parent),None,False)
    g.imports.restore(g)
    g._sync_background_tasks()
    host=g.feedback_host
    host._caption_ui.expand()
    settle(app)

    def answer(drop):
        def click():
            dialog=QApplication.activeModalWidget()
            assert dialog is not None
            buttons=dialog.findChildren(QPushButton)
            next(btn for btn in buttons if (btn.property('role')=='danger')==drop).click()
        QTimer.singleShot(0, click)

    row=host._named_widgets['direct'][0]
    assert row.abandon.isVisible() and row.operations.geometry().left()>row.rect().left()
    answer(False)
    row.abandon.click()
    assert {key for key,_ in ImportCheckpoint.discover(storage.index)}=={'direct','deferred','other'}

    answer(True)
    row.abandon.click()
    from test_ocr_queue import wait
    wait(app,lambda:'direct' not in host.named_tasks)
    g._sync_background_tasks()
    assert 'direct' not in host.named_tasks
    assert {key for key,_ in ImportCheckpoint.discover(storage.index)}=={'deferred','other'}
    assert surface.paths[0]
    from pathlib import Path
    assert Path(surface.paths[0]).is_file()

    host._named_widgets['deferred'][-1].click()
    settle(app)
    g._sync_background_tasks()
    host._task_action('deferred_import_recovery')
    dialog=g._deferred_recovery_dialog
    assert dialog.findChild(QListWidget).count()==1
    answer(True)
    next(btn for btn in dialog.findChildren(QPushButton) if btn.property('role')=='danger').click()
    wait(app,lambda:g.imports.requests['deferred'].state=='cancelled')
    g._sync_background_tasks()
    assert 'deferred_import_recovery' not in host.named_tasks
    assert {key for key,_ in ImportCheckpoint.discover(storage.index)}=={'other'}
