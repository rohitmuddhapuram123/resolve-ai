"""Private persistence hooks for Sentinel, after BAND transport authentication.

The caller must validate room, sender identity and receipt independently.
Matching the envelope shape alone does not authenticate a delivery.
"""
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
import re
from uuid import UUID

from backend.scheduler.commitments import Rpc


class Verification(Enum):
    UNRESOLVED = "unresolved"
    VERIFIED = "verified"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True, slots=True)
class FollowupLease:
    """Process-local authority. Never serialize to BAND, logs or browser responses."""

    commitment_id: UUID
    correlation_id: UUID
    _fence: UUID = field(repr=False)


def _uuid(value: object) -> UUID:
    if isinstance(value, str) and len(value) == 36:
        try:
            parsed = UUID(value)
            if str(parsed) == value.lower():
                return parsed
        except ValueError:
            pass
    raise ValueError("Invalid follow-up identifier")


def claim_followup(envelope: dict, *, rpc: Rpc) -> FollowupLease | None:
    """Bind only the exact authenticated slot. Never look up a newer attempt."""
    keys = {"message_type", "case_id", "correlation_id", "sender", "recipient", "payload"}
    if (not isinstance(envelope, dict) or set(envelope) != keys
            or envelope["message_type"] != "FOLLOWUP_DUE"
            or envelope["sender"] != "dispatcher" or envelope["recipient"] != "sentinel"):
        raise ValueError("Invalid follow-up envelope")
    payload = envelope["payload"]
    if not isinstance(payload, dict) or set(payload) != {"commitment_id", "scheduled_for"}:
        raise ValueError("Invalid follow-up payload")
    scheduled = payload["scheduled_for"]
    if not isinstance(scheduled, str) or not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?(?:Z|\+00:00)",
        scheduled,
    ):
        raise ValueError("Expected a UTC follow-up timestamp")
    datetime.fromisoformat(scheduled)
    commitment = _uuid(payload["commitment_id"])
    correlation = _uuid(envelope["correlation_id"])
    nonce = rpc("begin_followup", {
        "p_commitment_id": str(commitment),
        "p_case_id": str(_uuid(envelope["case_id"])),
        "p_correlation_id": str(correlation),
        "p_scheduled_for": scheduled,
    })
    if nonce is None:
        return None
    return FollowupLease(commitment, correlation, _uuid(nonce))


def finish_unresolved(claim: FollowupLease, *, rpc: Rpc) -> str:
    """Only for a trusted, authoritative unresolved decision."""
    result = rpc("record_unresolved_followup", {
        "p_event": str(claim.correlation_id), "p_token": str(claim._fence),
    })
    if result not in {"scheduled", "reminder", "escalated", "stale", "unsupported"}:
        raise RuntimeError("Unexpected transaction response")
    return result


def handle_followup(
    envelope: dict,
    *,
    verify: Callable[[UUID, UUID], Verification],
    rpc: Rpc,
) -> str:
    """Unresolved-only adapter. Verified persistence still requires Sentinel's finish contract."""
    claim = claim_followup(envelope, rpc=rpc)
    if claim is None:
        return "stale"
    verdict = verify(claim.commitment_id, claim.correlation_id)
    if verdict is Verification.VERIFIED:
        return "defer_to_sentinel"
    if verdict is not Verification.UNRESOLVED:
        return "unavailable"
    return finish_unresolved(claim, rpc=rpc)
