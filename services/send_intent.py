"Product intent is distinct from browsing, presentation and legacy settings."
from dataclasses import dataclass
from enum import Enum


class SendIntent(str, Enum):
    COPY_ONLY = 'copy_only'
    QUICK_SEND = 'quick_send'


def configured_intent(config, requested=None):
    """
    Resolve the configured or explicitly requested mode at gesture admission.
    A deferred first-use choice is copy-only, including explicit Send menu actions.
    """
    if config.get('send_mode_needs_choice', False):
        return SendIntent.COPY_ONLY
    if requested is not None:
        return requested
    value = config.get('delivery_mode', None)
    try:
        return SendIntent(value)
    except (ValueError, TypeError):
        return None


@dataclass(frozen=True)
class EditTargetLease:
    generation: int
    source_hwnd: int
    target: object
    expires_at: float
