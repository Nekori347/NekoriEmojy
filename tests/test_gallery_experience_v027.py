import json
from time import monotonic

import pytest
from PySide6.QtCore import QRectF

from fluent_ui import visual
from fluent_ui.views.settings_center import SettingsCenter
from services.config import ConfigService
from test_phase2_interaction import surface


@pytest.mark.parametrize('position,right,bottom', [
    ('top_left', False, False), ('top_right', True, False),
    ('bottom_left', False, True), ('bottom_right', True, True)])
def test_thumbnail_badge_uses_corner_and_whole_badge_opacity(monkeypatch, position, right, bottom):
    from PySide6.QtGui import QPainter, QImage
    from PySide6.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    image = QImage(120, 90, QImage.Format_ARGB32)
    painter = QPainter(image)
    spy = []
    monkeypatch.setattr(visual, 'paint_animation_badge', lambda p, rect: spy.append((p.opacity(), rect)))
    config = {'animation_badge_position': position, 'animation_badge_opacity': 64}
    try:
        visual.paint_thumbnail_animation_badge(painter, QRectF(0, 0, 120, 90), config.get, True)
        opacity, rect = spy.pop()
        assert opacity == pytest.approx(.64 * .15)
        assert (rect.right() if right else rect.left()) == (116 if right else 4)
        assert (rect.bottom() if bottom else rect.top()) == (86 if bottom else 4)
        assert painter.opacity() == 1
        config['show_animation_badges'] = False
        visual.paint_thumbnail_animation_badge(painter, QRectF(0, 0, 120, 90), config.get)
        assert not spy
    finally:
        painter.end()


def test_badge_preview_does_not_change_saved_schedule_and_discard_restores(surface):
    s = surface
    backfill = s.storage.animation_backfill
    center = SettingsCenter(s.config, s.storage)
    center.settings_changed.connect(s.g.on_settings_changed)
    center._select_page(1)
    center._show_tab(1)
    try:
        center._stage('show_animation_badges', False)
        center._stage('animation_badge_opacity', 64)
        center._stage('animation_badge_position', 'top_right')
        assert s.config.get('show_animation_badges') is False and backfill.enabled
        assert center.animation_badge_example.get('animation_badge_opacity', 100) == 64
        center.discard()
        assert s.config.get('show_animation_badges') is True and backfill.enabled
        assert center.animation_badge_example.get('animation_badge_position', '') == 'bottom_left'
        center._stage('show_animation_badges', False)
        assert center.save() and not backfill.enabled
        center._stage('show_animation_badges', True)
        assert not backfill.enabled
        assert center.save() and backfill.enabled
    finally:
        center.discard()
        center.deleteLater()


def test_pending_scope_from_sql_excludes_known_and_missing_and_yields(surface):
    s = surface
    index = s.storage.index
    resource = index.resource(s.paths[4])
    with index.connect() as db:
        db.execute('UPDATE resources SET metadata_json=? WHERE id=?',
                   (json.dumps({'thumb_frame': 1}), resource['id']))
    assert index.pending_animation_ids() == [resource['id']]
    worker = s.storage.animation_backfill
    worker.yield_to_foreground(1000)
    worker.timer.stop()
    worker._next()
    assert worker.scan_more and worker.task is None
    assert worker.timer.isActive() and worker._foreground_until > monotonic()


def test_active_user_task_displaces_backfill_even_when_backfill_started_first(surface):
    host = surface.g.feedback_host
    host.upsert_task('anim', 'ANIM', current=1, total=20, kind='animation_backfill')
    assert host._caption_ui.primary == 'anim'
    host.upsert_task('delete', 'Deleting', current=0, total=3, kind='delete')
    assert host._caption_ui.primary == 'delete'
    host.remove_task('delete')
    assert host._caption_ui.primary == 'anim'


def test_search_scope_immediately_saved_and_retained_on_category_change(surface):
    g = surface.g
    assert g.search_scope == 'here'
    g.toggle_search_scope()
    assert g.search_scope == 'all'
    g.set_node(surface.other)
    g.set_search_keyword('')
    assert g.search_scope == 'all'
    assert ConfigService(surface.tmp/'app').get('gallery_search_scope') == 'all'
