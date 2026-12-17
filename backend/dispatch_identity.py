"""Canonical BAND identities shared by business message producers and validators."""

import json
from uuid import UUID, uuid5

_NAMESPACE = UUID("0bf0f11c-aea7-4ad6-a3d4-96a2feb0b46f")
INVESTIGATE_CASE = "INVESTIGATE_CASE"
RESOLUTION_RESULT = "RESOLUTION_RESULT"
DISPATCH_ID_ROUTES = frozenset({INVESTIGATE_CASE, RESOLUTION_RESULT})


def _derive(message_type: str, source: str) -> UUID:
    name = json.dumps([message_type, source], ensure_ascii=False, separators=(",", ":"))
    return uuid5(_NAMESPACE, name)


def investigation_dispatch_id(event_key: str) -> UUID:
    return _derive(INVESTIGATE_CASE, event_key)


def resolution_dispatch_id(inbound_delivery_id: UUID) -> UUID:
    return _derive(RESOLUTION_RESULT, str(inbound_delivery_id))


def parse_dispatch_id(value: object) -> UUID:
    if not isinstance(value, str) or len(value) != 36:
        raise ValueError("Invalid BAND dispatch ID")
    try:
        identifier = UUID(value)
    except ValueError:
        raise ValueError("Invalid BAND dispatch ID") from None
    if identifier.version != 5 or str(identifier) != value:
        raise ValueError("Invalid BAND dispatch ID")
    return identifier


def dispatch_event_key(message_type: str, dispatch_id: UUID) -> str:
    if message_type not in DISPATCH_ID_ROUTES:
        raise ValueError("Invalid dispatch identity route")
    return f"band:{message_type}:{parse_dispatch_id(str(dispatch_id))}"
