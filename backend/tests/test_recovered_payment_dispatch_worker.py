"""Recovered RPC contract. HTTP is replaced by a labeled offline double."""

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from backend.band_dispatcher import DispatchResult, DispatchState, FinishOutcome
from backend.business_persistence import BusinessDispatchScope
from backend.business_worker import ConfigError
from backend.database import BusinessRPC, DatabaseUnavailable
from backend.nexus import NexusScope
from backend.payment_dispatch_worker import RecoveredPaymentOutboxRepository


def test_recovered_dispatcher_keeps_scope_key_and_receipt_distinct():
    now = datetime.now(UTC)
    room, atlas, nexus, sentinel, event, fence, receipt = (uuid4() for _ in range(7))
    canonical = "band:MONITOR_COMMITMENT:" + str(uuid4()) + ":verify_refund_settlement"
    body = '{"message_type":"MONITOR_COMMITMENT"}'

    class FixtureRPC:
        async def business_rpc(self, operation, args):
            if operation is BusinessRPC.RECOVERED_OUTBOX_CLAIM:
                assert args == {"p_now": now.isoformat()}
                return [{
                    "event_id": str(event), "event_key": canonical, "room_id": str(room), "content": body,
                    "fence": str(fence), "expires_at": (now + timedelta(seconds=60)).isoformat(), "started_at": None,
                }]
            if operation is BusinessRPC.RECOVERED_OUTBOX_RECONCILE:
                return []
            if operation is BusinessRPC.RECOVERED_OUTBOX_BEGIN:
                assert args == {"p_event_id": str(event), "p_fence": str(fence), "p_now": now.isoformat()}
                return True
            assert operation is BusinessRPC.RECOVERED_OUTBOX_FINISH
            assert args == {
                "p_event_id": str(event), "p_event_key": canonical, "p_room_id": str(room), "p_content": body,
                "p_fence": str(fence), "p_state": "sent", "p_receipt_id": str(receipt), "p_now": now.isoformat(),
            }
            return "receipt_conflict"

    band = NexusScope(room, atlas, nexus)
    repo = RecoveredPaymentOutboxRepository(
        FixtureRPC(), BusinessDispatchScope("resolveai-demo-v1", "https://api.band.ai", band, sentinel),
    )
    with pytest.raises(ConfigError, match="recovered_outbox_scope_mismatch"):
        RecoveredPaymentOutboxRepository(FixtureRPC(), BusinessDispatchScope("wrong", "https://api.band.ai", band, sentinel))

    async def exercise():
        claim = await repo.claim_next(now)
        assert claim.event_key == canonical
        assert await repo.begin_send(claim, now)
        assert await repo.finish(claim, DispatchResult(DispatchState.SENT, receipt), now) is FinishOutcome.RECEIPT_CONFLICT
        assert await repo.claim_uncertain(now) is None

    asyncio.run(exercise())
    with pytest.raises(DatabaseUnavailable):
        repo._decode_claim({"room_id": str(uuid4())}, False)
