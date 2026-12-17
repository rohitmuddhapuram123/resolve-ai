"""Local-only integration tests. Use a fresh database in a private cluster or the isolated Docker container."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from uuid import UUID, uuid4

from backend.notifications.service import Verification, claim_followup, finish_unresolved, handle_followup
from backend.scheduler import worker
from backend.scheduler.commitments import configured_rpc, poll

ROOT = Path(__file__).resolve().parents[2]


def sample_envelope():
    return {
        "message_type": "FOLLOWUP_DUE", "case_id": str(uuid4()), "correlation_id": str(uuid4()),
        "sender": "dispatcher", "recipient": "sentinel",
        "payload": {"commitment_id": str(uuid4()), "scheduled_for": "2026-12-17T12:34:00Z"},
    }


class AdapterTests(unittest.TestCase):
    def test_requires_explicit_start(self):
        with patch("sys.argv", ["scheduler"]), patch.object(worker, "configured_rpc") as rpc:
            with patch("sys.stderr"), self.assertRaises(SystemExit):
                worker.main()
            rpc.assert_not_called()

    def test_missing_config_and_insecure_url(self):
        for url in ("", "http://example.supabase.co", "https://example.supabase.co.invalid"):
            with patch.dict(os.environ, {"SUPABASE_URL": url, "SUPABASE_SERVICE_ROLE_KEY": "test"}, clear=True):
                with self.assertRaises(RuntimeError):
                    configured_rpc()

    def test_rpc_transport_offline(self):
        # Stub HTTPS itself. Never resolve a domain or send credentials.
        config = {"SUPABASE_URL": "https://fixture.supabase.co", "SUPABASE_SERVICE_ROLE_KEY": "test"}
        with patch.dict(os.environ, config, clear=True), patch(
            "backend.scheduler.commitments.http.client.HTTPSConnection"
        ) as connect:
            rpc = configured_rpc()
            connection = connect.return_value
            response = connection.getresponse.return_value
            response.status = 200
            response.read.return_value = b"null"
            self.assertEqual(poll(rpc), 0)
            self.assertTrue(connect.call_args.kwargs["context"].check_hostname)
            self.assertEqual(connection.request.call_args.args[:2],
                             ("POST", "/rest/v1/rpc/reserve_followup"))
            for code in (302, 401, 403, 404, 503):
                response.status = code
                with self.assertRaisesRegex(RuntimeError, "RPC unavailable"):
                    poll(rpc)
            self.assertEqual(connection.close.call_count, 6)

    def test_scheduler_recovers_and_redacts_errors(self):
        # One failed and one empty tick. No network, worker process, or real wait.
        with patch("sys.argv", ["scheduler", "--run"]), patch.object(worker, "configured_rpc") as rpc, \
                patch.object(worker.time, "monotonic", side_effect=[0, 1, 10, 10]), \
                patch.object(worker.time, "sleep", side_effect=[None, KeyboardInterrupt]) as sleep:
            rpc.return_value.side_effect = [RuntimeError("test-sensitive-value"), None]
            with self.assertLogs(level="ERROR") as logs, self.assertRaises(KeyboardInterrupt):
                worker.main()
            self.assertNotIn("test-sensitive-value", str(logs.output))
            self.assertEqual([c.args[0] for c in sleep.call_args_list], [9, 10])

    def test_no_result_no_notification(self):
        for outcome in (None, "unresolved", Verification.UNAVAILABLE, Verification.VERIFIED):
            result = handle_followup(sample_envelope(), verify=lambda *_: outcome,
                                     rpc=lambda name, _: str(uuid4()) if name == "begin_followup"
                                     else self.fail("unexpected notification"))
            self.assertIn(result, {"unavailable", "defer_to_sentinel"})

    def test_reject_unconfirmed_fields_before_rpc(self):
        clean = sample_envelope()
        for extra in ({"attempt_id": "private"}, {"followup_token": "private"}, {"event_key": "private"}):
            for bad in (clean | extra, clean | {"payload": clean["payload"] | extra}):
                with self.assertRaises(ValueError):
                    claim_followup(bad, rpc=lambda *_: self.fail("unexpected RPC"))
        for bad in ({"sender": "atlas"}, {"recipient": "Sentinel"}, {"correlation_id": "bad"},
                    {"payload": clean["payload"] | {"scheduled_for": "2026-01-01T00:00:00"}}):
            with self.assertRaises(ValueError):
                claim_followup(clean | bad, rpc=lambda *_: self.fail("unexpected RPC"))

    def test_poll_bounded(self):
        self.assertEqual(poll(lambda *_: str(uuid4())), 10)
        self.assertEqual(poll(lambda *_: None), 0)
        with self.assertRaises(ValueError):
            poll(lambda *_: "invalid")


class FollowupTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.env = {k: v for k, v in os.environ.items() if not k.startswith("PG")}
        cls.env.update(LC_ALL="C", TZ="UTC")
        cls.docker = os.environ.get("RESOLVEAI_SCHEDULER_TEST_DOCKER") == "1"
        if cls.docker:
            cls.sock = cls.run_cmd("mktemp", "-d", "/tmp/resolveai-scheduler.XXXXXXXX")
            cls.addClassCleanup(cls.run_cmd, "rm", "-r", "--", cls.sock)
        else:
            if os.name == "nt" or not all(shutil.which(tool) for tool in ("initdb", "pg_ctl", "psql")):
                raise unittest.SkipTest("Use RESOLVEAI_SCHEDULER_TEST_DOCKER=1 with the isolated PostgreSQL container")
            tmp = tempfile.TemporaryDirectory(prefix="rai-")
            cls.addClassCleanup(tmp.cleanup)
            cls.sock = tmp.name
        cls.data = f"{cls.sock}/db"
        cls.run_cmd("initdb", "-D", cls.data, "-U", "test_owner", "--no-locale",
                    "-E", "UTF8", "--auth-local=trust", "--auth-host=reject")
        cls.start_db()
        cls.addClassCleanup(cls.stop_db)
        cls.sql("CREATE ROLE anon; CREATE ROLE authenticated; CREATE ROLE service_role BYPASSRLS;")
        cls.sql((ROOT / "database/schema.sql").read_text(encoding="utf-8"))
        cls.sql("GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO service_role")
        for name in ("001_security_hardening", "002_commitment_claiming"):
            cls.sql((ROOT / f"database/migrations/{name}.sql").read_text())

    @classmethod
    def run_cmd(cls, *args, statement=None):
        if cls.docker:
            args = ("docker", "exec", "-i", "-u", "postgres", "resolveai-pg17-test", *args)
        result = subprocess.run(args, input=statement, text=True, capture_output=True,
                                env=cls.env, timeout=30)
        if result.returncode:
            raise RuntimeError(result.stderr)
        return result.stdout.strip()

    @classmethod
    def start_db(cls):
        cls.run_cmd("pg_ctl", "-D", cls.data, "-l", cls.sock + "/log", "-o",
                    f"-k {cls.sock} -c listen_addresses='' -c unix_socket_permissions=0700",
                    "-w", "start")

    @classmethod
    def stop_db(cls):
        cls.run_cmd("pg_ctl", "-D", cls.data, "-m", "fast", "-w", "stop")

    @classmethod
    def sql(cls, statement):
        return cls.run_cmd("psql", "-X", "-qAt", "-v", "ON_ERROR_STOP=1", "-h",
                           cls.sock, "-U", "test_owner", "-d", "postgres", "-w",
                           statement=statement)

    def setUp(self):
        self.customer, self.case, self.job, self.order = uuid4(), uuid4(), uuid4(), uuid4()
        self.sql(f"""
            INSERT INTO customers(id,name,email)
            VALUES ('{self.customer}', 'Test fixture', '{self.customer}@example.com');
            INSERT INTO orders(id,customer_id,product_name,amount,status)
            VALUES ('{self.order}','{self.customer}','Fixture',10,'shipped');
            INSERT INTO shipments(order_id,status) VALUES ('{self.order}','in_transit');
            INSERT INTO cases(id,customer_id,issue_type,status,order_id)
            VALUES ('{self.case}','{self.customer}','delayed_delivery','awaiting_verification','{self.order}');
            INSERT INTO commitments(id,case_id,promised_action,responsible_party,due_at,next_check_at)
            VALUES ('{self.job}','{self.case}','Check','Sentinel',now()-interval '1 minute',now());
        """)

    def tearDown(self):
        self.sql(f"UPDATE commitments SET next_check_at='infinity' WHERE id='{self.job}'")

    def job_sql(self, change):
        self.sql(f"UPDATE commitments SET {change} WHERE id='{self.job}'")

    def read(self, columns):
        return self.sql(f"SELECT {columns} FROM commitments WHERE id='{self.job}'")

    def notices(self):
        return self.sql(f"SELECT count(*) FROM notifications WHERE case_id='{self.case}'")

    def reserve(self):
        return self.sql("SET ROLE service_role; SELECT public.reserve_followup()")

    def envelope(self, event):
        return json.loads(self.sql(f"SELECT payload FROM business_events WHERE id='{event}'"))

    def rpc(self, name, args):
        # Isolated PostgreSQL transport, no PostgREST or BAND traffic.
        params = {
            "begin_followup": ("p_commitment_id", "p_case_id", "p_correlation_id", "p_scheduled_for"),
            "record_unresolved_followup": ("p_event", "p_token"),
        }[name]
        values = ", ".join("'" + args[k].replace("'", "''") + "'" for k in params)
        return self.sql(f"SET ROLE service_role; SELECT public.{name}({values})") or None

    def apply(self, event, verify=lambda *_: Verification.UNRESOLVED):
        return handle_followup(self.envelope(event), verify=verify, rpc=self.rpc)

    def test_deadline_and_eligibility(self):
        self.job_sql("next_check_at=now()+interval '1 hour'")
        self.assertEqual(self.reserve(), "")
        self.job_sql("next_check_at=now(), due_at=now()+interval '1 hour'")
        e = self.reserve()
        self.assertEqual(self.apply(e), "scheduled")
        self.assertEqual(self.read("reminder_count, next_check_at=due_at"), "0|t")
        self.assertEqual(self.notices(), "0")

    def test_concurrent_claim_and_notification(self):
        with ThreadPoolExecutor(6) as workers:
            claims = list(filter(None, workers.map(lambda _: self.reserve(), range(6))))
            self.assertEqual(len(claims), 1)
            e = claims[0]
            results = list(workers.map(lambda _: self.apply(e), range(6)))
        self.assertEqual(results.count("reminder"), 1)
        self.assertEqual(results.count("stale"), 5)
        self.assertEqual(self.notices(), "1")
        self.assertEqual(self.read("reminder_count"), "1")
        self.assertEqual(self.sql(f"SELECT recipient,status,sent_at IS NULL FROM notifications "
                                  f"WHERE case_id='{self.case}'"), f"{self.customer}|pending|t")

    def test_restart_and_expired_fence_cannot_replay(self):
        e = self.reserve()
        message = self.envelope(e)
        self.assertEqual(self.read("lease_until IS NULL,followup_token IS NULL"), "t|t")
        self.stop_db()
        self.start_db()
        self.assertEqual(self.reserve(), "")
        lease = claim_followup(message, rpc=self.rpc)
        self.assertIsNotNone(lease)
        self.assertNotIn(str(lease._fence), repr(lease))
        self.assertEqual(self.read("lease_until>now(),followup_token IS NOT NULL"), "t|t")
        self.job_sql("lease_until=now()-interval '1 second'")
        self.assertEqual(finish_unresolved(lease, rpc=self.rpc), "stale")
        self.assertIsNone(claim_followup(message, rpc=self.rpc))
        self.assertEqual(self.reserve(), "")
        self.assertEqual(self.notices(), "0")

    def test_cleared_expired_lease_does_not_reset_consumption(self):
        event = self.reserve()
        envelope = self.envelope(event)
        lease = claim_followup(envelope, rpc=self.rpc)
        self.job_sql("lease_until=now()-interval '1 second'")
        self.job_sql("lease_until=NULL, followup_token=NULL")
        self.assertIsNone(claim_followup(envelope, rpc=self.rpc))
        self.assertEqual(finish_unresolved(lease, rpc=self.rpc), "stale")
        self.assertEqual(self.reserve(), "")
        self.assertEqual(self.notices(), "0")

    def test_payment_rebinding_invalidates_execution(self):
        self.refund_case()
        event = self.reserve()
        lease = claim_followup(self.envelope(event), rpc=self.rpc)
        self.refund_case()
        self.assertEqual(finish_unresolved(lease, rpc=self.rpc), "stale")
        self.assertEqual(self.notices(), "0")

    def test_three_then_escalate_once(self):
        for step in range(4):
            self.job_sql("next_check_at=clock_timestamp()")
            e = self.reserve()
            self.assertEqual(self.apply(e), "reminder" if step < 3 else "escalated")
            self.assertEqual(self.apply(e), "stale")
        self.assertEqual(self.read("status,reminder_count,completed_at IS NULL"), "escalated|3|t")
        self.assertEqual(self.notices(), "4")
        keys = self.sql(f"SELECT idempotency_key FROM notifications WHERE case_id='{self.case}'")
        self.assertEqual(set(keys.splitlines()), {f"sentinel:escalate:{self.job}"} |
                         {f"sentinel:reminder:{self.job}:{i}" for i in range(1, 4)})
        self.assertEqual(self.sql(f"SELECT status,resolved_at IS NULL FROM cases WHERE id='{self.case}'"),
                         "escalated|t")
        self.assertEqual(self.reserve(), "")

    def test_collision_rolls_back(self):
        e = self.reserve()
        self.sql(f"""INSERT INTO notifications(case_id,recipient,message,idempotency_key)
                  VALUES ('{self.case}','{self.customer}','collision','sentinel:reminder:{self.job}:1')""")
        with self.assertRaisesRegex(RuntimeError, "duplicate key"):
            self.apply(e)
        self.assertEqual(self.read("reminder_count,lease_until IS NOT NULL"), "0|t")
        self.assertEqual(self.notices(), "1")

    def test_approval_and_completion_block_processing(self):
        e = self.reserve()
        self.sql(f"UPDATE cases SET status='awaiting_approval' WHERE id='{self.case}'")
        self.assertEqual(self.apply(e), "stale")
        self.assertEqual(self.notices(), "0")
        self.job_sql("lease_until=NULL, completed_at=now()")
        self.assertEqual(self.reserve(), "")

    def test_old_slot_and_forged_correlation(self):
        old = self.reserve()
        original = self.envelope(old)
        for field in ("case_id", "correlation_id"):
            self.assertIsNone(claim_followup(original | {field: str(uuid4())}, rpc=self.rpc))
        for field, value in (("scheduled_for", "2000-01-01T00:00:00Z"), ("commitment_id", str(uuid4()))):
            bad = original | {"payload": original["payload"] | {field: value}}
            self.assertIsNone(claim_followup(bad, rpc=self.rpc))
        self.job_sql("next_check_at=clock_timestamp()")
        new = self.reserve()
        self.assertNotEqual(new, old)
        self.assertEqual(self.apply(old), "stale")
        self.assertEqual(self.apply(new), "reminder")

    def test_dispatcher_state_untouched(self):
        e = self.reserve()
        for assignment in ("lease_until=now()+interval '1 minute'",
                           "lease_until=now()-interval '1 minute'", "processed_at=now()"):
            self.sql(f"UPDATE business_events SET {assignment} WHERE id='{e}'")
            snapshot = f"SELECT to_jsonb(b) FROM business_events b WHERE id='{e}'"
            before = self.sql(snapshot)
            for _ in range(4):
                self.assertEqual(self.reserve(), "")
            self.assertEqual(self.sql(snapshot), before)
        self.assertEqual(self.notices(), "0")

    def test_changed_snapshot_and_wrong_fence(self):
        e = self.reserve()
        lease = claim_followup(self.envelope(e), rpc=self.rpc)
        self.assertEqual(self.rpc("record_unresolved_followup", {
            "p_event": e, "p_token": str(uuid4())}), "stale")
        self.job_sql("reminder_count=2")
        self.assertEqual(finish_unresolved(lease, rpc=self.rpc), "stale")
        self.assertEqual(self.notices(), "0")

    def test_delivery_during_verification(self):
        e = self.reserve()

        def delivered(*_):
            self.sql(f"UPDATE shipments SET actual_delivery=now() WHERE order_id='{self.order}'")
            return Verification.UNRESOLVED

        self.assertEqual(self.apply(e, delivered), "stale")
        self.assertEqual(self.notices(), "0")

    def refund_case(self):
        payment = uuid4()
        self.sql(f"""
            INSERT INTO payments(id,order_id,customer_id,transaction_ref,amount,status,refund_status)
            VALUES ('{payment}','{self.order}','{self.customer}','{payment}',10,'captured','pending');
            UPDATE cases SET payment_id='{payment}',issue_type='pending_refund' WHERE id='{self.case}';
        """)
        return payment

    def test_refund_settles_during_verification(self):
        payment = self.refund_case()
        e = self.reserve()

        def settled(*_):
            self.sql(f"UPDATE payments SET refund_ref='test-{payment}' WHERE id='{payment}'")
            return Verification.UNRESOLVED

        self.assertEqual(self.apply(e, settled), "stale")
        self.assertEqual(self.notices(), "0")

    def test_refund_escalation_no_money_or_closure(self):
        payment = self.refund_case()
        self.job_sql("reminder_count=3")
        e = self.reserve()
        self.assertEqual(self.apply(e), "escalated")
        self.assertEqual(self.sql(f"SELECT refund_status,refund_ref IS NULL FROM payments "
                                  f"WHERE id='{payment}'"), "pending|t")
        self.assertEqual(self.sql("SELECT count(*) FROM agent_actions"), "0")
        self.assertEqual(self.sql(f"SELECT status,resolution_evidence IS NULL FROM cases "
                                  f"WHERE id='{self.case}'"), "escalated|t")

    def test_wrong_owner_is_never_notified(self):
        self.refund_case()
        self.sql(f"""INSERT INTO customers(name,email) VALUES ('Other','{self.order}@example.com');
                     UPDATE cases SET customer_id=(SELECT id FROM customers WHERE email='{self.order}@example.com')
                     WHERE id='{self.case}'""")
        e = self.reserve()
        self.assertEqual(self.apply(e), "stale")
        self.assertEqual(self.notices(), "0")

    def test_unavailable_has_no_automatic_redispatch(self):
        e = self.reserve()
        self.assertEqual(self.apply(e, lambda *_: Verification.UNAVAILABLE), "unavailable")
        self.job_sql("lease_until=now()-interval '1 second'")
        self.assertEqual(self.reserve(), "")
        self.assertEqual(self.apply(e), "stale")
        self.assertEqual(self.notices(), "0")

    def test_verified_path_deferred_without_writes_to_case(self):
        e = self.reserve()
        self.assertEqual(self.apply(e, lambda *_: Verification.VERIFIED), "defer_to_sentinel")
        self.assertEqual(self.read("status,completed_at IS NULL"), "pending|t")
        self.assertEqual(self.sql(f"SELECT status FROM cases WHERE id='{self.case}'"), "awaiting_verification")
        self.assertEqual(self.notices(), "0")

    def test_reservation_is_not_authority(self):
        event = self.reserve()
        self.assertEqual(self.sql(f"SELECT record_unresolved_followup('{event}','{event}')"), "stale")
        self.assertEqual(self.notices(), "0")

    def test_invalid_counters_and_non_sentinel_skipped(self):
        for setting in ("reminder_count=NULL", "reminder_count=-1", "reminder_count=4",
                        "reminder_count=0, responsible_party='Other'"):
            self.job_sql(setting)
            self.assertEqual(self.reserve(), "")

    def test_durable_dispatch_and_no_duplicate_verification(self):
        def sql_rpc(name, args):
            self.assertEqual((name, args), ("reserve_followup", {}))
            return self.reserve() or None

        self.assertEqual(poll(sql_rpc), 1)
        self.assertEqual(poll(sql_rpc), 0)
        event = self.sql(f"""SELECT id FROM business_events WHERE event_type='FOLLOWUP_DUE'
            AND payload->'payload'->>'commitment_id'='{self.job}' AND payload->>'case_id'='{self.case}'
            AND status='pending' AND processed_at IS NULL""")
        envelope = self.envelope(event)
        self.assertEqual(envelope, {
            "message_type": "FOLLOWUP_DUE", "case_id": str(self.case), "correlation_id": event,
            "sender": "dispatcher", "recipient": "sentinel",
            "payload": {"commitment_id": str(self.job), "scheduled_for": self.read("to_jsonb(next_check_at)#>>'{}'")},
        })
        checks = []

        def negative(*args):
            checks.append(args)
            return Verification.UNRESOLVED

        with ThreadPoolExecutor(4) as pool:
            results = list(pool.map(lambda _: self.apply(event, negative), range(4)))
        self.assertEqual(checks, [(self.job, UUID(event))])
        self.assertEqual(results.count("reminder"), 1)
        self.assertEqual(self.read("next_check_at>now(), followup_token IS NULL"), "t|t")

    def test_client_access_denied(self):
        for role in ("anon", "authenticated"):
            for fn in ("reserve_followup()", "begin_followup(uuid,uuid,uuid,timestamptz)", "record_unresolved_followup(uuid,uuid)"):
                self.assertEqual(self.sql(f"SELECT has_function_privilege('{role}','public.{fn}','EXECUTE')"), "f")


if __name__ == "__main__":
    unittest.main()
