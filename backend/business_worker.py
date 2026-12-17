"""ResolveAI BAND workers and trusted operator jobs for deployed business RPCs."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from uuid import UUID

import httpx
from band import Agent, AgentConfig, ConflictPolicy, SessionConfig
from band.client.rest import AsyncRestClient
from band.core import AgentToolsProtocol, PlatformMessage, SimpleAdapter
from band.core.exceptions import InputNotAccepted
from dotenv import dotenv_values

from backend.atlas import AtlasInvestigator, InvestigationEvent, IssueType, Outcome
from backend.band_handshake import Admission, ConfigError, REST_URL, ROOT_ENV, SEND_TIMEOUT, WS_URL, serve, unique_object, uuid_string
from backend.business_persistence import AtlasPaymentRepository, BusinessDispatchScope, NexusPaymentRepository
from backend.database import BusinessRPC, Database, DatabaseConfig, DatabaseUnavailable, LocalPostgrestConfig
from backend.memory import CLOUD_URL, SMOKE_TEST_BANK, MemoryAdapter, RetainState
from backend.nexus import InvalidHandoff, NexusScope
from backend.outcome_memory import OutcomeMemory
from backend.payment_lifecycle import InvalidLifecycleDelivery, PaymentLifecycleRepository, PaymentOutcomeMemoryRepository
from backend.sentinel import FollowupRequest, InvalidMonitorMessage, SentinelScope, parse_message

logger = logging.getLogger(__name__)


class WorkerRole(StrEnum):
    ATLAS = "atlas"
    NEXUS = "nexus"
    SENTINEL = "sentinel"


class WorkerMode(StrEnum):
    ADMISSION = "admission"
    INVESTIGATE = "investigate"
    RETAIN = "retain"


class WorkerPersistenceError(RuntimeError):
    """A durable admission was not confirmed."""


@dataclass(frozen=True, slots=True)
class WorkerConfig:
    role: WorkerRole
    scope: BusinessDispatchScope
    database: DatabaseConfig | LocalPostgrestConfig
    api_key: str | None = field(default=None, repr=False)
    dispatcher_id: UUID | None = None
    payment_grace: timedelta | None = None
    memory_bank: str | None = None
    memory_key: str | None = field(default=None, repr=False)

    @property
    def agent_id(self) -> str:
        return str({
            WorkerRole.ATLAS: self.scope.band.atlas_id,
            WorkerRole.NEXUS: self.scope.band.nexus_id,
            WorkerRole.SENTINEL: self.scope.sentinel_id,
        }[self.role])


def _setting(values: Mapping[str, str | None], name: str, limit: int = 160) -> str:
    value = values.get(name)
    if not value or len(value) > limit or not value.isascii() or any(c.isspace() or not c.isprintable() for c in value):
        raise ConfigError(f"invalid_or_missing_{name}")
    return value


def _setting_id(values: Mapping[str, str | None], name: str) -> UUID:
    identifier = uuid_string(values.get(name))
    if identifier is None:
        raise ConfigError(f"invalid_or_missing_{name}")
    return UUID(identifier)


def parse_worker_config(role: WorkerRole, mode: WorkerMode, values: Mapping[str, str | None]) -> WorkerConfig:
    if mode is not WorkerMode.ADMISSION and role is not WorkerRole.ATLAS:
        raise ConfigError("atlas_job_requires_atlas_role")
    try:
        scope = BusinessDispatchScope(
            _setting(values, "RESOLVEAI_DEPLOYMENT_ID"), _setting(values, "RESOLVEAI_BAND_AUTHORITY"),
            NexusScope(*(_setting_id(values, name) for name in (
                "BAND_BUSINESS_ROOM_ID", "BAND_ATLAS_AGENT_ID", "BAND_NEXUS_AGENT_ID",
            ))),
            _setting_id(values, "BAND_SENTINEL_AGENT_ID"),
        )
    except ConfigError:
        raise
    except ValueError:
        raise ConfigError("business_band_ids_must_be_distinct") from None
    try:
        if "RESOLVEAI_LOCAL_POSTGREST_URL" in values or "RESOLVEAI_LOCAL_POSTGREST_JWT" in values:
            database = LocalPostgrestConfig(
                _setting(values, "RESOLVEAI_LOCAL_POSTGREST_URL"),
                _setting(values, "RESOLVEAI_LOCAL_POSTGREST_JWT", 4096),
            )
        else:
            database = DatabaseConfig(
                _setting(values, "SUPABASE_URL"), _setting(values, "SUPABASE_PROJECT_REF"),
                _setting(values, "SUPABASE_SERVICE_ROLE_KEY", 4096),
            )
    except DatabaseUnavailable:
        raise ConfigError("invalid_supabase_configuration") from None

    if mode is WorkerMode.ADMISSION:
        dispatcher_id = _setting_id(values, "BAND_DISPATCHER_AGENT_ID") if role is WorkerRole.SENTINEL else None
        if dispatcher_id in (scope.band.room_id, scope.band.atlas_id, scope.band.nexus_id, scope.sentinel_id):
            raise ConfigError("dispatcher_id_must_be_distinct")
        return WorkerConfig(role, scope, database, _setting(values, f"BAND_{role.upper()}_API_KEY", 512), dispatcher_id)

    grace = None
    if mode is WorkerMode.INVESTIGATE:
        seconds = _setting(values, "RESOLVEAI_PAYMENT_GRACE_SECONDS", 5)
        if not seconds.isdecimal() or not 1 <= int(seconds) <= 86400:
            raise ConfigError("invalid_RESOLVEAI_PAYMENT_GRACE_SECONDS")
        grace = timedelta(seconds=int(seconds))
    memory = values.get("RESOLVEAI_MEMORY_ENABLED", "false")
    if memory not in ("true", "false"):
        raise ConfigError("invalid_RESOLVEAI_MEMORY_ENABLED")
    if memory == "false":
        return WorkerConfig(role, scope, database, payment_grace=grace)
    bank = _setting(values, "HINDSIGHT_BUSINESS_BANK_ID", 80)
    if bank == SMOKE_TEST_BANK or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,79}", bank):
        raise ConfigError("invalid_HINDSIGHT_BUSINESS_BANK_ID")
    if values.get("HINDSIGHT_API_URL", CLOUD_URL) != CLOUD_URL:
        raise ConfigError("invalid_HINDSIGHT_API_URL")
    return WorkerConfig(role, scope, database, payment_grace=grace,
                        memory_bank=bank, memory_key=_setting(values, "HINDSIGHT_API_KEY", 4096))


class BusinessAdapter(SimpleAdapter):
    """Durable intake only. Business messages are sent exclusively by the outbox dispatcher."""

    def __init__(self, config: WorkerConfig, database: Database, *, payment_runtime: bool = False):
        super().__init__()
        self._config = config
        self._runtime_db = database if payment_runtime else None
        self._lifecycle = PaymentLifecycleRepository(database, config.scope)
        self._nexus = NexusPaymentRepository(database, config.scope) if config.role is WorkerRole.NEXUS else None
        self._admission = Admission.STARTING
        self._ready: asyncio.Future[None] | None = None
        self._lock = asyncio.Lock()
        self._sentinel_scope = None
        if config.role is WorkerRole.SENTINEL and config.dispatcher_id is not None:
            s = config.scope
            self._sentinel_scope = SentinelScope(s.band.room_id, s.band.nexus_id, s.sentinel_id, config.dispatcher_id)

    @property
    def room_id(self) -> str:
        return str(self._config.scope.band.room_id)

    def log(self, event: str, **fields: str | int) -> None:
        logger.info(json.dumps({"event": event, "role": self._config.role, **fields}))

    def open_admission(self) -> bool:
        if self._admission is not Admission.STARTING or (self._ready is not None and self._ready.done()):
            return False
        self._admission = Admission.READY
        if self._ready is not None:
            self._ready.set_result(None)
        return True

    def close(self) -> None:
        self._admission = Admission.CLOSED
        self._ready = None

    def _require_ready(self) -> None:
        if self._admission is Admission.STARTING:
            if self._ready is None:
                self._ready = asyncio.get_running_loop().create_future()
            raise InputNotAccepted("Business intake is starting", ready=self._ready)
        if self._admission is Admission.CLOSED:
            raise InputNotAccepted("Business intake is closed")

    async def on_cleanup(self, room_id: str) -> None:
        if room_id == self.room_id:
            self.close()

    async def on_message(
        self, msg: PlatformMessage, tools: AgentToolsProtocol, history: object,
        participants_msg: str | None, contacts_msg: str | None, *, is_session_bootstrap: bool, room_id: str,
    ) -> None:
        if self._admission is Admission.CLOSED:
            self._require_ready()
        if room_id != self.room_id or uuid_string(msg.room_id) != self.room_id:
            await tools.no_reply("outside_business_room")
            return
        self._require_ready()
        async with self._lock:
            self._require_ready()
            try:
                if self._config.role is WorkerRole.ATLAS:
                    result = await self._lifecycle.consume_atlas(msg)
                    state = result.state.value
                elif self._nexus is not None:
                    state = (await self._nexus.admit(msg)).value
                elif self._sentinel_scope is not None:
                    request = parse_message(msg, self._sentinel_scope)
                    if isinstance(request, FollowupRequest):
                        if self._runtime_db is None:
                            raise InputNotAccepted("Scheduler execution is unavailable in admission-only mode")
                        saved = await self._runtime_db.business_rpc(BusinessRPC.FOLLOWUP_ADMIT, {
                            "p_scope": self._config.scope.as_record(), "p_receipt": str(request.delivery.transport_id),
                            "p_sender": str(self._config.dispatcher_id), "p_reservation": str(request.reservation_id),
                            "p_commitment": str(request.commitment_id), "p_case": str(request.delivery.case_id),
                            "p_scheduled": request.scheduled_for.isoformat(),
                        })
                        if saved is not True:
                            raise DatabaseUnavailable
                        state = "waiting_receipt"
                    else:
                        state = (await self._lifecycle.admit_monitor(msg)).state.value
                else:
                    raise WorkerPersistenceError("No Sentinel route is configured")
            except (InvalidHandoff, InvalidLifecycleDelivery, InvalidMonitorMessage, ValueError):
                state = "invalid"
            except DatabaseUnavailable:
                self.log("admission_unconfirmed")
                # The request may have committed. The SDK can retry only through
                # the same durable receipt identity, with its configured retry cap.
                raise WorkerPersistenceError("Durable admission was not confirmed") from None
            if self._admission is Admission.CLOSED:
                if state != "invalid":
                    raise WorkerPersistenceError("Worker closed before turn completion")
                self._require_ready()
            self.log("business_intake", outcome=state)
            await tools.no_reply("business_intake_no_room_reply")


async def run_listener(config: WorkerConfig, database: Database, *, payment_runtime: bool = False) -> int:
    if not config.api_key or (config.role is WorkerRole.SENTINEL and config.dispatcher_id is None):
        raise ConfigError("business_listener_configuration_incomplete")
    operation = BusinessRPC.NEXUS_ADMIT if config.role is WorkerRole.NEXUS else BusinessRPC.LIFECYCLE_ADMIT
    required = (operation, BusinessRPC.FOLLOWUP_ADMIT) if payment_runtime and config.role is WorkerRole.SENTINEL else (operation,)
    await database.require_business_rpcs(required)
    adapter = BusinessAdapter(config, database, payment_runtime=payment_runtime) if payment_runtime else BusinessAdapter(config, database)
    async with httpx.AsyncClient(verify=True, follow_redirects=False, trust_env=False, timeout=SEND_TIMEOUT) as http:
        rest = AsyncRestClient(base_url=REST_URL, api_key=config.api_key, httpx_client=http)
        async with asyncio.timeout(SEND_TIMEOUT):
            profile = await rest.agent_api_identity.get_agent_me(request_options={"max_retries": 0})
        if profile.data is None or uuid_string(profile.data.id) != config.agent_id:
            adapter.log("startup_failed", outcome="authenticated_identity_mismatch")
            return 1
    adapter.log("identity_verified", mode=WorkerMode.ADMISSION)
    agent = Agent.create(
        adapter=adapter, agent_id=config.agent_id, api_key=config.api_key, ws_url=WS_URL, rest_url=REST_URL,
        config=AgentConfig(conflict_policy=ConflictPolicy.REJECT),
        session_config=SessionConfig(
            _env_file=None, enable_context_cache=False, enable_context_hydration=False,
            enable_working_state=False, max_cycle_seconds=15, max_message_retries=1,
            consume_all_queued=False, report_turn_failures_to_room=False,
        ),
    )
    return await serve(agent, adapter)


def read_payment_event(path: Path) -> InvestigationEvent:
    try:
        with path.open("rb") as stream:
            source = stream.read(4097)
        if len(source) > 4096:
            raise ValueError
        row = json.loads(source, object_pairs_hook=unique_object)
        if not isinstance(row, dict) or row.keys() != {"event_key", "correlation_id", "customer_id", "payment_id"}:
            raise ValueError
        return InvestigationEvent(
            row["event_key"], _setting_id(row, "correlation_id"), IssueType.PAYMENT_MISMATCH,
            _setting_id(row, "customer_id"), _setting_id(row, "payment_id"),
        )
    except (OSError, ValueError, TypeError, RecursionError):
        raise ConfigError("invalid_trusted_investigation_file") from None


async def run_job(config: WorkerConfig, mode: WorkerMode, target: InvestigationEvent | UUID) -> str:
    if config.role is not WorkerRole.ATLAS or mode is WorkerMode.ADMISSION:
        raise ConfigError("atlas_job_requires_atlas_role")
    if mode is WorkerMode.RETAIN and config.memory_bank is None:
        return RetainState.DISABLED
    database = Database(config.database)
    memory = None
    try:
        if mode is WorkerMode.INVESTIGATE and isinstance(target, InvestigationEvent) and config.payment_grace is not None:
            await database.require_business_rpcs((BusinessRPC.ATLAS_CLAIM, BusinessRPC.ATLAS_CASE, BusinessRPC.ATLAS_FINISH))
        elif mode is WorkerMode.RETAIN and isinstance(target, UUID):
            await database.require_business_rpcs((BusinessRPC.CLOSED_OUTCOME, BusinessRPC.RETENTION_CLAIM, BusinessRPC.RETENTION_FINISH))
        else:
            raise ConfigError("invalid_atlas_job")
        if config.memory_bank:
            memory = MemoryAdapter.for_cloud(enabled=True, bank_id=config.memory_bank,
                                             allowed_banks=(config.memory_bank,), api_key=config.memory_key)
        if mode is WorkerMode.INVESTIGATE:
            repository = AtlasPaymentRepository(database, config.scope, payment_grace=config.payment_grace)
            result = await AtlasInvestigator(repository, repository, payment_grace=config.payment_grace,
                                             memory=memory).investigate(target, now=datetime.now(UTC))
            return result.finding.outcome
        result = await OutcomeMemory(PaymentOutcomeMemoryRepository(database), memory).process(target)
        return result.state if result is not None else "no_retention_claim"
    finally:
        try:
            if memory is not None:
                await memory.aclose()
        finally:
            await database.aclose()


async def _listen(config: WorkerConfig) -> int:
    database = Database(config.database)
    try:
        return await run_listener(config, database)
    finally:
        await database.aclose()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--role", required=True, type=WorkerRole, choices=list(WorkerRole))
    profiles = parser.add_mutually_exclusive_group()
    profiles.add_argument("--admission-only", action="store_true")
    profiles.add_argument("--investigation-file", type=Path)
    profiles.add_argument("--retain-case")
    parser.add_argument("--check-config", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(handlers=[logging.NullHandler()], force=True)
    logger.addHandler(logging.StreamHandler())
    logger.setLevel(logging.INFO)
    logger.propagate = False
    outcome, code = "worker_failed", 1
    try:
        if not (args.admission_only or args.investigation_file or args.retain_case):
            raise ConfigError("full_workflow_requires_shared_persistence_contracts")
        mode = (WorkerMode.INVESTIGATE if args.investigation_file else
                WorkerMode.RETAIN if args.retain_case else WorkerMode.ADMISSION)
        values = {**dotenv_values(ROOT_ENV, encoding="utf-8-sig", interpolate=False), **os.environ}
        config = parse_worker_config(args.role, mode, values)
        if args.check_config:
            outcome, code = "local_configuration_valid", 0
        elif mode is WorkerMode.ADMISSION:
            code = asyncio.run(_listen(config))
            outcome = "listener_stopped"
        else:
            target = (read_payment_event(args.investigation_file) if mode is WorkerMode.INVESTIGATE
                      else _setting_id({"case_id": args.retain_case}, "case_id"))
            outcome = asyncio.run(run_job(config, mode, target))
            code = int(outcome in {
                Outcome.INCOMPLETE, Outcome.INCONSISTENT, RetainState.FAILED, RetainState.TIMED_OUT, RetainState.UNCERTAIN,
            })
    except ConfigError as error:
        outcome, code = str(error), 2
    except DatabaseUnavailable:
        outcome = "persistence_unavailable"
    except KeyboardInterrupt:
        outcome, code = "interrupted", 130
    except Exception:
        pass
    logger.info(json.dumps({"event": "worker_exit", "role": args.role, "outcome": outcome}))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
