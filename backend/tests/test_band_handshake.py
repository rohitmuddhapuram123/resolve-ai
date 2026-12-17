"""Offline tests. The real adapter receives synthetic events and uses fake transport."""

import asyncio
import json
import logging
import socket
import ssl
import sys
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import fields, replace
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import UUID

import httpx
import pytest
from band import Agent, AgentTools, ExecutionContext, SessionConfig
from band.client.rest import AsyncRestClient, MessageSentResponse
from band.client.streaming import MessageCreatedPayload
from band.core import PlatformMessage
from band.core.exceptions import InputNotAccepted, RoomExecutionStoppedError
from band.core.turn import Turn
from band.platform.event import MessageEvent
from band.preprocessing import DefaultPreprocessor
from band.runtime.originals import backlog_event
from band.runtime.tools import TurnEffect
from band_rest.core.api_error import ApiError
from band_rest.errors import ForbiddenError

from backend import band_handshake as handshake


def uid(number):
    return str(UUID(int=number, version=4))


ATLAS, NEXUS, ROOM, OPERATOR, RUN, CORRELATION, REQUEST, ACK = map(uid, range(1, 9))
FAKE_KEY = "atlas-synthetic-credential-for-a-test"


_network_denied = False
_loop_wakeup = ContextVar("handshake_test_loop_wakeup", default=False)


class UnexpectedNetwork(BaseException):
    """Bypass broad application Exception handlers so any network attempt fails a test."""


def deny_network(event, _args):
    if _network_denied and not _loop_wakeup.get() and event in {
        "socket.connect", "socket.getaddrinfo", "socket.gethostbyname",
        "socket.gethostbyaddr", "socket.getnameinfo", "socket.sendto", "socket.sendmsg",
    }:
        raise UnexpectedNetwork(f"Unexpected handshake test network operation: {event}")


sys.addaudithook(deny_network)


@pytest.fixture(autouse=True)
def offline_guard(monkeypatch):
    global _network_denied
    # Windows asyncio can use a local socket pair to wake its own event loop.
    socketpair = socket.socketpair

    def local_socketpair(*args, **kwargs):
        token = _loop_wakeup.set(True)
        try:
            return socketpair(*args, **kwargs)
        finally:
            _loop_wakeup.reset(token)

    monkeypatch.setattr(socket, "socketpair", local_socketpair)
    # DNS may run in an executor thread, which does not inherit ContextVars.
    _network_denied = True
    try:
        yield
    finally:
        _network_denied = False


@pytest.fixture
def settings():
    return {
        "BAND_ATLAS_AGENT_ID": ATLAS,
        "BAND_ATLAS_API_KEY": FAKE_KEY,
        "BAND_NEXUS_AGENT_ID": NEXUS,
        "BAND_NEXUS_API_KEY": "nexus-synthetic-credential-for-a-test",
        "BAND_HANDSHAKE_ROOM_ID": ROOM,
        "BAND_HANDSHAKE_OPERATOR_ID": OPERATOR,
    }


class Transport:
    def __init__(self, receipt_id):
        self.receipt_id = receipt_id
        self.posts = []
        self.release_send = None
        self.send_entered = asyncio.Event()
        self.error = None
        self.receipt_overrides = {}

    async def post(self, content, recipient):
        self.posts.append((json.loads(content), recipient))
        self.send_entered.set()
        if self.release_send is not None:
            await self.release_send.wait()
        if self.error:
            raise self.error
        if self.receipt_id is None:
            return None
        receipt = {
            "id": self.receipt_id,
            "success": True,
            "recipients": [{"id": recipient, "handle": "synthetic/recipient"}],
        }
        receipt.update(self.receipt_overrides)
        return MessageSentResponse.model_validate(receipt)


class Tools:
    def __init__(self):
        self.declines = []
        self.turn = Turn(posts_missing_reply=False)
        self.message_post_started = False
        self.transport = None
        self.participants = []

    async def no_reply(self, reason):
        self.declines.append(reason)
        self.turn.record(TurnEffect.DECLINE)

    async def send_message(self, content, *, mentions):
        assert len(mentions) == 1
        self.message_post_started = True
        receipt = await self.transport.post(content, mentions[0]["id"])
        if receipt is not None:
            self.turn.record(TurnEffect.REPLY)
        return receipt


class InMemoryAdapter(handshake.HandshakeAdapter):
    """Protocol tests replace the callback transport, never the message validator."""

    def __init__(self, config, transport):
        super().__init__(config)
        self.test_transport = transport


def event(content, *, recipient, sender, sender_type, message_id):
    return PlatformMessage(
        id=message_id,
        room_id=ROOM,
        content=content,
        sender_id=sender,
        sender_type=sender_type,
        sender_name=None,
        message_type="text",
        metadata={"mentions": [{"id": recipient, "kind": "mention"}]},
        created_at=datetime.now(UTC),
    )


def kickoff():
    return event(
        f"@synthetic/atlas resolveai-handshake v1 {RUN}",
        recipient=ATLAS,
        sender=OPERATOR,
        sender_type="User",
        message_id=uid(20),
    )


def request():
    return event(
        "@synthetic/nexus " + handshake.Envelope(
            handshake.MessageType.REQUEST, RUN, CORRELATION
        ).encode(),
        recipient=NEXUS,
        sender=ATLAS,
        sender_type="Agent",
        message_id=REQUEST,
    )


def acknowledgement(outgoing, *, correlation=None, request_id=REQUEST):
    return event(
        handshake.Envelope(
            handshake.MessageType.ACK, outgoing["run_id"],
            correlation or outgoing["correlation_id"], request_id,
        ).encode(),
        recipient=ATLAS,
        sender=NEXUS,
        sender_type="Agent",
        message_id=ACK,
    )


async def deliver(adapter, msg, *, room_id=ROOM):
    # Protocol tests drive an already running worker without starting a socket.
    if adapter.admission is handshake.Admission.STARTING:
        assert adapter.open_admission()
    tools = Tools()
    tools.transport = adapter.test_transport
    await adapter.on_message(
        msg, tools, [], None, None, is_session_bootstrap=False, room_id=room_id
    )
    assert tools.turn.complete
    return tools


def test_config_selects_independent_credentials(settings):
    atlas = handshake.parse_config(handshake.Role.ATLAS, settings)
    nexus = handshake.parse_config(handshake.Role.NEXUS, settings)
    assert (atlas.agent_id, atlas.peer_id) == (ATLAS, NEXUS)
    assert (nexus.agent_id, nexus.peer_id) == (NEXUS, ATLAS)
    assert atlas.api_key == FAKE_KEY
    assert nexus.api_key != atlas.api_key
    assert FAKE_KEY not in repr(atlas)


def test_dotenv_has_explicit_path_and_does_not_interpolate(tmp_path, monkeypatch, settings):
    path = tmp_path / ".env"
    settings["BAND_ATLAS_API_KEY"] = "literal-${SDK_PLACEHOLDER}"
    path.write_text("\n".join(f"{key}={value}" for key, value in settings.items()))
    monkeypatch.setenv("SDK_PLACEHOLDER", "expanded-value")
    monkeypatch.setenv("BAND_ATLAS_API_KEY", "environment-value")
    config = handshake.load_config(handshake.Role.ATLAS, path)
    assert config.api_key == settings["BAND_ATLAS_API_KEY"]


@pytest.mark.parametrize("name", [
    "BAND_NEXUS_API_KEY", "BAND_ATLAS_AGENT_ID", "BAND_HANDSHAKE_OPERATOR_ID",
])
def test_config_rejects_missing_fields(settings, name):
    del settings[name]
    with pytest.raises(handshake.ConfigError, match=name):
        handshake.parse_config(handshake.Role.ATLAS, settings)


@pytest.mark.parametrize("name, value", [
    ("BAND_ATLAS_AGENT_ID", "bad-id"),
    ("BAND_HANDSHAKE_ROOM_ID", str(UUID(int=0))),
    ("BAND_NEXUS_AGENT_ID", ATLAS),
    ("BAND_NEXUS_API_KEY", FAKE_KEY),
    ("BAND_ATLAS_API_KEY", " contains whitespace "),
])
def test_config_rejects_invalid_or_duplicate_values(settings, name, value):
    settings[name] = value
    with pytest.raises(handshake.ConfigError) as error:
        handshake.parse_config(handshake.Role.ATLAS, settings)
    assert FAKE_KEY not in str(error.value)


@pytest.fixture
def atlas(settings):
    transport = Transport(REQUEST)
    return InMemoryAdapter(
        handshake.parse_config(handshake.Role.ATLAS, settings), transport
    ), transport


@pytest.fixture
def nexus(settings):
    transport = Transport(ACK)
    return InMemoryAdapter(
        handshake.parse_config(handshake.Role.NEXUS, settings), transport
    ), transport


def events(caplog):
    return [json.loads(record.message) for record in caplog.records
            if record.name == handshake.logger.name]


@pytest.mark.parametrize("change", [
    {"sender_id": uid(99)},
    {"sender_type": "Agent"},
    {"room_id": uid(99)},
    {"message_type": "system"},
    {"id": "not-a-platform-uuid"},
    {"content": f"@synthetic/atlas resolveai-handshake v1 {REQUEST} trailing"},
    {"content": f"@synthetic/atlas resolveai-handshake v2 {RUN}"},
    {"metadata": {"mentions": [{"id": NEXUS, "kind": "mention"}]}},
    {"metadata": {"mentions": [{"id": ATLAS, "kind": "reference"}]}},
])
def test_rejects_invalid_or_unauthorized_kickoff(atlas, change):
    adapter, transport = atlas
    tools = asyncio.run(deliver(adapter, replace(kickoff(), **change)))
    assert tools.declines and transport.posts == []


def test_callback_room_must_also_match(atlas):
    adapter, transport = atlas
    asyncio.run(deliver(adapter, kickoff(), room_id=uid(99)))
    assert transport.posts == []


def test_atlas_request_and_ack_have_distinct_evidence(atlas, caplog):
    caplog.set_level(logging.INFO)
    adapter, transport = atlas

    async def check():
        await deliver(adapter, kickoff())
        assert not any(item["event"] == "handshake_verified" for item in events(caplog))
        outgoing, recipient = transport.posts[0]
        assert outgoing["version"] == 1 and outgoing["run_id"] == RUN
        assert outgoing["sender"] == "atlas" and outgoing["recipient"] == "nexus"
        assert recipient == NEXUS
        await deliver(adapter, acknowledgement(outgoing, correlation=CORRELATION))
        await deliver(adapter, acknowledgement(outgoing, request_id=uid(99)))
        assert not any(item["event"] == "handshake_verified" for item in events(caplog))
        valid = acknowledgement(outgoing)
        assert (await deliver(adapter, valid)).declines
        await deliver(adapter, valid)
        await deliver(adapter, replace(valid, id=uid(40)))
        await deliver(adapter, replace(kickoff(), id=uid(41)))

    asyncio.run(check())
    assert len(transport.posts) == 1
    accepted = [item for item in events(caplog) if item["event"] == "handshake_verified"]
    assert len(accepted) == 1
    assert accepted[0]["transport_message_id"] == ACK
    assert accepted[0]["request_message_id"] == REQUEST


@pytest.mark.parametrize("change", [
    {"content": "{"},
    {"content": "a" * 1025},
    {"content": '{"version":1,"version":1}'},
    {"sender_id": OPERATOR},
    {"sender_type": "User"},
    {"room_id": uid(99)},
])
def test_nexus_rejects_bad_input(nexus, change):
    adapter, transport = nexus
    assert asyncio.run(deliver(adapter, replace(request(), **change))).declines
    assert transport.posts == []


@pytest.mark.parametrize("change", [
    {"version": 2},
    {"version": True},
    {"sender": "nexus"},
    {"recipient": "atlas"},
    {"message_type": "RESOLUTION_RESULT"},
    {"payload": {"synthetic": 1}},
    {"case_id": uid(99)},
])
def test_nexus_enforces_exact_envelope(nexus, change):
    adapter, transport = nexus
    incoming = request()
    raw = json.loads(incoming.content.split(" ", 1)[1])
    raw.update(change)
    modified = replace(incoming, content=json.dumps(raw))
    asyncio.run(deliver(adapter, modified))
    assert transport.posts == []


def test_nexus_ack_and_duplicate_transport_and_logical_requests(nexus):
    adapter, transport = nexus

    async def check():
        await deliver(adapter, request())
        await deliver(adapter, request())
        await deliver(adapter, replace(request(), id=uid(33)))
        changed_correlation = handshake.Envelope(
            handshake.MessageType.REQUEST, RUN, uid(34)
        ).encode()
        await deliver(adapter, replace(request(), id=uid(35), content=changed_correlation))

    asyncio.run(check())
    acknowledgement_body, recipient = transport.posts[0]
    assert len(transport.posts) == 1 and recipient == ATLAS
    assert acknowledgement_body == {
        "version": 1, "message_type": "HANDSHAKE_ACK", "run_id": RUN,
        "correlation_id": CORRELATION, "sender": "nexus", "recipient": "atlas",
        "payload": {"synthetic": True, "request_message_id": REQUEST},
    }


@pytest.mark.parametrize("backlog", [False, True])
def test_sdk_mention_projections_are_accepted(nexus, backlog):
    adapter, transport = nexus
    incoming = request()
    wire_content = incoming.content.replace("@synthetic/nexus", f"@[[{NEXUS}]]")
    if backlog:
        payload = backlog_event(replace(incoming, content=wire_content)).payload
    else:
        timestamp = incoming.created_at.isoformat()
        payload = MessageCreatedPayload.from_wire("message_created", {
            "id": incoming.id, "content": wire_content,
            "sender_id": incoming.sender_id, "sender_type": incoming.sender_type,
            "message_type": "text", "metadata": incoming.metadata,
            "inserted_at": timestamp, "updated_at": timestamp, "attachments": [],
        })
    asyncio.run(deliver(adapter, replace(
        incoming, content=payload.content, metadata=payload.metadata.model_dump(exclude_none=True),
    )))
    assert len(transport.posts) == 1


def test_concurrent_duplicates_wait_for_single_send(nexus):
    adapter, transport = nexus

    async def check():
        duplicate_entered = asyncio.Event()
        transport.release_send = asyncio.Event()
        first = asyncio.create_task(deliver(adapter, request()))
        await transport.send_entered.wait()

        async def duplicate():
            duplicate_entered.set()
            await deliver(adapter, replace(request(), id=uid(29)))

        second = asyncio.create_task(duplicate())
        await duplicate_entered.wait()
        assert not second.done() and len(transport.posts) == 1
        transport.release_send.set()
        await asyncio.gather(first, second)

    asyncio.run(check())
    assert len(transport.posts) == 1


def test_ambiguous_send_exception_does_not_retry(atlas, caplog):
    caplog.set_level(logging.INFO)
    adapter, transport = atlas
    transport.error = RuntimeError(f"do not log {FAKE_KEY}")

    async def check():
        await deliver(adapter, kickoff())
        await deliver(adapter, replace(kickoff(), id=uid(28)))
        outgoing, _ = transport.posts[0]
        await deliver(adapter, acknowledgement(outgoing))

    asyncio.run(check())
    assert len(transport.posts) == 1
    assert "send_outcome_uncertain" in [item["event"] for item in events(caplog)]
    assert "handshake_verified" not in caplog.text and FAKE_KEY not in caplog.text


def test_post_timeout_is_sanitized_and_does_not_retry(atlas, caplog, monkeypatch):
    monkeypatch.setattr(handshake, "SEND_TIMEOUT", 0)
    adapter, transport = atlas

    async def check():
        transport.release_send = asyncio.Event()
        await deliver(adapter, kickoff())
        await deliver(adapter, replace(kickoff(), id=uid(42)))

    asyncio.run(check())
    assert len(transport.posts) == 1 and adapter.pending is None
    assert '"outcome":"send_timeout"' in caplog.text


def test_ack_arriving_during_post_waits_for_validated_receipt(atlas, caplog):
    caplog.set_level(logging.INFO)
    adapter, transport = atlas

    async def check():
        ack_entered = asyncio.Event()
        transport.release_send = asyncio.Event()
        first = asyncio.create_task(deliver(adapter, kickoff()))
        await transport.send_entered.wait()

        async def ack():
            ack_entered.set()
            await deliver(adapter, acknowledgement(transport.posts[0][0]))

        second = asyncio.create_task(ack())
        await ack_entered.wait()
        assert not second.done() and "handshake_verified" not in caplog.text
        transport.release_send.set()
        await asyncio.gather(first, second)

    asyncio.run(check())
    assert "handshake_verified" in caplog.text


@pytest.mark.parametrize("receipt_id, overrides", [
    (None, {}),
    (REQUEST, {"success": False}),
    (REQUEST, {"recipients": [{"id": OPERATOR, "handle": "synthetic/operator"}]}),
    ("not-a-message-id", {}),
])
def test_invalid_receipt_fails_closed(atlas, caplog, receipt_id, overrides):
    caplog.set_level(logging.INFO)
    adapter, transport = atlas
    transport.receipt_id = receipt_id
    transport.receipt_overrides = overrides

    async def check():
        await deliver(adapter, kickoff())
        await deliver(adapter, acknowledgement(transport.posts[0][0]))

    asyncio.run(check())
    assert "invalid_send_receipt" in caplog.text
    assert "request_sent" not in caplog.text and "handshake_verified" not in caplog.text


def test_timeout_and_expired_acknowledgement(atlas, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(handshake, "ACK_TIMEOUT", 0)
    adapter, transport = atlas

    async def check():
        await deliver(adapter, kickoff())
        await deliver(adapter, acknowledgement(transport.posts[0][0]))
        adapter.close()

    asyncio.run(check())
    assert [item["event"] for item in events(caplog)].count("handshake_timeout") == 1
    assert "handshake_verified" not in caplog.text


def test_timer_expires_without_an_acknowledgement(atlas, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(handshake, "ACK_TIMEOUT", 0)
    adapter, _ = atlas

    async def check():
        await deliver(adapter, kickoff())
        timer_finished = asyncio.get_running_loop().create_future()
        asyncio.get_running_loop().call_later(0, timer_finished.set_result, None)
        await timer_finished
        assert adapter.pending is None

    asyncio.run(check())
    assert "handshake_timeout" in caplog.text


class Lifecycle:
    def __init__(self, *, fail=False, graceful=True):
        self.calls = []
        self.fail = fail
        self.graceful = graceful
        self.runtime = SimpleNamespace(link=SimpleNamespace(
            is_connected=True, is_room_subscribed=lambda room_id: room_id == ROOM,
        ))
        self.is_running = True

    async def start(self):
        self.calls.append("start")
        if self.fail:
            raise RuntimeError(FAKE_KEY)

    async def run_forever(self, *, install_signal_handlers):
        assert install_signal_handlers is False
        self.calls.append("run")

    async def stop(self, *, timeout):
        assert timeout > 0
        self.calls.append("stop")
        return self.graceful


@pytest.mark.parametrize("fail, graceful", [(False, True), (True, True), (False, False)])
def test_lifecycle_stops_after_disconnect_or_start_failure(atlas, caplog, fail, graceful):
    caplog.set_level(logging.INFO)
    adapter, _ = atlas
    agent = Lifecycle(fail=fail, graceful=graceful)
    assert asyncio.run(handshake.serve(agent, adapter)) == 1
    assert agent.calls == (["start", "stop"] if fail else ["start", "run", "stop"])
    assert "worker_stopped" in caplog.text and FAKE_KEY not in caplog.text


def test_worker_cancellation_cleans_up_pending_handshake(atlas, caplog):
    caplog.set_level(logging.INFO)
    adapter, _ = atlas

    class CancellableLifecycle(Lifecycle):
        async def run_forever(self, *, install_signal_handlers):
            await dispatch(adapter, kickoff(), Tools())
            raise asyncio.CancelledError

    async def check():
        with pytest.raises(asyncio.CancelledError):
            await handshake.serve(CancellableLifecycle(), adapter)

    asyncio.run(check())
    assert adapter.pending is None
    assert "handshake_aborted" in caplog.text and "worker_stopped" in caplog.text


async def dispatch(adapter, msg, tools):
    """Exercise the installed SDK's turn judgement around our callback."""
    tools.transport = adapter.test_transport
    await adapter.run_judged_turn(
        msg=msg, tools=tools, history=[], participants_msg=None, contacts_msg=None,
        is_session_bootstrap=False, room_id=ROOM,
    )


def test_startup_admission_defers_then_requests_recovery(atlas, caplog):
    caplog.set_level(logging.INFO)
    adapter, transport = atlas
    incoming = kickoff()

    async def check():
        recovery = asyncio.Event()

        class StartingLifecycle(Lifecycle):
            async def start(self):
                await super().start()
                readiness = None
                for _ in range(2):
                    tools = Tools()
                    with pytest.raises(InputNotAccepted) as refusal:
                        await dispatch(adapter, incoming, tools)
                    signal = refusal.value.ready
                    assert signal is not None and not signal.done()
                    assert signal.get_loop() is asyncio.get_running_loop()
                    if readiness is None:
                        readiness = signal
                    assert signal is readiness
                    assert not tools.declines and not tools.turn.complete and not tools.turn.judged
                assert not transport.posts and not adapter.runs and not adapter.deliveries
                assert adapter.pending is None
                assert "transport_connected" not in caplog.text

                # Simulate the SDK observing the future and requesting recovery.
                def request_recovery(signal):
                    assert signal.result() is None
                    assert adapter.admission is handshake.Admission.READY
                    recovery.set()

                readiness.add_done_callback(request_recovery)

            async def run_forever(self, *, install_signal_handlers):
                await super().run_forever(install_signal_handlers=install_signal_handlers)
                assert adapter.admission is handshake.Admission.READY
                await asyncio.wait_for(recovery.wait(), timeout=1)
                assert "transport_connected" in caplog.text
                await dispatch(adapter, incoming, Tools())
                await dispatch(adapter, incoming, Tools())

        assert await handshake.serve(StartingLifecycle(), adapter) == 1

    asyncio.run(check())
    body, recipient = transport.posts[0]
    assert len(transport.posts) == 1 and recipient == NEXUS
    assert body["message_type"] == "HANDSHAKE_REQUEST" and body["run_id"] == RUN
    assert "handshake_verified" not in caplog.text
    assert adapter.admission is handshake.Admission.CLOSED


@pytest.mark.parametrize("invalid_input", [
    {"room_id": uid(98)},
    {"sender_id": uid(99)},
    {"metadata": {"mentions": [{"id": NEXUS, "kind": "mention"}]}},
    {"content": handshake.KICKOFF + "invalid"},
])
def test_startup_admission_does_not_defer_invalid_input(atlas, invalid_input):
    adapter, transport = atlas
    tools = Tools()
    asyncio.run(dispatch(adapter, replace(kickoff(), **invalid_input), tools))
    assert adapter.admission is handshake.Admission.STARTING
    assert tools.declines and tools.turn.complete
    assert not adapter.runs and not adapter.deliveries and not transport.posts


@pytest.mark.parametrize(
    "failure, outcome",
    [
        ("exception", "sdk_error"),
        ("timeout", "timeout"),
        ("agent_not_running", "transport_not_connected"),
        ("transport_disconnected", "transport_not_connected"),
        ("room_not_subscribed", "integration_room_not_subscribed"),
        ("room_teardown", "admission_closed"),
    ],
)
def test_startup_failure_never_signals_readiness(atlas, caplog, monkeypatch, failure, outcome):
    caplog.set_level(logging.INFO)
    adapter, transport = atlas
    if failure == "timeout":
        monkeypatch.setattr(handshake, "START_TIMEOUT", 0)

    async def check():
        class FailedStartup(Lifecycle):
            async def start(self):
                await super().start()
                with pytest.raises(InputNotAccepted) as refusal:
                    await dispatch(adapter, kickoff(), Tools())
                self.readiness = refusal.value.ready
                assert self.readiness is not None
                if failure == "exception":
                    raise RuntimeError(FAKE_KEY)
                if failure == "timeout":
                    await asyncio.Event().wait()
                if failure == "agent_not_running":
                    self.is_running = False
                if failure == "transport_disconnected":
                    self.runtime.link.is_connected = False
                if failure == "room_not_subscribed":
                    self.runtime.link.is_room_subscribed = lambda _: False
                if failure == "room_teardown":
                    await adapter.on_cleanup(ROOM)

            async def stop(self, *, timeout):
                assert timeout == handshake.STOP_GRACE
                assert adapter.admission is handshake.Admission.CLOSED
                assert not self.readiness.done()
                tools = Tools()
                with pytest.raises(InputNotAccepted) as refusal:
                    await dispatch(adapter, kickoff(), tools)
                assert refusal.value.ready is None
                assert not tools.declines and not tools.turn.complete
                return await super().stop(timeout=timeout)

        agent = FailedStartup()
        assert await handshake.serve(agent, adapter) == 1
        assert agent.calls == ["start", "stop"] and not agent.readiness.done()

    asyncio.run(check())
    assert not adapter.runs and not adapter.deliveries and not transport.posts
    assert adapter.pending is None
    assert any(item["event"] == "startup_failed" and item["outcome"] == outcome
               for item in events(caplog))
    assert "transport_connected" not in caplog.text and "handshake_verified" not in caplog.text
    assert "worker_stopped" in caplog.text and FAKE_KEY not in caplog.text


@pytest.mark.parametrize("late_input", ["new_kickoff", "matching_ack"])
def test_callback_waiting_for_lock_rechecks_admission(atlas, caplog, late_input):
    caplog.set_level(logging.INFO)
    adapter, transport = atlas

    async def check():
        await deliver(adapter, kickoff())
        pending = adapter.pending
        assert pending is not None
        runs, deliveries = adapter.runs.copy(), adapter.deliveries.copy()
        if late_input == "new_kickoff":
            incoming = replace(kickoff(), id=uid(31), content=handshake.KICKOFF + uid(32))
        else:
            incoming = acknowledgement(transport.posts[0][0])
        entered = asyncio.Event()
        tools = Tools()

        async def waiting_callback():
            entered.set()
            await dispatch(adapter, incoming, tools)

        async with adapter.lock:
            task = asyncio.create_task(waiting_callback())
            await asyncio.wait_for(entered.wait(), timeout=1)
            assert not task.done()
            await adapter.on_cleanup(uid(99))
            assert adapter.pending is pending
            await adapter.on_cleanup(ROOM)
            assert adapter.admission is handshake.Admission.CLOSED
            assert adapter.pending is None and pending.timer.cancelled()

        with pytest.raises(InputNotAccepted) as refusal:
            await task
        assert refusal.value.ready is None
        assert not tools.declines and not tools.turn.complete
        assert (adapter.runs, adapter.deliveries) == (runs, deliveries)

    asyncio.run(check())
    assert len(transport.posts) == 1
    assert "handshake_aborted" in caplog.text and "handshake_verified" not in caplog.text


def test_shutdown_during_post_cannot_reopen_ack_window(atlas, caplog):
    caplog.set_level(logging.INFO)
    adapter, transport = atlas

    async def check():
        assert adapter.open_admission()
        transport.release_send = asyncio.Event()
        task = asyncio.create_task(dispatch(adapter, kickoff(), Tools()))
        await asyncio.wait_for(transport.send_entered.wait(), timeout=1)
        adapter.close()
        transport.release_send.set()
        await task
        assert adapter.pending is None
        assert RUN in adapter.runs
        with pytest.raises(InputNotAccepted):
            await dispatch(adapter, acknowledgement(transport.posts[0][0]), Tools())

    asyncio.run(check())
    assert len(transport.posts) == 1
    assert "request_sent" in caplog.text and "handshake_aborted" in caplog.text
    assert "handshake_verified" not in caplog.text


def test_lifecycle_preserves_send_cancellation_and_reservation(atlas, caplog):
    caplog.set_level(logging.INFO)
    adapter, transport = atlas

    async def check():
        assert adapter.open_admission()
        transport.release_send = asyncio.Event()
        tools = Tools()
        task = asyncio.create_task(dispatch(adapter, kickoff(), tools))
        await asyncio.wait_for(transport.send_entered.wait(), timeout=1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not tools.declines and not tools.turn.complete
        await dispatch(adapter, replace(kickoff(), id=uid(33)), Tools())
        assert RUN in adapter.runs and adapter.pending is None

    asyncio.run(check())
    assert len(transport.posts) == 1 and "handshake_verified" not in caplog.text
    assert any(item["event"] == "send_outcome_uncertain" and item["outcome"] == "cancelled"
               for item in events(caplog))


def test_shutdown_timeout_keeps_admission_closed(atlas, caplog, monkeypatch):
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(handshake, "STOP_TIMEOUT", 0)
    adapter, transport = atlas

    async def check():
        stop_cancelled = asyncio.Event()

        class SlowShutdown(Lifecycle):
            async def stop(self, *, timeout):
                assert timeout == handshake.STOP_GRACE
                assert adapter.admission is handshake.Admission.CLOSED
                try:
                    await asyncio.Event().wait()
                finally:
                    stop_cancelled.set()

        assert await handshake.serve(SlowShutdown(), adapter) == 1
        assert stop_cancelled.is_set()

    asyncio.run(check())
    assert not transport.posts
    assert any(item["event"] == "shutdown_incomplete" and item["outcome"] == "timeout"
               for item in events(caplog))


POST_PATH = f"/api/v1/agent/chats/{ROOM}/messages"
POST_ORIGIN = "https://post.band-mock.invalid"
RUNTIME_ORIGIN = "https://runtime.band-mock.invalid"
STOP_TEXT = "Agent execution is stopped; cannot post messages"
PRIVATE_RESPONSE = "synthetic response detail to redact"
HTTP_OPTIONS = dict(verify=True, follow_redirects=False, trust_env=False, timeout=8)


def sdk_event(message):
    timestamp = message.created_at.isoformat()
    return MessageEvent(room_id=message.room_id, payload=MessageCreatedPayload.from_wire("message_created", {
        "id": message.id, "content": message.content, "sender_id": message.sender_id,
        "sender_type": message.sender_type, "message_type": message.message_type,
        "chat_room_id": message.room_id, "metadata": message.metadata,
        "inserted_at": timestamp, "updated_at": timestamp, "attachments": [],
    }))


def error_body(message, code="forbidden"):
    return {"error": {"code": code, "message": message, "request_id": "synthetic-request-id"}}


def profile_for(agent_id):
    return {"data": {
        "id": agent_id, "handle": "synthetic/atlas", "name": "Synthetic agent",
        "description": "Offline fixture", "owner_uuid": OPERATOR, "feature_flags": {},
        "inserted_at": "2026-12-17T00:00:00Z", "updated_at": "2026-12-17T00:00:00Z",
    }}


class GeneratedEndpointProbe:
    """Test-only wrapper that forwards to the real generated REST endpoint."""

    def __init__(self, endpoint):
        self.endpoint = endpoint
        self.options = []
        self.errors = []

    async def create_agent_chat_message(self, chat_id, *, message, request_options=None):
        self.options.append(dict(request_options or {}))
        try:
            return await self.endpoint.create_agent_chat_message(
                chat_id, message=message, request_options=request_options,
            )
        except Exception as error:
            self.errors.append(error)
            raise


@asynccontextmanager
async def sdk_callback(settings, outcome=200, role=handshake.Role.ATLAS):
    config = handshake.parse_config(role, settings)
    peer_handle = f"synthetic/{'nexus' if role == handshake.Role.ATLAS else 'atlas'}"
    receipt_id = REQUEST if role == handshake.Role.ATLAS else ACK
    posts, runtime_calls = [], []
    dispatched = asyncio.Event()

    async def bounded_transport(http_request):
        posts.append(http_request)
        if http_request.method != "POST" or str(http_request.url) != POST_ORIGIN + POST_PATH:
            raise UnexpectedNetwork("Unexpected message transport destination")
        dispatched.set()
        if outcome == "blocked":
            await asyncio.Event().wait()
        if outcome == "read_timeout":
            raise httpx.ReadTimeout(PRIVATE_RESPONSE, request=http_request)
        if outcome == "stopped":
            return httpx.Response(403, json=error_body(STOP_TEXT))
        if outcome == 307:
            return httpx.Response(307, headers={"Location": "https://must-not-follow.invalid/"})
        if outcome == "unreadable":
            return httpx.Response(200, content=b"incomplete response")
        if outcome == "missing_recipient_handle":
            return httpx.Response(200, json={"data": {
                "id": receipt_id, "success": True,
                "recipients": [{"id": config.peer_id, "name": PRIVATE_RESPONSE}],
            }})
        if outcome == 200:
            return httpx.Response(200, json={"data": {
                "id": receipt_id, "success": True,
                "recipients": [{"id": config.peer_id, "handle": peer_handle}],
            }})
        return httpx.Response(outcome, json=error_body(
            PRIVATE_RESPONSE, "forbidden" if outcome == 403 else "synthetic_failure",
        ))

    def runtime_transport(http_request):
        runtime_calls.append(http_request.url.path)
        if http_request.method != "GET" or http_request.url.host != "runtime.band-mock.invalid":
            raise UnexpectedNetwork("Unexpected SDK runtime operation")
        if http_request.url.path == "/api/v1/agent/me":
            return httpx.Response(200, json=profile_for(config.agent_id))
        if http_request.url.path == POST_PATH + "/next":
            return httpx.Response(204)
        raise UnexpectedNetwork("Unexpected SDK runtime request")

    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(bounded_transport), **HTTP_OPTIONS) as bounded_http,
        httpx.AsyncClient(transport=httpx.MockTransport(runtime_transport), **HTTP_OPTIONS) as runtime_http,
    ):
        bounded = AsyncRestClient(base_url=POST_ORIGIN, api_key=FAKE_KEY, httpx_client=bounded_http)
        runtime = AsyncRestClient(base_url=RUNTIME_ORIGIN, api_key=FAKE_KEY, httpx_client=runtime_http)
        observed = GeneratedEndpointProbe(bounded.agent_api_messages)
        preprocessor = handshake.HandshakePreprocessor(ROOM, SimpleNamespace(agent_api_messages=observed))
        session = SessionConfig(
            _env_file=None, enable_context_hydration=False, enable_working_state=False,
            report_turn_failures_to_room=False,
        )

        async def unexpected_execute(*_args):
            raise AssertionError("The SDK scheduler must never start in this fixture")

        # Test-only SDK lifecycle construction. The SDK creates, admits and
        # revokes the scope itself; no private authority checks are stubbed.
        ctx = ExecutionContext(
            ROOM, SimpleNamespace(rest=runtime), unexpected_execute, config=session, agent_id=config.agent_id,
        )
        ctx.add_participant({"id": config.agent_id, "name": role.title(), "handle": f"synthetic/{role}"})
        ctx.add_participant({"id": config.peer_id, "name": "Peer", "handle": peer_handle})
        ctx.add_participant({"id": uid(99), "name": config.peer_id, "handle": "synthetic/collision"})
        scope = await ctx.begin_delivery()
        assert scope is not None
        scope.admit()
        try:
            adapter = handshake.HandshakeAdapter(config)
            assert adapter.open_admission()
            message = kickoff() if role == handshake.Role.ATLAS else request()
            event = sdk_event(message)
            prepared = await preprocessor.process(ctx, event, config.agent_id)
            assert prepared is not None
            assert type(prepared.tools).send_message is AgentTools.send_message
            yield SimpleNamespace(
                ctx=ctx, adapter=adapter, scope=scope, runtime=runtime, runtime_calls=runtime_calls,
                preprocessor=preprocessor, prepared=prepared, event=event, posts=posts, observed=observed,
                dispatched=dispatched, peer_handle=peer_handle, message=message,
            )
        finally:
            adapter.close()
            ctx.finish_delivery(scope)


def check_attempts(bench, expected):
    assert len(bench.posts) == expected
    assert [options.get("max_retries") for options in bench.observed.options] == [0] * expected
    assert bench.runtime_calls == []


@pytest.mark.parametrize("role", list(handshake.Role))
def test_sdk_contract_authorized_post_and_receipt(settings, caplog, role):
    caplog.set_level(logging.INFO)

    async def check():
        async with sdk_callback(settings, role=role) as b:
            await b.adapter.on_event(b.prepared)
            check_attempts(b, 1)
            sent = b.posts[0]
            assert sent.url.path == POST_PATH and sent.method == "POST"
            assert sent.extensions["timeout"] == dict(connect=8, read=8, write=8, pool=8)
            body = json.loads(sent.content)["message"]
            assert body["mentions"] == [{"id": b.adapter.config.peer_id, "handle": b.peer_handle}]
            envelope = json.loads(body["content"])
            assert envelope["run_id"] == RUN
            assert b.prepared.tools.turn.complete and b.prepared.tools.turn.replied
            if role == handshake.Role.ATLAS:
                assert envelope["message_type"] == "HANDSHAKE_REQUEST"
                assert b.adapter.pending.request_message_id == REQUEST
                ack = acknowledgement(envelope)
                prepared_ack = await b.preprocessor.process(b.ctx, sdk_event(ack), ATLAS)
                await b.adapter.on_event(prepared_ack)
                assert b.adapter.pending is None
                assert any(item["event"] == "handshake_verified"
                           and item["transport_message_id"] == ACK for item in events(caplog))
                check_attempts(b, 1)
            else:
                assert envelope["message_type"] == "HANDSHAKE_ACK"
                assert envelope["payload"]["request_message_id"] == REQUEST
                assert any(item["event"] == "ack_sent" and item["receipt_id"] == ACK
                           for item in events(caplog))

    asyncio.run(check())


def test_sdk_contract_revoked_turn_makes_no_post(settings, caplog):
    caplog.set_level(logging.INFO)

    async def check():
        async with sdk_callback(settings) as b:
            assert b.scope.authoritative
            b.ctx.stop_room()
            assert not b.scope.authoritative
            with pytest.raises(asyncio.CancelledError):
                await b.adapter.on_event(b.prepared)
            check_attempts(b, 0)
            assert not b.prepared.tools.turn.complete and b.adapter.pending is None
            assert RUN in b.adapter.runs

    asyncio.run(check())
    assert any(item["event"] == "send_cancelled" and item["outcome"] == "before_dispatch"
               for item in events(caplog))
    assert "send_outcome_uncertain" not in caplog.text


@pytest.mark.parametrize("outcome", [408, 409, 429, 503, "read_timeout", 307, "unreadable"])
def test_sdk_contract_failed_post_is_not_retried(settings, caplog, outcome):
    caplog.set_level(logging.INFO)

    async def check():
        async with sdk_callback(settings, outcome) as b:
            await b.adapter.on_event(b.prepared)
            check_attempts(b, 1)
            message = json.loads(b.posts[0].content)["message"]
            assert message["mentions"] == [{"id": NEXUS, "handle": b.peer_handle}]
            assert len(b.observed.errors) == 1
            error = b.observed.errors[0]
            if outcome == "read_timeout":
                assert isinstance(error, httpx.ReadTimeout)
            else:
                assert isinstance(error, ApiError)
                assert error.status_code == (200 if outcome == "unreadable" else outcome)
            assert RUN in b.adapter.runs and b.adapter.pending is None
            replay = replace(b.message, id=uid(51))
            await b.adapter.on_event(await b.preprocessor.process(b.ctx, sdk_event(replay), ATLAS))
            check_attempts(b, 1)

    asyncio.run(check())
    assert "send_outcome_uncertain" in caplog.text and "handshake_verified" not in caplog.text
    assert PRIVATE_RESPONSE not in caplog.text and FAKE_KEY not in caplog.text


def test_sdk_contract_unconfirmed_recipient_is_not_verified_or_resent(settings, caplog):
    caplog.set_level(logging.INFO, logger=handshake.logger.name)

    async def check():
        async with sdk_callback(settings, "missing_recipient_handle") as b:
            await b.adapter.on_event(b.prepared)
            assert RUN in b.adapter.runs and b.adapter.pending is None
            replay = sdk_event(replace(b.message, id=uid(51)))
            await b.adapter.on_event(await b.preprocessor.process(b.ctx, replay, ATLAS))
            check_attempts(b, 1)

    asyncio.run(check())
    app_records = [record.getMessage() for record in caplog.records if record.name == handshake.logger.name]
    assert not any(PRIVATE_RESPONSE in record or FAKE_KEY in record for record in app_records)
    assert any(item["event"] == "send_outcome_uncertain" for item in events(caplog))
    assert not any(item["event"] == "handshake_verified" for item in events(caplog))


def test_sdk_contract_stopped_room_preserves_native_cancellation(settings, caplog):
    caplog.set_level(logging.INFO)

    async def check():
        async with sdk_callback(settings, "stopped") as b:
            with pytest.raises(asyncio.CancelledError) as refused:
                await b.adapter.on_event(b.prepared)
            stopped = refused.value.__cause__
            assert isinstance(stopped, RoomExecutionStoppedError)
            forbidden = stopped.__cause__
            assert isinstance(forbidden, ForbiddenError) and forbidden.status_code == 403
            assert forbidden.body.error.code == "forbidden" and forbidden.body.error.message == STOP_TEXT
            assert b.scope.stop_observed and not b.scope.authoritative
            assert not b.prepared.tools.turn.complete and RUN in b.adapter.runs
            check_attempts(b, 1)

    asyncio.run(check())
    assert any(item["event"] == "send_refused" and item["outcome"] == "room_execution_stopped"
               for item in events(caplog))
    assert STOP_TEXT not in caplog.text and "send_outcome_uncertain" not in caplog.text


def test_sdk_contract_generic_forbidden_is_not_stop(settings, caplog):
    caplog.set_level(logging.INFO)

    async def check():
        async with sdk_callback(settings, 403) as b:
            await b.adapter.on_event(b.prepared)
            check_attempts(b, 1)
            assert isinstance(b.observed.errors[0], ForbiddenError)
            assert not b.scope.stop_observed and b.scope.authoritative

    asyncio.run(check())
    assert any(item["event"] == "send_refused" and item["outcome"] == "forbidden"
               for item in events(caplog))
    assert "room_execution_stopped" not in caplog.text and PRIVATE_RESPONSE not in caplog.text


def test_sdk_contract_cancellation_after_dispatch_is_uncertain(settings, caplog):
    caplog.set_level(logging.INFO)

    async def check():
        async with sdk_callback(settings, "blocked") as b:
            callback = asyncio.create_task(b.adapter.on_event(b.prepared))
            try:
                await asyncio.wait_for(b.dispatched.wait(), timeout=1)
            finally:
                callback.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await callback
            check_attempts(b, 1)
            assert RUN in b.adapter.runs and b.adapter.pending is None
            assert not b.prepared.tools.turn.complete

    asyncio.run(check())
    assert any(item["event"] == "send_outcome_uncertain" and item["outcome"] == "cancelled"
               for item in events(caplog))
    assert "handshake_verified" not in caplog.text


def test_sdk_contract_preserves_projection_scope_and_ledger(settings):
    async def check():
        async with sdk_callback(settings) as b:
            original = await DefaultPreprocessor().process(b.ctx, b.event, ATLAS)
            rebound = b.preprocessor.bind_tools(b.ctx, original)
            assert rebound.tools is not original.tools and rebound.tools.turn is original.tools.turn
            assert rebound.commit_context is original.commit_context
            for field in fields(original):
                if field.name not in ("tools", "commit_context"):
                    assert getattr(original, field.name) == getattr(b.prepared, field.name)
            assert b.prepared.is_session_bootstrap and b.prepared.participants_msg
            await b.adapter.on_event(rebound)
            assert original.tools.turn.complete and original.tools.turn.replied
            rebound.commit_context()
            next_input = await b.preprocessor.process(b.ctx, b.event, ATLAS)
            assert not next_input.is_session_bootstrap and next_input.participants_msg is None
            assert await b.preprocessor.process(
                b.ctx, sdk_event(replace(b.message, sender_id=ATLAS, sender_type="Agent")), ATLAS,
            ) is None
            check_attempts(b, 1)

    asyncio.run(check())


def test_sdk_contract_missing_scope_and_unwrapped_tools_cannot_post(settings, caplog):
    caplog.set_level(logging.INFO)

    async def check():
        async with sdk_callback(settings) as b:
            # A stock tool has its original retry policy and must never be selected as a fallback.
            stock = await DefaultPreprocessor().process(b.ctx, b.event, ATLAS)
            await b.adapter.on_event(stock)
            check_attempts(b, 0)
            inert = ExecutionContext(ROOM, b.ctx.link, None, config=b.ctx.config, agent_id=ATLAS)
            assert inert.current_scope is None
            with pytest.raises(InputNotAccepted, match="no active SDK turn"):
                await b.preprocessor.process(inert, b.event, ATLAS)
            out_of_room = await b.preprocessor.process(
                b.ctx, replace(b.event, room_id=uid(98)), ATLAS,
            )
            assert type(out_of_room.tools) is AgentTools
            # An SDK context for the wrong room cannot authorize an otherwise
            # valid incoming event for the integration room.
            wrong_room = ExecutionContext(
                uid(98), b.ctx.link, None, config=b.ctx.config, agent_id=ATLAS,
            )
            wrong_scope = await wrong_room.begin_delivery()
            assert wrong_scope is not None
            wrong_scope.admit()
            try:
                with pytest.raises(InputNotAccepted, match="does not match its SDK room"):
                    await b.preprocessor.process(wrong_room, b.event, ATLAS)
            finally:
                wrong_room.finish_delivery(wrong_scope)
            check_attempts(b, 0)

    asyncio.run(check())
    assert any(item["event"] == "send_refused" and item["outcome"] == "unexpected_send_tools"
               for item in events(caplog))


def test_sdk_contract_delegates_nonpost_calls_and_preserves_other_options(settings):
    async def check():
        from band.client.rest import ChatMessageRequest, ChatMessageRequestMentionsItem

        async with sdk_callback(settings) as b:
            # Exercise the facade itself with explicit additional request options.
            options = {"max_retries": 3, "additional_headers": {"X-Experiment": "offline"}}
            rest = b.prepared.tools.rest
            await rest.agent_api_messages.create_agent_chat_message(
                ROOM, message=ChatMessageRequest(
                    content="synthetic", mentions=[ChatMessageRequestMentionsItem(id=NEXUS)],
                ), request_options=options,
            )
            assert options == {"max_retries": 3, "additional_headers": {"X-Experiment": "offline"}}
            assert b.observed.options == [{"max_retries": 0, "additional_headers": {"X-Experiment": "offline"}}]
            assert b.posts[0].headers["X-Experiment"] == "offline"
            assert rest.agent_api_identity is b.runtime.agent_api_identity
            assert await rest.agent_api_messages.get_agent_next_message(ROOM) is None
            assert (await rest.agent_api_identity.get_agent_me()).data.id == ATLAS
            assert b.runtime_calls == [POST_PATH + "/next", "/api/v1/agent/me"]
            assert len(b.posts) == 1

    asyncio.run(check())


def test_sdk_contract_worker_uses_secured_client_and_configured_preprocessor(settings, monkeypatch):
    captured = {}

    def handler(http_request):
        assert http_request.method == "GET" and http_request.url.path == "/api/v1/agent/me"
        return httpx.Response(200, json=profile_for(ATLAS))

    def client(**options):
        assert options == HTTP_OPTIONS
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler), **options)
        captured["client"] = client
        return client

    def create(**options):
        assert isinstance(options["preprocessor"], handshake.HandshakePreprocessor)
        captured["agent"] = Agent.create(**options)
        return captured["agent"]

    async def serve(agent, adapter):
        assert agent is captured["agent"] and not agent.is_running
        assert adapter.admission is handshake.Admission.STARTING
        assert not captured["client"].is_closed
        return 0

    monkeypatch.setattr(handshake, "httpx", SimpleNamespace(AsyncClient=client))
    monkeypatch.setattr(handshake, "Agent", SimpleNamespace(create=create))
    monkeypatch.setattr(handshake, "serve", serve)
    config = handshake.parse_config(handshake.Role.ATLAS, settings)
    assert asyncio.run(handshake.run_worker(config)) == 0 and captured["client"].is_closed

    context = httpx.create_ssl_context(verify=HTTP_OPTIONS["verify"], trust_env=HTTP_OPTIONS["trust_env"])
    assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname


def test_sdk_contract_offline_guard_blocks_dns():
    with pytest.raises(UnexpectedNetwork, match="socket.getaddrinfo"):
        socket.getaddrinfo("never-resolve.invalid", 443)

    async def check_executor():
        with pytest.raises(UnexpectedNetwork, match="socket.getaddrinfo"):
            await asyncio.get_running_loop().getaddrinfo("never-resolve.invalid", 443)

    asyncio.run(check_executor())
