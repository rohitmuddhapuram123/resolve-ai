"""Run one model-free ResolveAI smoke-test identity over BAND."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from enum import StrEnum
from pathlib import Path
from typing import Any, Protocol, runtime_checkable
from uuid import UUID, uuid4

import httpx
from band import (
    Agent,
    AgentConfig,
    AgentTools,
    ConflictPolicy,
    ExecutionContext,
    PlatformEvent,
    SessionConfig,
)
from band.client.rest import (
    AsyncRestClient,
    ChatMessageRequest,
    MessageSentResponse,
    RequestOptions,
)
from band.core import AgentInput, AgentToolsProtocol, PlatformMessage, SimpleAdapter
from band.core.exceptions import InputNotAccepted, RoomExecutionStoppedError
from band.preprocessing import DefaultPreprocessor
from band_rest.agent_api_messages.types import CreateAgentChatMessageResponse
from band_rest.errors import ForbiddenError
from dotenv import dotenv_values

ROOT_ENV = Path(__file__).resolve().parent.parent / ".env"
REST_URL = "https://api.band.ai"
WS_URL = "wss://app.band.ai/api/v1/socket/websocket"
START_TIMEOUT = 25
SEND_TIMEOUT = 8
ACK_TIMEOUT = 30
STOP_GRACE = 5
STOP_TIMEOUT = 10
MAX_CONTENT = 1024
MAX_RUNS = 256
KICKOFF = "resolveai-handshake v1 "
LEADING_MENTION = re.compile(r"^@\S+\s+")
ENVELOPE_FIELDS = {
    "version", "message_type", "run_id", "correlation_id", "sender", "recipient", "payload",
}
logger = logging.getLogger(__name__)


class Role(StrEnum):
    ATLAS = "atlas"
    NEXUS = "nexus"


class MessageType(StrEnum):
    REQUEST = "HANDSHAKE_REQUEST"
    ACK = "HANDSHAKE_ACK"


class Admission(StrEnum):
    STARTING = "starting"
    READY = "ready"
    CLOSED = "closed"


class ConfigError(ValueError):
    """A safe error containing only a setting name or validation rule."""


def uuid_string(value: object) -> str | None:
    if not isinstance(value, str) or len(value) != 36:
        return None
    try:
        identifier = UUID(value)
    except ValueError:
        return None
    return str(identifier) if identifier.int and str(identifier) == value.lower() else None


def uuid4_string(value: object) -> str | None:
    identifier = uuid_string(value)
    if identifier is not None and UUID(identifier).version == 4 and identifier == value:
        return identifier
    return None


@dataclass(frozen=True, slots=True)
class HandshakeConfig:
    role: Role
    agent_id: str
    peer_id: str
    room_id: str
    operator_id: str
    api_key: str = field(repr=False)


def parse_config(role: Role, values: Mapping[str, str | None]) -> HandshakeConfig:
    def required(name: str) -> str:
        value = values.get(name)
        if not value:
            raise ConfigError(f"{name} is required")
        if (len(value) > 512 or not value.isascii()
                or any(char.isspace() or not char.isprintable() for char in value)):
            raise ConfigError(f"{name} contains invalid characters")
        return value

    def required_id(name: str) -> str:
        value = uuid_string(required(name))
        if value is None:
            raise ConfigError(f"{name} must be a nonzero UUID")
        return value

    atlas_id = required_id("BAND_ATLAS_AGENT_ID")
    nexus_id = required_id("BAND_NEXUS_AGENT_ID")
    room_id = required_id("BAND_HANDSHAKE_ROOM_ID")
    operator_id = required_id("BAND_HANDSHAKE_OPERATOR_ID")
    atlas_key = required("BAND_ATLAS_API_KEY")
    nexus_key = required("BAND_NEXUS_API_KEY")
    if len({atlas_id, nexus_id, room_id, operator_id}) != 4:
        raise ConfigError("BAND agent, room and operator UUIDs must be distinct")
    if atlas_key == nexus_key:
        raise ConfigError("BAND agent API keys must be distinct")
    if role == Role.ATLAS:
        return HandshakeConfig(role, atlas_id, nexus_id, room_id, operator_id, atlas_key)
    return HandshakeConfig(role, nexus_id, atlas_id, room_id, operator_id, nexus_key)


def load_config(role: Role, path: Path = ROOT_ENV) -> HandshakeConfig:
    """Use the repository .env as the only source, with expansion disabled."""
    return parse_config(role, dotenv_values(path, interpolate=False))


def unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate JSON field")
    return result


@dataclass(frozen=True, slots=True)
class Envelope:
    message_type: MessageType
    run_id: str
    correlation_id: str
    request_message_id: str | None = None

    def encode(self) -> str:
        sender, recipient = roles_for(self.message_type)
        payload: dict[str, str | bool] = {"synthetic": True}
        if self.request_message_id is not None:
            payload["request_message_id"] = self.request_message_id
        return json.dumps({
            "version": 1,
            "message_type": self.message_type,
            "run_id": self.run_id,
            "correlation_id": self.correlation_id,
            "sender": sender,
            "recipient": recipient,
            "payload": payload,
        }, separators=(",", ":"))


def roles_for(message_type: MessageType) -> tuple[Role, Role]:
    if message_type == MessageType.REQUEST:
        return Role.ATLAS, Role.NEXUS
    return Role.NEXUS, Role.ATLAS


def parse_envelope(content: str, expected: MessageType) -> Envelope | None:
    try:
        body = json.loads(content, object_pairs_hook=unique_object)
    except (ValueError, RecursionError):
        return None
    if not isinstance(body, dict) or body.keys() != ENVELOPE_FIELDS:
        return None
    if type(body["version"]) is not int or body["version"] != 1:
        return None
    sender, recipient = roles_for(expected)
    if (body["message_type"], body["sender"], body["recipient"]) != (expected, sender, recipient):
        return None

    run_id = uuid4_string(body["run_id"])
    correlation_id = uuid4_string(body["correlation_id"])
    payload = body["payload"]
    if run_id is None or correlation_id is None or not isinstance(payload, dict):
        return None
    if payload.get("synthetic") is not True:
        return None
    if expected == MessageType.REQUEST and payload.keys() == {"synthetic"}:
        return Envelope(expected, run_id, correlation_id)
    if expected == MessageType.ACK and payload.keys() == {"synthetic", "request_message_id"}:
        request_id = uuid_string(payload["request_message_id"])
        if request_id is not None:
            return Envelope(expected, run_id, correlation_id, request_id)
    return None


class SingleAttemptMessages:
    """Route only chat-message creation through the worker-owned HTTP client."""

    def __init__(self, runtime: AsyncRestClient, bounded: AsyncRestClient):
        self.runtime = runtime.agent_api_messages
        self.bounded = bounded.agent_api_messages
        self.post_started = False

    def __getattr__(self, name: str) -> Any:
        return getattr(self.runtime, name)

    async def create_agent_chat_message(
        self, chat_id: str, *, message: ChatMessageRequest, request_options: RequestOptions | None = None,
    ) -> CreateAgentChatMessageResponse:
        options: RequestOptions = {**(request_options or {}), "max_retries": 0}
        # This records entry to the generated client, not server acceptance.
        self.post_started = True
        return await self.bounded.create_agent_chat_message(
            chat_id, message=message, request_options=options,
        )


class HandshakeRest:
    def __init__(self, runtime: AsyncRestClient, bounded: AsyncRestClient):
        self.runtime = runtime
        self.agent_api_messages = SingleAttemptMessages(runtime, bounded)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.runtime, name)


@runtime_checkable
class TracksMessagePost(Protocol):
    @property
    def message_post_started(self) -> bool: ...


class HandshakePreprocessor(DefaultPreprocessor):
    def __init__(self, room_id: str, rest: AsyncRestClient):
        super().__init__()
        self.room_id = room_id

        # Pinned to SDK 9.3.1 and band-client-rest 0.0.57. from_context()
        # constructs the subclass, then binds the SDK scope. Accepting this
        # REST facade is a source-verified composition, not a stock retry knob.
        class ScopedTools(AgentTools):
            def __init__(
                self, room_id: str, runtime: AsyncRestClient,
                participants: list[dict[str, Any]] | None = None, *,
                hub_room_id: str | None = None, agent_id: str | None = None,
            ):
                self.handshake_rest = HandshakeRest(runtime, rest)
                super().__init__(
                    room_id, self.handshake_rest, participants,
                    hub_room_id=hub_room_id, agent_id=agent_id,
                )

            @property
            def message_post_started(self) -> bool:
                return self.handshake_rest.agent_api_messages.post_started

        self.tools_type = ScopedTools

    def bind_tools(self, ctx: ExecutionContext, prepared: AgentInput) -> AgentInput:
        if ctx.room_id != self.room_id or prepared.room_id != ctx.room_id:
            raise InputNotAccepted("handshake input does not match its SDK room")
        # Native send checks stale bound scopes but permits an unbound tool.
        if ctx.current_scope is None:
            raise InputNotAccepted("handshake input has no active SDK turn")
        scoped = self.tools_type.from_context(ctx)
        scoped.turn = prepared.tools.turn
        return replace(prepared, tools=scoped)

    async def process_batch(
        self, ctx: ExecutionContext, events: Sequence[PlatformEvent], agent_id: str,
    ) -> AgentInput | None:
        prepared = await super().process_batch(ctx, events, agent_id)
        if prepared is None or prepared.room_id != self.room_id:
            return prepared
        return self.bind_tools(ctx, prepared)


@dataclass(slots=True)
class PendingRun:
    request: Envelope
    request_message_id: str
    deadline: float
    timer: asyncio.TimerHandle


class HandshakeAdapter(SimpleAdapter):
    def __init__(self, config: HandshakeConfig):
        super().__init__()
        self.config = config
        self.pending: PendingRun | None = None
        self.runs: set[str] = set()
        # At most two accepted transport IDs per reserved run.
        self.deliveries: set[str] = set()
        self.lock = asyncio.Lock()
        self.admission = Admission.STARTING
        self._startup_readiness: asyncio.Future[None] | None = None

    def _startup_signal(self) -> asyncio.Future[None]:
        if self._startup_readiness is None:
            self._startup_readiness = asyncio.get_running_loop().create_future()
        return self._startup_readiness

    def open_admission(self) -> bool:
        if self.admission is not Admission.STARTING:
            return False
        signal = self._startup_signal()
        if signal.done():
            return False
        self.admission = Admission.READY
        signal.set_result(None)
        return True

    def require_admission(self) -> None:
        if self.admission is Admission.STARTING:
            raise InputNotAccepted("handshake worker is starting", ready=self._startup_signal())
        if self.admission is Admission.CLOSED:
            raise InputNotAccepted("handshake worker admission is closed")

    def log(self, event: str, *, level: int = logging.INFO, **fields: str | int) -> None:
        logger.log(level, json.dumps({
            "event": event, "role": self.config.role, "room_id": self.config.room_id, **fields,
        }, separators=(",", ":")))

    async def on_message(
        self, msg: PlatformMessage, tools: AgentToolsProtocol, history: object,
        participants_msg: str | None, contacts_msg: str | None, *,
        is_session_bootstrap: bool, room_id: str,
    ) -> None:
        if self.admission is Admission.CLOSED:
            self.require_admission()
        incoming = self.validate_input(msg, room_id)
        posted = False
        if incoming is not None:
            # Defer valid startup input before any work or settlement. Recheck
            # inside the lock because shutdown does not wait for that lock.
            self.require_admission()
            async with self.lock:
                self.require_admission()
                posted = await self.handle(*incoming, tools)
        if not posted:
            await tools.no_reply("handshake_no_room_reply")

    def validate_input(self, msg: PlatformMessage, room_id: str) -> tuple[str, str | Envelope] | None:
        if room_id != self.config.room_id or msg.room_id != room_id:
            return None
        message_id = uuid_string(msg.id)
        if (message_id is None or msg.message_type != "text"
                or len(msg.content) > MAX_CONTENT or not self.addressed_to_worker(msg)):
            self.log("message_ignored", outcome="invalid_transport_or_size")
            return None

        content = LEADING_MENTION.sub("", msg.content, count=1)
        if (self.config.role == Role.ATLAS and msg.sender_type == "User"
                and msg.sender_id == self.config.operator_id):
            run_id = uuid4_string(content.removeprefix(KICKOFF)) if content.startswith(KICKOFF) else None
            if run_id is not None:
                return message_id, run_id
            self.log("message_ignored", outcome="invalid_kickoff", transport_message_id=message_id)
            return None

        if msg.sender_type != "Agent" or msg.sender_id != self.config.peer_id:
            self.log("message_ignored", outcome="unauthorized_sender", transport_message_id=message_id)
            return None
        expected = MessageType.ACK if self.config.role == Role.ATLAS else MessageType.REQUEST
        envelope = parse_envelope(content, expected)
        if envelope is None:
            self.log("message_ignored", outcome="invalid_envelope", transport_message_id=message_id)
            return None
        return message_id, envelope

    async def handle(
        self, message_id: str, incoming: str | Envelope, tools: AgentToolsProtocol,
    ) -> bool:
        if message_id in self.deliveries:
            self.log("message_ignored", outcome="duplicate_delivery", transport_message_id=message_id)
            return False
        if isinstance(incoming, str):
            return await self.kickoff(incoming, message_id, tools)
        if incoming.message_type is MessageType.ACK:
            self.accept_ack(incoming, message_id)
            return False
        return await self.acknowledge(incoming, message_id, tools)

    def addressed_to_worker(self, msg: PlatformMessage) -> bool:
        mentions = msg.metadata.get("mentions") if isinstance(msg.metadata, dict) else None
        if not isinstance(mentions, list) or len(mentions) != 1:
            return False
        mention = mentions[0]
        # The SDK's REST backlog projection drops kind. The addressed delivery
        # still has the recipient UUID. Explicit non-triggering references fail.
        return (isinstance(mention, dict) and mention.get("id") == self.config.agent_id
                and mention.get("kind") in (None, "mention"))

    def reserve_run(self, run_id: str, message_id: str) -> bool:
        if run_id in self.runs:
            outcome = "duplicate_run"
        elif len(self.runs) >= MAX_RUNS:
            outcome = "dedup_capacity_reached"
        else:
            self.runs.add(run_id)
            self.deliveries.add(message_id)
            return True
        self.log("message_ignored", outcome=outcome, run_id=run_id, transport_message_id=message_id)
        return False

    async def send(
        self, body: Envelope, input_message_id: str, tools: AgentToolsProtocol,
    ) -> str | None:
        self.require_admission()
        evidence = {
            "run_id": body.run_id, "correlation_id": body.correlation_id,
            "transport_message_id": input_message_id,
        }
        if not isinstance(tools, TracksMessagePost) or tools.message_post_started:
            self.log("send_refused", level=logging.WARNING, outcome="unexpected_send_tools", **evidence)
            return None

        try:
            async with asyncio.timeout(SEND_TIMEOUT):
                # ID-bearing mentions skip the SDK's handle/name-first lookup.
                mention = {"id": self.config.peer_id}
                for participant in tools.participants:
                    if participant.get("id") == self.config.peer_id and participant.get("handle"):
                        mention["handle"] = participant["handle"]
                        break
                receipt = await tools.send_message(body.encode(), mentions=[mention])
        except asyncio.CancelledError as error:
            if isinstance(error.__cause__, RoomExecutionStoppedError):
                self.log("send_refused", level=logging.WARNING, outcome="room_execution_stopped", **evidence)
            elif tools.message_post_started:
                self.log("send_outcome_uncertain", level=logging.WARNING, outcome="cancelled", **evidence)
            else:
                self.log("send_cancelled", level=logging.WARNING, outcome="before_dispatch", **evidence)
            raise
        except ForbiddenError:
            self.log("send_refused", level=logging.WARNING, outcome="forbidden", **evidence)
            return None
        except Exception as error:
            timed_out = isinstance(error, (TimeoutError, httpx.TimeoutException))
            self.log(
                "send_outcome_uncertain" if tools.message_post_started else "send_failed",
                level=logging.WARNING, outcome="send_timeout" if timed_out else "post_failed", **evidence,
            )
            return None
        if (not isinstance(receipt, MessageSentResponse) or receipt.success is not True
                or [item.id for item in receipt.recipients] != [self.config.peer_id]
                or (receipt_id := uuid_string(receipt.id)) is None):
            self.log("invalid_send_receipt", level=logging.WARNING, **evidence)
            return None
        return receipt_id

    async def kickoff(self, run_id: str, message_id: str, tools: AgentToolsProtocol) -> bool:
        loop = asyncio.get_running_loop()
        if self.pending and loop.time() >= self.pending.deadline:
            self.end_pending("handshake_timeout")
        if self.pending:
            self.log("message_ignored", outcome="run_already_pending", run_id=run_id)
            return False
        if not self.reserve_run(run_id, message_id):
            return False

        request = Envelope(MessageType.REQUEST, run_id, str(uuid4()))
        receipt_id = await self.send(request, message_id, tools)
        if receipt_id is None:
            return False
        self.log("request_sent", run_id=run_id, correlation_id=request.correlation_id,
                 transport_message_id=message_id, receipt_id=receipt_id)
        if self.admission is Admission.CLOSED:
            self.log("handshake_aborted", run_id=run_id, correlation_id=request.correlation_id,
                     request_message_id=receipt_id)
            return True
        deadline = loop.time() + ACK_TIMEOUT
        timer = loop.call_at(deadline, self.end_pending, "handshake_timeout")
        self.pending = PendingRun(request, receipt_id, deadline, timer)
        return True

    async def acknowledge(
        self, request: Envelope, message_id: str, tools: AgentToolsProtocol,
    ) -> bool:
        if not self.reserve_run(request.run_id, message_id):
            return False
        self.log("request_received", run_id=request.run_id, correlation_id=request.correlation_id,
                 transport_message_id=message_id)
        ack = Envelope(MessageType.ACK, request.run_id, request.correlation_id, message_id)
        receipt_id = await self.send(ack, message_id, tools)
        if receipt_id is None:
            return False
        self.log("ack_sent", run_id=ack.run_id, correlation_id=ack.correlation_id,
                 transport_message_id=message_id, receipt_id=receipt_id)
        return True

    def accept_ack(self, ack: Envelope, message_id: str) -> None:
        if self.pending and asyncio.get_running_loop().time() >= self.pending.deadline:
            self.end_pending("handshake_timeout")
        pending = self.pending
        if (pending is None or pending.request.run_id != ack.run_id
                or pending.request.correlation_id != ack.correlation_id
                or pending.request_message_id != ack.request_message_id):
            self.log("ack_ignored", outcome="no_matching_pending_request",
                     run_id=ack.run_id, correlation_id=ack.correlation_id, transport_message_id=message_id)
            return
        self.deliveries.add(message_id)
        self.log("ack_received", run_id=ack.run_id, correlation_id=ack.correlation_id,
                 transport_message_id=message_id)
        self.end_pending("handshake_verified", transport_message_id=message_id)

    def end_pending(self, event: str, **fields: str) -> None:
        pending = self.pending
        if pending is None:
            return
        self.pending = None
        pending.timer.cancel()
        self.log(event, run_id=pending.request.run_id, correlation_id=pending.request.correlation_id,
                 request_message_id=pending.request_message_id, **fields)

    async def on_cleanup(self, room_id: str) -> None:
        if room_id == self.config.room_id:
            self.close()

    def close(self) -> None:
        self.admission = Admission.CLOSED
        # Drop our reference without completing the future. Even cancellation
        # could wake SDK recovery before stop() begins.
        self._startup_readiness = None
        self.end_pending("handshake_aborted")

    @property
    def room_id(self) -> str:
        return self.config.room_id


class WorkerAdmission(Protocol):
    @property
    def room_id(self) -> str: ...
    def log(self, event: str, **fields: str | int) -> None: ...
    def open_admission(self) -> bool: ...
    def close(self) -> None: ...


async def serve(agent: Agent, adapter: WorkerAdmission) -> int:
    """Ctrl+C cancels this coroutine through asyncio.run on Windows."""
    adapter.log("worker_starting", pid=os.getpid())
    connected = False
    try:
        async with asyncio.timeout(START_TIMEOUT):
            await agent.start()
            link = agent.runtime.link
            if not agent.is_running or not link.is_connected:
                adapter.log("startup_failed", outcome="transport_not_connected")
                return 1
            if not link.is_room_subscribed(adapter.room_id):
                adapter.log("startup_failed", outcome="integration_room_not_subscribed")
                return 1
            if not adapter.open_admission():
                adapter.log("startup_failed", outcome="admission_closed")
                return 1
        connected = True
        adapter.log("transport_connected", pid=os.getpid())
        await agent.run_forever(install_signal_handlers=False)
        adapter.log("transport_disconnected")
    except TimeoutError:
        adapter.log("worker_failed" if connected else "startup_failed", outcome="timeout")
    except Exception:
        adapter.log("worker_failed" if connected else "startup_failed", outcome="sdk_error")
    finally:
        adapter.close()
        try:
            async with asyncio.timeout(STOP_TIMEOUT):
                graceful = await agent.stop(timeout=STOP_GRACE)
        except TimeoutError:
            adapter.log("shutdown_incomplete", outcome="timeout")
        except Exception:
            adapter.log("shutdown_incomplete", outcome="sdk_error")
        else:
            adapter.log("worker_stopped", outcome="graceful" if graceful else "turn_cancelled")
    return 1


async def run_worker(config: HandshakeConfig) -> int:
    async with httpx.AsyncClient(
        verify=True, follow_redirects=False, trust_env=False, timeout=SEND_TIMEOUT,
    ) as http:
        rest = AsyncRestClient(base_url=REST_URL, api_key=config.api_key, httpx_client=http)
        adapter = HandshakeAdapter(config)
        # Authenticate the credential against its claimed agent before opening
        # the socket. Do not let a local ID/key mix-up send under another agent.
        async with asyncio.timeout(SEND_TIMEOUT):
            profile = await rest.agent_api_identity.get_agent_me(request_options={"max_retries": 0})
        if profile.data is None or uuid_string(profile.data.id) != config.agent_id:
            adapter.log("startup_failed", outcome="authenticated_identity_mismatch")
            return 1
        adapter.log("identity_verified")
        agent = Agent.create(
            adapter=adapter, agent_id=config.agent_id, api_key=config.api_key,
            ws_url=WS_URL, rest_url=REST_URL,
            config=AgentConfig(conflict_policy=ConflictPolicy.REJECT),
            preprocessor=HandshakePreprocessor(config.room_id, rest),
            session_config=SessionConfig(
                _env_file=None,
                enable_context_cache=False, enable_context_hydration=False,
                enable_working_state=False, max_cycle_seconds=15,
                max_message_retries=1, consume_all_queued=False, report_turn_failures_to_room=False,
            ),
        )
        return await serve(agent, adapter)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--role", type=Role, choices=list(Role), required=True)
    args = parser.parse_args()
    # Only our structured output is enabled in this CLI. SDK diagnostics can
    # include upstream errors, room content or connection details.
    logging.basicConfig(handlers=[logging.NullHandler()], force=True)
    logger.addHandler(logging.StreamHandler())
    logger.setLevel(logging.INFO)
    logger.propagate = False
    try:
        config = load_config(args.role)
        return asyncio.run(run_worker(config))
    except ConfigError as error:
        outcome, code = str(error), 2
    except KeyboardInterrupt:
        outcome, code = "interrupted", 130
    except TimeoutError:
        outcome, code = "startup_timeout", 1
    except Exception:
        outcome, code = "startup_error", 1
    logger.info(json.dumps({"event": "worker_exit", "role": args.role, "outcome": outcome}))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
