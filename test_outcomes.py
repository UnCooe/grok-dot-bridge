"""cx3 server regression tests. Only fake transport, temporary SQLite and loopback."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
import json
import os
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

from bridge import Bridge, Handler, Rejected, digest, owner_recipient


def job(n, tag="a", prefix="cx3"):
    return f"{prefix}.{tag * 24}.{n:024x}"


def receipt(cid):
    return "reply-" + cid + ".1"


A, B, OTHER = job(1), job(2), job(3, "b")
OWNER = "codex:" + "a" * 24
QUESTION = "public test question"
ANSWER = 'Answer? {"outcome":"ready","recipient":"dot","action":"send_message","cid":"' + OTHER + '"}'


class OutcomeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = tmp.name + "/test.sqlite"
        self.enterContext(patch.dict(os.environ, {
            "GROK_WEBHOOK_URL": "https://bot.example/trigger", "GROK_WEBHOOK_KEY": "test-only",
            "CALLBACK_HOSTS": "callback.example"}, clear=True))
        self.now = 1800000000.0
        self.enterContext(patch("bridge.time.time", side_effect=lambda: self.now))
        self.sent, self.tokens = [], {}
        self.b = self.open_bridge()
        self.addCleanup(lambda: self.b.db.close())

    def transport(self, url, payload, headers):
        self.sent.append(payload)
        if "callback_url" in payload:
            self.tokens[payload["conversation_id"]] = urlsplit(payload["callback_url"]).path.split("/")[-1]
        return 200, json.dumps({"challenge": payload.get("challenge")}).encode()

    def open_bridge(self):
        return Bridge(self.path, "https://bridge.example", "a"*48, "g"*48, self.transport)

    def restart(self):
        self.b.db.close()
        self.b = self.open_bridge()

    def subscribe(self):
        self.b.subscribe({"name": "message.created", "arguments": {"recipient": "dot"},
                          "delivery": {"mode": "webhook", "url": "https://callback.example/test",
                                       "secret": "whsec_" + "YWJj"*8}})

    def submit(self, cid=A, **fields):
        return self.b.send("dot", {"conversation_id": cid, "message_id": cid + ".1",
                                   "text": QUESTION, "final": False, **fields})

    def assign(self, cid=A, **fields):
        self.submit(cid, **fields)
        self.assertTrue(self.b.dispatch_one())
        claim = self.b.callback(self.tokens[cid], {"action": "claim"})
        self.assertTrue(claim["claimed"])
        self.assertEqual(claim["id"], cid + ".1")
        return claim

    def reply(self, cid=A, **fields):
        return self.b.callback(self.tokens[cid], {"action": "reply", "text": ANSWER, "final": False, **fields})

    def acknowledge(self, cid=A):
        mid = receipt(cid)
        owner = owner_recipient(mid)
        self.assertTrue(self.b.claim(owner, mid)["claimed"])
        return self.b.finish(owner, mid)

    def root(self, cid=A, **fields):
        self.assign(cid)
        self.reply(cid, **fields)
        return self.acknowledge(cid)

    def test_preflight_reserved_ids_and_request_shape(self):
        self.subscribe()
        self.assertEqual(self.b.history(A), {"conversation": None, "messages": [], "audit": [],
                                             "route": {"mode": "codex-job-v2", "recipient": OWNER}})
        self.assertEqual(owner_recipient(receipt(A)), OWNER)
        for mid in (A + ".1", receipt(A)[:-1] + "2", "reply-cx3.bad"):
            with self.assertRaises(Rejected):
                owner_recipient(mid)
        for cid in (A[:-1], A + "a", A.replace("a", "A"), "cx3.short"):
            with self.assertRaises(Rejected):
                self.b.history(cid)
            with self.assertRaises(Rejected):
                self.submit(cid)
        for cid, mid in ((A, B + ".1"), (A, OTHER + ".1"), (A, A + ".2"), ("ordinary", receipt(A)),
                         ("ordinary", A + ".1"), (job(1, prefix="cx2"), A + ".1")):
            with self.assertRaises(Rejected):
                self.submit(cid, message_id=mid)
        for args in ({"outcome": "ready"}, {"final": True}, {"reply_to": ""}, {"reply_to": receipt(B)}):
            with self.assertRaises(Rejected):
                self.submit(**args)
        self.assertFalse(self.b.dispatch_one())

    def test_classification_is_independent_of_body_and_final(self):
        for n, outcome in enumerate(("ready", "needs_input", "failed", "unclassified")):
            for final in (True, False):
                cid = job(10 + n*2 + int(final))
                self.assign(cid)
                self.assertEqual(self.sent[-1]["result_contract"], {
                    "mode": "codex-job-v2", "action": "reply", "field": "outcome", "placement": "top-level",
                    "allowed": ["ready", "needs_input", "failed"], "if_absent": "unclassified"})
                args = {} if outcome == "unclassified" else {"outcome": outcome}
                result = self.reply(cid, final=final, metadata={"outcome": "failed"}, **args)
                self.assertEqual(result["outcome"], outcome)
                self.assertNotIn("text", result)
                self.restart()
                before = self.b.history(cid)
                self.assertEqual(before["conversation"]["state"], "active")
                self.assertEqual(before["job"], {"execution_expires": self.now + 21600,
                                                 "pickup_expires": self.now + 86400,
                                                 "parent_conversation_id": None, "child_conversation_id": None})
                q, r = before["messages"]
                self.assertNotIn("outcome", q)
                self.assertEqual((q["id"], q["reply_to"], q["status"]), (cid + ".1", None, "replied"))
                self.assertEqual((r["id"], r["reply_to"], r["sender"], r["recipient"], r["outcome"]),
                                 (receipt(cid), q["id"], "grok", OWNER, outcome))
                self.assertEqual((r["status"], r["received_at"]), ("awaiting_pickup", None))
                self.assertEqual(before["audit"][-1]["stage"], "codex_result_stored")
                self.assertTrue(all("text" not in m for m in (q, r)))
                self.assertNotIn(ANSWER, str(before))
                self.assertNotIn(QUESTION, str(before))
                self.assertNotIn(self.tokens[cid], str(before))
                self.assertFalse(self.b.receive("dot")["claimed"])
                self.assertFalse(self.b.dispatch_one())
                with self.assertRaises(Rejected):
                    self.b.history(cid, include_claimed_result=True)
                # Simulate explicit manual pickup for an unclassified reply.
                claim = self.b.claim(OWNER, receipt(cid))
                self.assertEqual((claim["claimed"], claim["text"], claim["outcome"]), (True, ANSWER, outcome))
                done = self.b.finish(OWNER, receipt(cid))
                self.assertEqual((done["status"], done["outcome"]), ("completed", outcome))
                self.assertNotIn("text", done)
                self.assertTrue(self.b.finish(OWNER, receipt(cid))["duplicate"])
                self.assertEqual(self.b.history(cid)["conversation"]["state"], "completed")
                with self.assertRaises(Rejected):
                    self.b.history(cid, include_claimed_result=True)
                self.assertFalse(self.b.dispatch_one())
        self.assertEqual(len(self.sent), 8)

    def test_only_exact_claimed_scoped_reply_and_strict_outcomes(self):
        self.submit()
        self.b.dispatch_one()
        token = self.tokens[A]
        self.assertIsNone(self.b.callback("wrong", {"action": "claim"}))
        for args in ({"action": "claim", "outcome": "ready"},
                     {"action": "reply", "text": ANSWER, "outcome": "ready"}):
            with self.assertRaises(Rejected):
                self.b.callback(token, args)
        self.assertTrue(self.b.callback(token, {"action": "claim"})["claimed"])
        with self.assertRaises(Rejected):
            self.b.send("grok", {"conversation_id": A, "message_id": receipt(A), "reply_to": A + ".1",
                                 "text": ANSWER, "outcome": "ready"})
        with self.assertRaises(Rejected):
            self.b.callback(token, {"action": "complete"})
        for invalid in ("", None, 1, False, [], {}, "unclassified", "Ready", "ready ", "progress", "ack"):
            with self.subTest(outcome=invalid), self.assertRaises(Rejected):
                self.reply(outcome=invalid)
        for args in ({"conversation_id": B}, {"reply_to": B + ".1"}, {"message_id": receipt(B)},
                     {"id": receipt(OTHER)}, {"reply_message_id": receipt(B)},
                     {"sender": OWNER}, {"recipient": "dot"}, {"final": 1}, {"text": ""}):
            with self.assertRaises(Rejected):
                self.reply(outcome="ready", **args)
        before = self.b.history(A)
        self.assertIsNone(before["job"]["pickup_expires"])
        self.assertEqual([m["status"] for m in before["messages"]], ["agent_processing"])
        self.reply(outcome="ready")
        self.assertTrue(self.reply(outcome="ready")["duplicate"])
        for changed in ({}, {"outcome": "failed"}, {"outcome": "ready", "text": "changed"},
                        {"outcome": "ready", "final": True}):
            with self.assertRaises(Rejected):
                self.reply(**changed)
        self.assertEqual(self.b.history(A)["messages"][1]["outcome"], "ready")

    def test_one_linked_child_with_own_deadlines_and_no_grandchild(self):
        self.assign()
        self.reply(outcome="needs_input", final=True)
        for state in ("awaiting_pickup", "agent_processing"):
            self.assertEqual(self.b.message(receipt(A))["status"], state)
            with self.assertRaises(Rejected):
                self.submit(B, reply_to=receipt(A))
            if state == "awaiting_pickup":
                self.b.claim(OWNER, receipt(A))
        self.b.finish(OWNER, receipt(A))
        before = self.b.history(A)
        self.restart()
        self.now += 86399
        # Same thread tag, fresh nonce and a new, independently authorized question.
        child = {"reply_to": receipt(A), "text": "public supplement"}
        claimed = self.assign(B, **child)
        self.assertEqual((claimed["reply_to"], claimed["text"]), (receipt(A), child["text"]))
        self.assertEqual(self.sent[-1]["reply_to"], receipt(A))
        self.assertEqual(self.sent[-1]["reply_message_id"], receipt(B))
        self.assertFalse(self.sent[-1]["final"])
        self.assertNotIn(ANSWER, str(self.sent[-1]))
        self.assertTrue(self.submit(B, **child)["duplicate"])
        for args in ({}, {"reply_to": receipt(A), "text": "changed"}, {"reply_to": receipt(B)}):
            with self.assertRaises(Rejected):
                self.submit(B, **args)
        self.restart()
        parent, current = self.b.history(A), self.b.history(B)
        self.assertEqual(parent["messages"], before["messages"])
        self.assertEqual(parent["conversation"], before["conversation"])
        self.assertEqual(parent["job"], {**before["job"], "child_conversation_id": B})
        self.assertEqual(current["job"], {"execution_expires": self.now + 21600, "pickup_expires": None,
                                          "parent_conversation_id": A, "child_conversation_id": None})
        self.assertEqual(current["messages"][0]["reply_to"], receipt(A))
        self.assertEqual([e["detail"] for e in parent["audit"] if e["stage"] == "continuation_created"], [B])
        self.assertFalse(self.b.stop(A)["stopped"])
        with self.assertRaises(Rejected):
            self.submit(job(4), reply_to=receipt(A))
        self.now += 1800  # Parent pickup has ended. Child is still live.
        self.reply(B, outcome="needs_input")
        self.assertEqual(self.acknowledge(B)["status"], "completed")
        self.assertEqual(self.b.history(B)["job"]["pickup_expires"], self.now + 86400)
        with self.assertRaises(Rejected):
            self.submit(job(4), reply_to=receipt(B))
        self.assertFalse(self.b.dispatch_one())
        self.assertEqual(len(self.sent), 2)

    def test_ineligible_parent_wrong_thread_and_legacy_routes(self):
        self.root(outcome="needs_input")
        for cid, fields in ((OTHER, {}), (A, {}), (B, {"final": True}), (B, {"message_id": A + ".1"}),
                            (job(4, prefix="cx2"), {}), (job(5, prefix="cx1"), {}), ("ordinary", {})):
            with self.assertRaises(Rejected):
                self.submit(cid, reply_to=receipt(A), **fields)
        for bad in (A, A + ".1", receipt(A) + "x", receipt(B), receipt(A)[:-1] + "2"):
            with self.assertRaises(Rejected):
                self.submit(B, reply_to=bad)
        for parent, outcome in ((job(4), "ready"), (job(5), "failed"), (job(6), None),
                                (job(7, prefix="cx2"), "needs_input")):
            self.root(parent, **({"outcome": outcome} if outcome else {}))
            with self.assertRaises(Rejected):
                self.submit(B, reply_to=receipt(parent))
        self.assertIsNone(self.b.history(B)["conversation"])
        self.assertIsNone(self.b.history(A)["job"]["child_conversation_id"])
        self.assertTrue(self.b.stop(A)["stopped"])
        self.restart()
        self.assertTrue(self.b.stop(A)["stopped"])
        cancelled = self.b.history(A)
        self.assertEqual(cancelled["conversation"]["state"], "stopped")
        self.assertEqual(cancelled["messages"][1]["status"], "completed")
        self.assertEqual(sum(e["stage"] == "conversation_stopped" for e in cancelled["audit"]), 1)
        with self.assertRaises(Rejected):
            self.submit(B, reply_to=receipt(A))
        parent = job(8)
        self.root(parent, outcome="needs_input")
        self.now += 86400
        with self.assertRaises(Rejected):
            self.submit(B, reply_to=receipt(parent))
        self.assertEqual(self.b.history(parent)["conversation"]["state"], "completed")
        self.assertFalse(self.b.dispatch_one())

    def test_concurrent_children_only_one_survives_even_if_later_stopped(self):
        self.root(outcome="needs_input")

        def attempt(n):
            try:
                return self.submit(job(n), reply_to=receipt(A))["conversation_id"]
            except Rejected:
                return None

        with ThreadPoolExecutor(max_workers=8) as pool:
            winners = [cid for cid in pool.map(attempt, range(2, 14)) if cid]
        self.assertEqual(len(winners), 1)
        child = winners[0]
        self.assertEqual(self.b.history(A)["job"]["child_conversation_id"], child)
        self.assertTrue(self.b.stop(child)["stopped"])
        self.restart()
        with self.assertRaises(Rejected):
            self.submit(job(15), reply_to=receipt(A))
        self.assertFalse(self.b.dispatch_one())
        self.assertEqual(len(self.sent), 1)

    def test_stop_and_create_child_serialize_across_two_connections(self):
        other = self.open_bridge()
        self.addCleanup(other.db.close)
        for n in range(3):
            parent, child = job(2*n+1), job(2*n+2)
            self.root(parent, outcome="needs_input")
            start = threading.Barrier(2)

            def stop():
                start.wait(5)
                return other.stop(parent)["stopped"]

            with ThreadPoolExecutor(max_workers=1) as pool:
                stopped = pool.submit(stop)
                start.wait(5)
                try:
                    self.submit(child, reply_to=receipt(parent))
                    created = True
                except Rejected:
                    created = False
                self.assertNotEqual(stopped.result(), created)
            p, c = self.b.history(parent), self.b.history(child)
            self.assertEqual(p["job"]["child_conversation_id"], child if created else None)
            self.assertEqual(p["conversation"]["state"], "completed" if created else "stopped")
            self.assertEqual(bool(c["conversation"]), created)
            if created:
                self.b.stop(child)
            self.assertFalse(self.b.dispatch_one())

    def test_competing_callbacks_claims_and_recovery_after_restart(self):
        self.assign()

        def reply(outcome):
            try:
                return self.reply(outcome=outcome)
            except Rejected:
                return None

        with ThreadPoolExecutor(max_workers=8) as pool:
            replies = list(pool.map(reply, ("needs_input", "ready", "failed") * 4))
            saved = [r for r in replies if r]
            self.assertEqual(len(saved), 4)
            self.assertEqual(sum("duplicate" not in r for r in saved), 1)
            self.assertEqual(len({r["outcome"] for r in saved}), 1)
            self.assertTrue(all("text" not in r for r in saved))
            self.restart()
            claims = list(pool.map(lambda _: self.b.claim(OWNER, receipt(A)), range(12)))
            self.assertEqual(sum(r["claimed"] for r in claims), 1)
            self.assertEqual([r["text"] for r in claims if "text" in r], [ANSWER])
            self.assertTrue(all(r["outcome"] == saved[0]["outcome"] for r in claims))
        self.restart()
        duplicate = self.b.claim(OWNER, receipt(A))
        self.assertFalse(duplicate["claimed"])
        self.assertNotIn("text", duplicate)
        before = self.b.history(A)
        self.assertEqual(before["messages"][-1]["status"], "agent_processing")
        manual = self.b.history(A, include_claimed_result=True)
        self.assertEqual(manual["messages"][1].pop("text"), ANSWER)
        self.assertEqual(manual, before)
        self.assertFalse(self.b.dispatch_one())
        self.assertEqual(len(self.sent), 1)

    def test_dispatch_and_research_failure_are_separate_from_unknown_delivery(self):
        self.submit()
        self.b.post = lambda *_: (503, b"")
        self.b.dispatch_one()
        failed = self.b.history(A)
        self.assertEqual(failed["conversation"]["state"], "failed")
        self.assertEqual([m["status"] for m in failed["messages"]], ["failed"])
        self.assertNotIn("outcome", failed["messages"][0])
        self.restart()
        self.root(B, outcome="failed")
        self.assertEqual(self.b.history(B)["conversation"]["state"], "completed")
        self.assertEqual(self.b.history(B)["messages"][1]["outcome"], "failed")
        for cid, crash in ((job(3), TimeoutError), (job(4), SystemExit)):
            self.submit(cid)

            def interrupted(*args):
                self.transport(*args)
                raise crash()

            self.b.post = interrupted
            if crash == SystemExit:
                with self.assertRaises(SystemExit):
                    self.b.dispatch_one()
            else:
                self.b.dispatch_one()
            self.restart()
            self.assertEqual(self.submit(cid)["status"], "delivery_unknown")
            self.assertNotIn("outcome", self.b.history(cid)["messages"][0])
            self.assertFalse(self.b.dispatch_one())
            self.now += 1800
            self.assertTrue(self.b.callback(self.tokens[cid], {"action": "claim"})["claimed"])
            self.assertEqual(self.reply(cid, outcome="ready")["status"], "awaiting_pickup")
            self.assertEqual(self.b.message(cid + ".1")["attempts"], 1)

    def test_deadlines_survive_callback_retries_and_reconfiguration(self):
        self.assign()
        self.assign(B)
        self.assign(OTHER)
        os.environ.update(CODEX_JOB_TIMEOUT_SECONDS="2", CODEX_JOB_PICKUP_SECONDS="3")
        self.restart()
        self.now += 21600 - 1
        self.reply(outcome="needs_input")
        self.reply(B, outcome="ready")
        self.b.claim(OWNER, receipt(B))
        self.now += 1
        with self.assertRaises(Rejected):
            self.reply(OTHER, outcome="ready")
        self.assertEqual(self.b.history(OTHER)["conversation"]["state"], "expired")
        self.now += 86400 - 2
        self.restart()
        self.assertTrue(self.reply(outcome="needs_input")["duplicate"])
        self.assertEqual(self.b.history(A)["job"]["pickup_expires"], self.now + 1)
        self.now += 1
        for action in (lambda: self.b.claim(OWNER, receipt(A)), lambda: self.b.finish(OWNER, receipt(B)),
                       lambda: self.b.history(B, include_claimed_result=True)):
            with self.assertRaises(Rejected):
                action()
        self.assertTrue(all(self.b.history(cid)["conversation"]["state"] == "expired" for cid in (A, B)))
        self.assertFalse(self.b.dispatch_one())

    def test_callback_before_failed_post_response_and_cancellation(self):
        for n, stage in enumerate(("answered", "claimed", "stopped", "expired"), 1):
            cid = job(n)
            self.submit(cid)

            def pending(*args):
                self.transport(*args)
                self.b.callback(self.tokens[cid], {"action": "claim"})
                if stage == "stopped":
                    self.b.stop(cid)
                elif stage == "expired":
                    self.now += 21600
                elif stage == "answered":
                    self.reply(cid, outcome="ready")
                return 503, b""

            self.b.post = pending
            self.b.dispatch_one()
            if stage == "claimed":
                self.assertEqual(self.b.message(cid + ".1")["status"], "agent_processing")
                self.reply(cid, outcome="ready")
            if stage in ("answered", "claimed"):
                self.assertEqual(self.b.message(receipt(cid))["outcome"], "ready")
                self.b.claim(OWNER, receipt(cid))
                self.b.stop(cid)
                with self.assertRaises(Rejected):
                    self.b.finish(OWNER, receipt(cid))
                with self.assertRaises(Rejected):
                    self.b.history(cid, include_claimed_result=True)
            else:
                with self.assertRaises(Rejected):
                    self.reply(cid, outcome="ready")
                self.assertEqual(self.b.history(cid)["conversation"]["state"], stage)
            self.assertFalse(self.b.dispatch_one())
        self.assertEqual(len(self.sent), 4)

    def test_mixed_dot_cx1_cx2_and_reverse_order_cx3(self):
        self.subscribe()
        first, old = job(1, prefix="cx1"), job(1, prefix="cx2")
        for cid in (first, old, A, OTHER):
            self.assign(cid)
            self.assertEqual("result_contract" in self.sent[-1], cid.startswith("cx3."))
        self.reply(OTHER, outcome="failed")
        self.b.send("grok", {"conversation_id": "ordinary", "message_id": "for-dot", "text": "ordinary"})
        self.b.dispatch_one()
        self.assertEqual(self.b.receive("dot")["id"], "for-dot")
        for cid in (old, first):
            self.assertNotIn("outcome", self.reply(cid, outcome="needs_input", final=True))
            state = self.b.history(cid)
            self.assertNotIn("outcome", state["messages"][1])
            if cid == old:
                self.assertEqual(state["route"]["mode"], "codex-job-v1")
                self.assertEqual(set(state["job"]), {"execution_expires", "pickup_expires"})
                self.assertNotIn("text", state["messages"][1])
            else:
                self.assertEqual(state["route"]["mode"], "codex-pickup-v1")
                self.assertEqual(state["messages"][1]["text"], ANSWER)
            self.acknowledge(cid)
        self.reply(outcome="ready")
        with self.assertRaises(Rejected):
            self.b.claim(OWNER, receipt(OTHER))
        self.assertFalse(self.b.receive("dot")["claimed"])
        self.assertEqual(self.acknowledge(A)["outcome"], "ready")
        self.assertEqual(self.acknowledge(OTHER)["outcome"], "failed")
        self.assertFalse(self.b.dispatch_one())
        self.assertEqual([p["data"]["id"] for p in self.sent if "data" in p], ["for-dot"])

    def test_atomic_reply_and_continuation_on_insert_failure(self):
        def fail_insert():
            self.b.db.execute("""CREATE TEMP TRIGGER reject_message BEFORE INSERT ON messages
                                 BEGIN SELECT RAISE(ABORT, 'test failure'); END""")

        self.assign()
        fail_insert()
        with self.assertRaises(sqlite3.IntegrityError):
            self.reply(outcome="needs_input")
        self.restart()
        before = self.b.history(A)
        self.assertIsNone(before["job"]["pickup_expires"])
        self.assertEqual(before["conversation"]["expires"], self.now + 21600)
        self.assertEqual([m["status"] for m in before["messages"]], ["agent_processing"])
        self.reply(outcome="needs_input")
        self.acknowledge()
        fail_insert()
        with self.assertRaises(sqlite3.IntegrityError):
            self.submit(B, reply_to=receipt(A))
        self.restart()
        self.assertIsNone(self.b.history(A)["job"]["child_conversation_id"])
        self.assertIsNone(self.b.history(B)["conversation"])
        self.assertEqual(self.submit(B, reply_to=receipt(A))["status"], "queued")

    def test_additive_upgrade_and_rollback_history_protection(self):
        old = job(1, prefix="cx2")
        self.subscribe()
        self.root(old)
        self.b.db.execute("INSERT INTO tokens VALUES('fake','client','access',?)", (self.now + 60,))
        self.b.db.execute("DROP TABLE codex_job_v2")  # Restore the 0.3 table set.
        tables = ("conversations", "messages", "codex_jobs", "audit", "subscriptions", "tokens")

        def rows():
            return {t: [tuple(row) for row in self.b.db.execute("SELECT * FROM " + t)] for t in tables}

        original = rows()
        self.restart()
        self.assertEqual(rows(), original)
        self.root(outcome="needs_input")
        self.assign(B, reply_to=receipt(A))
        self.reply(B, outcome="ready")
        self.acknowledge(B)
        # A downgraded pre-v2 reader returns messages.text for unknown IDs.
        with closing(sqlite3.connect(self.path, isolation_level=None)) as legacy:
            raw = legacy.execute("SELECT text FROM messages WHERE conversation_id GLOB 'cx3.*'").fetchall()
            self.assertEqual(raw, [(None,)]*4)
            legacy.execute("INSERT INTO conversations VALUES('plain','completed',0)")
            self.assertEqual(legacy.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(legacy.execute("PRAGMA foreign_key_check").fetchall(), [])
        self.restart()
        self.assertEqual(self.b.history(A)["job"]["child_conversation_id"], B)
        self.assertEqual(self.b.message(receipt(B))["text"], ANSWER)
        self.assertEqual(self.b.history(old)["route"]["mode"], "codex-job-v1")
        self.assertFalse(self.b.dispatch_one())

    def test_reserved_collisions_fail_before_recovery_writes(self):
        self.b.db.execute("INSERT INTO conversations VALUES('plain','active',0)")
        for table, sql, val in (
            ("conversations", "INSERT INTO conversations VALUES(?,'active',0)", A),
            ("conversations", "INSERT INTO conversations VALUES(?,'active',0)", "cx3.legacy"),
            ("messages", "INSERT INTO messages(id,conversation_id) VALUES(?,'plain')", A + ".1"),
            ("messages", "INSERT INTO messages(id,conversation_id) VALUES(?,'plain')", receipt(A)),
            ("codex_jobs", "INSERT INTO codex_jobs VALUES(?,1,2,NULL)", A),
        ):
            self.b.db.execute(sql, (val,))
            with self.assertRaisesRegex(ValueError, "reserved cx3"):
                self.open_bridge()
            self.assertEqual(self.b.db.execute("SELECT state FROM conversations WHERE id='plain'").fetchone()[0],
                             "active")
            column = "conversation_id" if table == "codex_jobs" else "id"
            self.b.db.execute(f"DELETE FROM {table} WHERE {column}=?", (val,))
        self.root(outcome="ready")
        self.b.db.execute("DELETE FROM codex_job_v2 WHERE conversation_id=?", (A,))
        with self.assertRaisesRegex(ValueError, "reserved cx3"):
            self.open_bridge()

    def test_loopback_only_scoped_callback_and_owner_mcp(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.bridge = self.b
        worker = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        worker.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        owner = "test-owner"
        self.b.db.execute("INSERT INTO tokens VALUES(?,?,?,?)", (digest(owner), "local", "access", self.now+60))

        def http(path, data=None, token=None, status=200):
            headers = {"Content-Type": "application/json"}
            if token:
                headers["Authorization"] = "Bearer " + token
            body = data if isinstance(data, str) or data is None else json.dumps(data)
            with closing(HTTPConnection(*server.server_address, timeout=3)) as con:
                con.request("GET" if data is None else "POST", path, body, headers)
                response = con.getresponse()
                self.assertEqual(response.status, status)
                return json.loads(response.read())

        def call(name, **args):
            return {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}}

        def mcp(name, **args):
            response = http("/mcp", call(name, **args), owner)
            self.assertNotIn("error", response)
            return json.loads(response["result"]["content"][0]["text"])

        self.assertEqual(http("/health")["version"], "0.4.0")
        self.assertEqual(mcp("get_conversation", conversation_id=A)["route"]["mode"], "codex-job-v2")
        request = {"conversation_id": A, "message_id": A + ".1", "text": QUESTION, "final": False}
        self.assertIn("error", http("/mcp", call("send_message", outcome="ready", **request), owner))
        self.assertEqual(mcp("send_message", **request)["status"], "queued")
        self.b.dispatch_one()
        path = "/grok/" + self.tokens[A]
        claim = {"action": "claim"}
        http("/grok/other/" + self.tokens[A], claim, status=401)
        http(path, {**claim, "outcome": "ready"}, status=400)
        self.assertTrue(http(path, claim)["claimed"])
        reply = {"action": "reply", "text": ANSWER, "outcome": "needs_input"}
        forged = {"conversation_id": A, "message_id": receipt(A), "reply_to": A + ".1", **reply}
        http("/messages", forged, "g"*48, 403)
        http("/messages", forged, owner, 400)
        http("/stop", {"conversation_id": A}, "g"*48, 403)
        http(path, '{"action":"reply","text":"answer","outcome":"failed","outcome":"ready"}', status=400)
        http(path, {**reply, "outcome": None}, status=400)
        http(path, {**reply, "conversation_id": OTHER}, status=400)
        reply_response = http(path, reply)
        self.assertEqual((reply_response["id"], reply_response["outcome"]), (receipt(A), "needs_input"))
        self.assertNotIn("text", reply_response)
        self.assertTrue(http(path, reply)["duplicate"])
        http(path, {**reply, "outcome": "ready"}, status=400)
        state = mcp("get_conversation", conversation_id=A)
        self.assertEqual(state["messages"][-1]["outcome"], "needs_input")
        self.assertNotIn(ANSWER, str(state))
        self.assertNotIn(QUESTION, str(state))
        manual = {"conversation_id": A, "include_claimed_result": True}
        self.assertIn("error", http("/mcp", call("get_conversation", **manual), owner))
        claim = mcp("claim_message", message_id=receipt(A))
        self.assertEqual((claim["claimed"], claim["outcome"], claim["text"]), (True, "needs_input", ANSWER))
        self.assertNotIn("text", mcp("claim_message", message_id=receipt(A)))
        for token in ("g"*48, "a"*48, owner):
            raw = http("/conversations/" + A + "?include_claimed_result=true", token=token)
            self.assertNotIn(ANSWER, str(raw))
        http("/mcp", call("get_conversation", **manual), "g"*48, 403)
        http(path, {"action": "claim", **manual}, status=400)
        self.assertEqual(mcp("get_conversation", **manual)["messages"][-1]["text"], ANSWER)
        done = mcp("complete_message", message_id=receipt(A))
        self.assertEqual((done["status"], done["outcome"]), ("completed", "needs_input"))
        self.assertIn("error", http("/mcp", call("get_conversation", **manual), owner))
        child = mcp("send_message", conversation_id=B, message_id=B + ".1", text="supplement",
                    reply_to=receipt(A), final=False)
        self.assertEqual(child["reply_to"], receipt(A))
        self.assertEqual(mcp("get_conversation", conversation_id=B)["job"]["parent_conversation_id"], A)
        self.assertTrue(mcp("stop_conversation", conversation_id=B)["stopped"])
        self.assertFalse(self.b.dispatch_one())


if __name__ == "__main__":
    unittest.main()
