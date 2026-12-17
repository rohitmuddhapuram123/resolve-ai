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
from backend.memory import MemoryAdapter
from backend.outcome_memory import OutcomeMemory
from backend.payment_dispatch_worker import require_registered_scope, validate_recovered_scope
from backend.payment_lifecycle import PaymentOutcomeMemoryRepository


async def poll_role(database, config, role, dispatcher, interval):
    await database.require_business_rpcs((BusinessRPC.PAYMENT_STEP,))
    while True:
        outcome = await database.business_rpc(BusinessRPC.PAYMENT_STEP, {
            "p_scope": config.scope.as_record(), "p_role": role, "p_dispatcher": str(dispatcher),
        })
        if outcome is not None:
            if not isinstance(outcome, dict) or outcome.get("state") not in {
                "refund_accepted", "recorded", "registered", "closed", "verified", "followup_reserved",
                "waiting", "reminder", "escalated",
            }:
                raise DatabaseUnavailable
            summary = {"state": outcome["state"]}
            if outcome["state"] == "closed":
                summary["case_id"] = str(UUID(outcome["entity_id"]))
            print(json.dumps(summary))
        if interval is None:
            return 0
        await asyncio.sleep(interval)


async def run_listener_and_poll(config, database, role, dispatcher, interval):
    tasks = {
        asyncio.create_task(run_listener(config, database, payment_runtime=True)),
        asyncio.create_task(poll_role(database, config, role, dispatcher, interval)),
    }
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        return max(task.result() for task in done)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def poll_memory(database, config, dispatcher, interval):
    await database.require_business_rpcs((BusinessRPC.PAYMENT_MEMORY_TAKE, BusinessRPC.CLOSED_OUTCOME,
                                         BusinessRPC.RETENTION_CLAIM, BusinessRPC.RETENTION_FINISH))
    memory = MemoryAdapter.for_cloud(enabled=True, bank_id=config.memory_bank,
                                     allowed_banks=(config.memory_bank,), api_key=config.memory_key)
    processor = OutcomeMemory(PaymentOutcomeMemoryRepository(database), memory)
    try:
        while True:
            case_id = await database.business_rpc(BusinessRPC.PAYMENT_MEMORY_TAKE, {
                "p_scope": config.scope.as_record(), "p_dispatcher": str(dispatcher),
                "p_bank_id": config.memory_bank,
            })
            if case_id is not None:
                result = await processor.process(UUID(case_id))
                if result is not None:
                    print(result.state.value)
            await asyncio.sleep(interval)
    finally:
        await memory.aclose()



async def run(args) -> int:
    values = {**dotenv_values(args.env_file, encoding="utf-8-sig", interpolate=False), **os.environ}
    role = WorkerRole.SENTINEL if args.role == "scheduler" else WorkerRole(args.role)
    if args.investigation_file or args.retain_case:
        mode = WorkerMode.INVESTIGATE if args.investigation_file else WorkerMode.RETAIN
        config = parse_worker_config(role, mode, values)
        if args.recovered:
            validate_recovered_scope(config.scope)
            if not (mode is WorkerMode.RETAIN and config.memory_bank is None):
                database = Database(config.database)
                try:
                    await require_registered_scope(database, config.scope, _setting_id(values, "BAND_DISPATCHER_AGENT_ID"))
                finally:
                    await database.aclose()
        target = read_payment_event(args.investigation_file) if args.investigation_file else UUID(args.retain_case)
        print(await run_job(config, mode, target))
        return 0
    mode = WorkerMode.RETAIN if args.memory_loop else WorkerMode.ADMISSION
    config = parse_worker_config(role, mode, values)
    if args.recovered:
        validate_recovered_scope(config.scope)
    if args.memory_loop and config.memory_bank is None:
        print("disabled")
        return 0
    dispatcher = _setting_id(values, "BAND_DISPATCHER_AGENT_ID")
    if dispatcher in (config.scope.band.room_id, config.scope.band.atlas_id, config.scope.band.nexus_id,
                      config.scope.sentinel_id):
        raise ConfigError("dispatcher_id_must_be_distinct")
    if args.check_config:
        print("Payment worker configuration valid")
        return 0
    database = Database(config.database)
    try:
        if args.recovered:
            await require_registered_scope(database, config.scope, dispatcher)
        if args.memory_loop:
            await poll_memory(database, config, dispatcher, args.poll_seconds or 2.0)
            return 0
        if args.listen:
            if args.role == "scheduler":
                raise ConfigError("scheduler_does_not_receive_band_messages")
            if args.poll_seconds is not None:
                return await run_listener_and_poll(config, database, args.role, dispatcher, args.poll_seconds)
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
        return await poll_role(database, config, args.role, dispatcher, args.poll_seconds)
    finally:
        await database.aclose()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", type=Path, default=Path(__file__).resolve().parents[1] / ".env")
    parser.add_argument("--role", required=True, choices=("atlas", "nexus", "sentinel", "scheduler"))
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--listen", action="store_true")
    modes.add_argument("--memory-loop", action="store_true")
    parser.add_argument("--recovered", action="store_true")
    parser.add_argument("--poll-seconds", type=float)
    modes.add_argument("--investigation-file", type=Path)
    modes.add_argument("--retain-case")
    modes.add_argument("--check-config", action="store_true")
    modes.add_argument("--settle", nargs=3, metavar=("ACTION_UUID", "EVIDENCE_UUID", "OBSERVED_AT"))
    args = parser.parse_args()
    if args.poll_seconds is not None and not 0.5 <= args.poll_seconds <= 60:
        parser.error("poll interval must be between 0.5 and 60 seconds")
    if args.memory_loop and not args.recovered:
        parser.error("memory polling requires the recovered runtime")
    if (args.investigation_file or args.retain_case or args.memory_loop) and args.role != "atlas":
        parser.error("investigation and retention require the Atlas profile")
    if args.settle and args.role != "scheduler":
        parser.error("synthetic settlement requires the scheduler operator profile")
    try:
        return asyncio.run(run(args))
    except KeyboardInterrupt:
        return 0
    except (ConfigError, DatabaseUnavailable, ValueError):
        print("Payment configuration or persistence unavailable")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
