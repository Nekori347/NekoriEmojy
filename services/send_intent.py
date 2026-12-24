"Product intent is distinct from browsing, presentation and legacy settings."
from dataclasses import dataclass
from enum import Enum


class SendIntent(str, Enum):
    COPY_ONLY = 'copy_only'
    QUICK_SEND = 'quick_send'


def configured_intent(config):
    """
    An absent/unknown key deliberately remains legacy until migration is approved.
    No default/config import is changed by the transport layer.
    """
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
