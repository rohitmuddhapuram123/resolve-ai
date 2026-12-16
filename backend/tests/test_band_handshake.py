"""Offline tests. The real adapter receives synthetic events and uses fake transport."""

import asyncio
import json
import logging
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import UUID

import httpx
import pytest
from band.client.rest import AsyncRestClient, MessageSentResponse
from band.client.streaming import MessageCreatedPayload
from band.core import PlatformMessage
from band.core.exceptions import InputNotAccepted
from band.core.turn import Turn
from band.runtime.originals import backlog_event

from backend import band_handshake as handshake


def uid(number):
    return str(UUID(int=number, version=4))


ATLAS, NEXUS, ROOM, OPERATOR, RUN, CORRELATION, REQUEST, ACK = map(uid, range(1, 9))
FAKE_KEY = "atlas-synthetic-credential-for-a-test"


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

    async def no_reply(self, reason):
        self.declines.append(reason)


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
    return handshake.HandshakeAdapter(
        handshake.parse_config(handshake.Role.ATLAS, settings), transport.post
    ), transport


@pytest.fixture
def nexus(settings):
    transport = Transport(ACK)
    return handshake.HandshakeAdapter(
        handshake.parse_config(handshake.Role.NEXUS, settings), transport.post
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


def test_sdk_send_posts_once_with_explicit_recipient():
    async def check():
        requests = []

        def fail(http_request):
            requests.append(http_request)
            return httpx.Response(503, json={"error": "synthetic"})

        async with httpx.AsyncClient(transport=httpx.MockTransport(fail)) as http:
            rest = AsyncRestClient(base_url=handshake.REST_URL, api_key=FAKE_KEY, httpx_client=http)
            with pytest.raises(Exception) as error:
                await handshake.post_once(rest, ROOM, request().content.split(" ", 1)[1], NEXUS)

        assert error.value.status_code == 503
        assert len(requests) == 1
        sent = requests[0]
        assert sent.method == "POST" and sent.url.path == f"/api/v1/agent/chats/{ROOM}/messages"
        body = json.loads(sent.content)["message"]
        assert body["mentions"] == [{"id": NEXUS, "kind": "mention"}]

    asyncio.run(check())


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
