"""Configuration migration and first-use decision contracts (no clipboard)."""
import json
from unittest.mock import Mock

import pytest
from PySide6.QtWidgets import QApplication, QWidget
from services.config import ConfigService
from services.send_mode_preferences import explicit_mode_choice
from fluent_ui.components.send_mode_prompt import SendModePrompt, ensure_send_mode

@pytest.mark.parametrize("legacy,persistent,mode,pending",[
    ("send", True, "quick_send", False),
    ("send", False, "quick_send", False),
    ("select", True, "copy_only", True),
    ("select", False, "copy_only", True),
])
def test_legacy_upgrade_retains_independent_config(tmp_path,legacy,persistent,mode,pending):
    app=tmp_path/"app"; app.mkdir()
    path=app/"config.json"
    payload={"gallery_click_action":legacy,"nonactivating_browse":persistent,
             "static_send_format":"webp","hide_main_after_paste":True,
             "language":"en_US","sidebar_mode":"tree","future_data":"keep"}
    path.write_text(json.dumps(payload),encoding="utf-8")
    cfg=ConfigService(app)
    assert cfg.get("delivery_mode")==mode
    assert cfg.get("send_mode_needs_choice") is pending
    assert cfg.get("quick_panel_presentation")==("persistent" if persistent else "temporary")
    for key in ("static_send_format","hide_main_after_paste","language","sidebar_mode","future_data"):
        assert cfg.get(key)==payload[key]
    assert "gallery_click_action" not in cfg.config and "nonactivating_browse" not in cfg.config
    cfg.set("future_data","persist")
    loaded=ConfigService(app)
    assert loaded.get("delivery_mode")==mode
    assert loaded.get("send_mode_needs_choice") is pending

def test_fresh_install_no_migration_prompt(tmp_path):
    cfg=ConfigService(tmp_path/"app")
    assert cfg.get("delivery_mode")=="copy_only"
    assert cfg.get("send_mode_needs_choice") is False
    assert cfg.get("quick_panel_presentation")=="temporary"

@pytest.mark.parametrize("choice",["copy_only","quick_send",None])
def test_first_related_choice_consumes_only_current_gesture(tmp_path,monkeypatch,choice):
    app=QApplication.instance() or QApplication([])
    w=QWidget();w.config=ConfigService(tmp_path/"app")
    w.config.update({"send_mode_needs_choice":True})
    w.on_settings_changed=Mock()
    def fake_exec(self):
        if choice is None:return 0
        self.choose(choice)
        return 1
    monkeypatch.setattr(SendModePrompt,"exec",fake_exec)
    assert not ensure_send_mode(w)
    assert w.config.get("send_mode_needs_choice") is (choice is None)
    if choice is None:
        w.on_settings_changed.assert_not_called()
    else:
        assert w.config.get("delivery_mode")==choice
        w.on_settings_changed.assert_called_once_with("delivery_mode")
        monkeypatch.setattr(SendModePrompt,"exec",Mock(side_effect=AssertionError("unexpected dialog")))
        assert ensure_send_mode(w)
        assert ConfigService(tmp_path/"app").get("delivery_mode")==choice
    w.deleteLater()