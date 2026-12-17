"""Run a bounded pass of the provisional payment BAND dispatcher."""

import argparse
import asyncio
import os
from pathlib import Path

from dotenv import dotenv_values

from backend.band_dispatcher import AgentIdentity, DispatchResult, FinishOutcome, OutboxClaim, open_dispatcher
from backend.business_persistence import BusinessDispatchScope, _uuid
from backend.business_worker import ConfigError, WorkerMode, WorkerRole, parse_worker_config, _setting_id
from backend.database import BusinessRPC, Database, DatabaseUnavailable
from backend.payment_lifecycle import _timestamp


class PaymentOutboxRepository:
    def __init__(self, database: Database, scope: BusinessDispatchScope):
        self._db = database
        self._scope = scope

    async def _claim(self, reconcile: bool) -> OutboxClaim | None:
        response = await self._db.business_rpc(BusinessRPC.OUTBOX_CLAIM, {
            "p_deployment": self._scope.deployment_id,
            "p_authority": self._scope.band_authority,
            "p_room": str(self._scope.band.room_id),
            "p_reconcile": reconcile,
        })
        if response is None:
            return None
        try:
            if not isinstance(response["event_key"], str) or not isinstance(response["content"], str):
                raise ValueError
            started = response["started_at"]
            if reconcile != (started is not None):
                raise ValueError
            return OutboxClaim(
                _uuid(response["event_id"]), response["event_key"], _uuid(response["room_id"]),
                response["content"], _uuid(response["fence"]), _timestamp(response["expires_at"]),
                _timestamp(started) if started is not None else None,
            )
        except (KeyError, TypeError, ValueError):
            raise DatabaseUnavailable from None

    async def claim_next(self, now) -> OutboxClaim | None:
        return await self._claim(False)

    async def claim_uncertain(self, now) -> OutboxClaim | None:
        return await self._claim(True)

    async def begin_send(self, claim: OutboxClaim, now) -> bool:
        result = await self._db.business_rpc(BusinessRPC.OUTBOX_BEGIN, {
            "p_event": str(claim.event_id), "p_fence": str(claim.fence),
        })
        if type(result) is not bool:
            raise DatabaseUnavailable
        return result

    async def finish(self, claim: OutboxClaim, result: DispatchResult, now) -> FinishOutcome:
        response = await self._db.business_rpc(BusinessRPC.OUTBOX_FINISH, {
            "p_event": str(claim.event_id), "p_fence": str(claim.fence),
            "p_state": result.state.value, "p_receipt": str(result.receipt_id) if result.receipt_id else None,
        })
        try:
            return FinishOutcome(response)
        except (TypeError, ValueError):
            raise DatabaseUnavailable from None


async def dispatch_once(env_file: Path, *, check_config: bool) -> None:
    values = {**dotenv_values(env_file, encoding="utf-8-sig", interpolate=False), **os.environ}
    configs = [parse_worker_config(role, WorkerMode.ADMISSION, values) for role in WorkerRole]
    config = configs[0]
    room = config.scope.band.room_id
    participants = {c.role.value: _uuid(c.agent_id) for c in configs}
    participants["dispatcher"] = _setting_id(values, "BAND_DISPATCHER_AGENT_ID")
    identities = {c.role.value: AgentIdentity(participants[c.role.value], c.api_key) for c in configs}
    database = Database(config.database)
    try:
        repo = PaymentOutboxRepository(database, config.scope)
        async with open_dispatcher(repo, room, participants, identities, dispatcher_env_file=env_file) as dispatcher:
            if check_config:
                print("Dispatcher configuration valid")
                return
            await database.require_business_rpcs(
                (BusinessRPC.OUTBOX_CLAIM, BusinessRPC.OUTBOX_BEGIN, BusinessRPC.OUTBOX_FINISH),
            )
            for result in (await dispatcher.reconcile_next(), await dispatcher.dispatch_next()):
                if result is not None:
                    print(result.state.value)
    finally:
        await database.aclose()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", type=Path, default=Path(__file__).resolve().parents[1] / ".env")
    parser.add_argument("--check-config", action="store_true")
    args = parser.parse_args()
    try:
        asyncio.run(dispatch_once(args.env_file, check_config=args.check_config))
    except (ConfigError, DatabaseUnavailable, ValueError):
        print("Dispatcher configuration or persistence unavailable")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
