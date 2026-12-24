"""Canonical send and quick-panel preferences; legacy values are input only."""

DELIVERY_MODE = "delivery_mode"
NEEDS_CHOICE = "send_mode_needs_choice"
PRESENTATION = "quick_panel_presentation"
DELIVERY_MODES = ("copy_only", "quick_send")
PRESENTATIONS = ("temporary", "persistent")
LEGACY_KEYS = ("gallery_click_action", "nonactivating_browse")


def migrated_send_preferences(payload, *, existing_config=False):
    """Map existing settings, without silently selecting a new auto-paste behavior.

    A partial settings import only changes preferences it actually supplies.
    An existing config with no mode used the old default (single-click select).
    A choice pending in a canonical export remains pending; quick_send never is.
    """
    changes = {}
    if DELIVERY_MODE in payload:
        value = payload[DELIVERY_MODE]
        changes[DELIVERY_MODE] = value if value in DELIVERY_MODES else "copy_only"
        changes[NEEDS_CHOICE] = (changes[DELIVERY_MODE] == "copy_only"
                                 and payload.get(NEEDS_CHOICE) is True)
    elif existing_config or "gallery_click_action" in payload:
        fast = payload.get("gallery_click_action") == "send"
        changes.update({DELIVERY_MODE: "quick_send" if fast else "copy_only",
                        NEEDS_CHOICE: not fast})
    if PRESENTATION in payload:
        value = payload[PRESENTATION]
        changes[PRESENTATION] = value if value in PRESENTATIONS else "temporary"
    elif existing_config or "nonactivating_browse" in payload:
        changes[PRESENTATION] = ("persistent" if payload.get("nonactivating_browse") is True
                                 else "temporary")
    return changes


def explicit_mode_choice(mode):
    """Values saved together when a person explicitly selects a mode."""
    if mode not in DELIVERY_MODES:
        raise ValueError(DELIVERY_MODE)
    return {DELIVERY_MODE: mode, NEEDS_CHOICE: False}
