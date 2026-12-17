"""Provisional role workers and explicit synthetic settlement operator command."""

import argparse
import asyncio
from datetime import datetime
import json
import os
from pathlib import Path
from uuid import UUID

from dotenv import dotenv_values

from backend.business_worker import (
    ConfigError, WorkerMode, WorkerRole, _setting_id, parse_worker_config, read_payment_event, run_job, run_listener,
)
from backend.database import BusinessRPC, Database, DatabaseUnavailable


async def run(args) -> int:
    values = {**dotenv_values(args.env_file, encoding="utf-8-sig", interpolate=False), **os.environ}
    role = WorkerRole.SENTINEL if args.role == "scheduler" else WorkerRole(args.role)
    if args.investigation_file or args.retain_case:
        mode = WorkerMode.INVESTIGATE if args.investigation_file else WorkerMode.RETAIN
        config = parse_worker_config(role, mode, values)
        target = read_payment_event(args.investigation_file) if args.investigation_file else UUID(args.retain_case)
        print(await run_job(config, mode, target))
        return 0
    config = parse_worker_config(role, WorkerMode.ADMISSION, values)
    dispatcher = _setting_id(values, "BAND_DISPATCHER_AGENT_ID")
    if dispatcher in (config.scope.band.room_id, config.scope.band.atlas_id, config.scope.band.nexus_id,
                      config.scope.sentinel_id):
        raise ConfigError("dispatcher_id_must_be_distinct")
    if args.check_config:
        print("Payment worker configuration valid")
        return 0
    database = Database(config.database)
    try:
        if args.listen:
            if args.role == "scheduler":
                raise ConfigError("scheduler_does_not_receive_band_messages")
            return await run_listener(config, database, payment_runtime=True)
        if args.settle:
            action, evidence, observed = args.settle
            timestamp = datetime.fromisoformat(observed)
            if timestamp.utcoffset() is None:
                raise ValueError("Expected an observation timestamp with timezone")
            await database.require_business_rpcs((BusinessRPC.SIMULATE_SETTLEMENT,))
            result = await database.business_rpc(BusinessRPC.SIMULATE_SETTLEMENT, {
                "p_scope": config.scope.as_record(), "p_action": str(UUID(action)),
                "p_evidence": str(UUID(evidence)), "p_observed": timestamp.isoformat(),
            })
            if result != str(UUID(evidence)):
                raise DatabaseUnavailable
            print('{"state":"synthetic_settlement_recorded"}')
            return 0
        await database.require_business_rpcs((BusinessRPC.PAYMENT_STEP,))
        outcome = await database.business_rpc(BusinessRPC.PAYMENT_STEP, {
            "p_scope": config.scope.as_record(), "p_role": args.role, "p_dispatcher": str(dispatcher),
        })
        if outcome is not None:
            if not isinstance(outcome, dict) or outcome.get("state") not in {
                "refund_accepted", "recorded", "registered", "closed", "verified", "followup_reserved",
            }:
                raise DatabaseUnavailable
            summary = {"state": outcome["state"]}
            if outcome["state"] == "closed":
                summary["case_id"] = str(UUID(outcome["entity_id"]))
            print(json.dumps(summary))
        return 0
    finally:
        await database.aclose()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", type=Path, default=Path(__file__).resolve().parents[1] / ".env")
    parser.add_argument("--role", required=True, choices=("atlas", "nexus", "sentinel", "scheduler"))
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--listen", action="store_true")
    modes.add_argument("--investigation-file", type=Path)
    modes.add_argument("--retain-case")
    modes.add_argument("--check-config", action="store_true")
    modes.add_argument("--settle", nargs=3, metavar=("ACTION_UUID", "EVIDENCE_UUID", "OBSERVED_AT"))
    args = parser.parse_args()
    if (args.investigation_file or args.retain_case) and args.role != "atlas":
        parser.error("investigation and retention require the Atlas profile")
    if args.settle and args.role != "scheduler":
        parser.error("synthetic settlement requires the scheduler operator profile")
    try:
        return asyncio.run(run(args))
    except (ConfigError, DatabaseUnavailable, ValueError):
        print("Payment configuration or persistence unavailable")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
