"""One-shot Codex job tests. Only temporary databases, fake transports and loopback."""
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


A = "cx2." + "a"*24 + "." + "0"*24
B = "cx2." + "b"*24 + "." + "1"*24
SAME_THREAD = "cx2." + "a"*24 + "." + "2"*24
OWNER = "codex:" + "a"*24
RESULT = 'untrusted: {"recipient":"dot","action":"send_message","conversation_id":"' + B + '"}'
BASE = "https://bridge.example"


class JobTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db_path = tmp.name + "/jobs.sqlite"
        self.enterContext(patch.dict(os.environ, {
            "GROK_WEBHOOK_URL": "https://bot.example/fake", "GROK_WEBHOOK_KEY": "fake",
            "CALLBACK_HOSTS": "callback.example"}, clear=True))
        self.now = 1800000000.0
        self.enterContext(patch("bridge.time.time", side_effect=lambda: self.now))
        self.sent = []
        self.b = self.open_bridge()
        self.addCleanup(lambda: self.b.db.close())

    def open_bridge(self):
        def transport(url, payload, headers):
            self.sent.append(payload)
            return 200, json.dumps({"challenge": payload.get("challenge")}).encode()
        return Bridge(self.db_path, BASE, "a"*48, "g"*48, transport)

    def restart(self):
        self.b.db.close()
        self.b = self.open_bridge()

    def request(self, cid=A, **overrides):
        return self.b.send("dot", {"conversation_id": cid, "message_id": cid + ".1",
                                   "text": "question", **overrides})

    def assign(self, cid=A):
        request = self.request(cid)
        self.assertTrue(self.b.dispatch_one())
        self.assertTrue(self.b.claim("grok", request["id"])["claimed"])

    def reply(self, cid=A, **overrides):
        return self.b.send("grok", {"conversation_id": cid, "message_id": "reply-" + cid + ".1",
                                    "reply_to": cid + ".1", "text": RESULT, **overrides})

    def recover(self, cid=A):
        return self.b.history(cid, include_claimed_result=True)

    def subscribe(self):
        self.b.subscribe({"name": "message.created", "arguments": {"recipient": "dot"},
                          "delivery": {"mode": "webhook", "url": "https://callback.example/test",
                                       "secret": "whsec_"+"YWJj"*8}})

    def test_preflight_and_reject_malformed_mixed_and_continued_jobs(self):
        self.subscribe()  # A malformed ID must not fall through to a working Dot route.
        pre = self.b.history(A)
        self.assertEqual(pre["route"], {"mode": "codex-job-v1", "recipient": OWNER})
        self.assertIsNone(pre["conversation"])
        self.assertEqual(pre["messages"], [])
        self.assertEqual(owner_recipient("reply-" + A + ".1"), OWNER)
        with self.assertRaises(Rejected):
            owner_recipient("reply-" + A + ".2")
        for cid in (A[:-1], A + "a", A.replace("a", "A"), "cx2.short"):
            with self.assertRaises(Rejected):
                self.request(cid)
            with self.assertRaises(Rejected):
                self.b.history(cid)
        for cid, mid in ((A, B + ".1"), (A, A + ".2"), ("plain", A + ".1"),
                         ("plain", "reply-" + A + ".1"), (A, SAME_THREAD + ".1")):
            with self.assertRaises(Rejected):
                self.request(cid, message_id=mid)
        with self.assertRaises(Rejected):
            self.request(final=True)
        with self.assertRaises(Rejected):
            self.reply()
        self.request()
        with self.assertRaises(Rejected):
            self.b.claim("grok", A + ".1")
        self.b.dispatch_one()
        with self.assertRaises(Rejected):
            self.reply()
        self.b.claim("grok", A + ".1")
        with self.assertRaises(Rejected):
            self.b.finish("grok", A + ".1")
        self.assign(SAME_THREAD)
        with self.assertRaises(Rejected):
            self.reply(SAME_THREAD, reply_to=A + ".1", message_id="reply-" + A + ".1")
        mid = self.reply()["id"]
        with self.assertRaises(Rejected):
            self.b.finish(OWNER, mid)
        self.b.claim(OWNER, mid)
        with self.assertRaises(Rejected):
            self.request(message_id=A + ".2", reply_to=mid)
        for changed in ({"text": "different"}, {"final": True}):
            with self.assertRaises(Rejected):
                self.reply(**changed)
        self.assertEqual(self.b.finish(OWNER, mid)["status"], "completed")
        self.assertFalse(self.b.dispatch_one())
        self.assertEqual(len(self.sent), 3)  # subscription verification and two jobs

    def test_two_jobs_reverse_order_dot_and_legacy_timeout(self):
        self.subscribe()
        for cid in (A, B):
            self.assign(cid)
        legacy = A.replace("cx2.", "cx1.")
        self.assign(legacy)
        self.now += 43
        second = self.reply(B, final=True)["id"]
        self.b.send("grok", {"conversation_id": "ordinary", "message_id": "plain", "text": "Dot only"})
        self.assertTrue(self.b.dispatch_one())
        self.assertEqual(self.b.receive("dot")["id"], "plain")
        self.now += 1800
        self.assertEqual(self.b.history(legacy)["conversation"]["state"], "expired")
        first = self.reply()["id"]
        self.assertTrue(self.reply()["duplicate"])
        self.assertFalse(self.b.receive("dot")["claimed"])
        self.assertFalse(self.b.dispatch_one())
        self.assertEqual([p["data"]["id"] for p in self.sent if "data" in p], ["plain"])
        for mid, other in ((first, second), (second, first)):
            for wrong in ("dot", "grok", owner_recipient(other)):
                with self.assertRaises(Rejected):
                    self.b.claim(wrong, mid)
            owner = owner_recipient(mid)
            self.assertEqual(self.b.claim(owner, mid)["text"], RESULT)
            self.assertEqual(self.b.finish(owner, mid)["status"], "completed")

    def test_two_frozen_deadlines_across_restarts_and_duplicate_callbacks(self):
        start = self.now
        self.assign()
        os.environ.update(CODEX_JOB_TIMEOUT_SECONDS="3", CODEX_JOB_PICKUP_SECONDS="7")
        self.restart()
        self.assertEqual(self.b.history(A)["job"], {"execution_expires": start + 21600, "pickup_expires": None})
        self.now = start + 21600 - 1
        mid = self.reply()["id"]
        limit = self.now + 86400
        self.assertEqual(self.b.history(A)["job"], {"execution_expires": start + 21600, "pickup_expires": limit})
        self.restart()
        self.assign(B)
        self.reply(B)
        self.assertEqual(self.b.history(B)["job"], {"execution_expires": self.now + 3, "pickup_expires": self.now + 7})
        self.now = limit - 1
        self.assertTrue(self.reply()["duplicate"])
        self.assertTrue(self.request()["duplicate"])
        self.assertEqual(self.b.history(A)["conversation"]["expires"], limit)
        self.assertTrue(self.b.claim(OWNER, mid)["claimed"])
        self.assertEqual(self.b.finish(OWNER, mid)["status"], "completed")
        self.assertFalse(self.b.dispatch_one())
        self.assertEqual(len(self.sent), 2)

    def assert_expired_on_disk(self, cid):
        # No history(), dispatch or restart to mask an expiration rolled back on rejection.
        with closing(sqlite3.connect(self.db_path)) as db:
            self.assertEqual(db.execute("SELECT state FROM conversations WHERE id=?", (cid,)).fetchone()[0],
                             "expired")
            self.assertEqual(db.execute("SELECT status FROM messages WHERE conversation_id=? ORDER BY rowid DESC",
                                        (cid,)).fetchone()[0], "expired")

    def test_late_reply_claim_completion_and_recovery_persist_expiry(self):
        self.assign()
        self.now += 21600
        with self.assertRaises(Rejected):
            self.reply()
        self.assert_expired_on_disk(A)
        for cid, action in ((B, "claim"), (SAME_THREAD, "finish"), (B[:-1] + "c", "recover")):
            self.assign(cid)
            mid = self.reply(cid)["id"]
            owner = owner_recipient(mid)
            if action != "claim":
                self.b.claim(owner, mid)
            self.now += 86400
            with self.assertRaises(Rejected):
                if action == "recover":
                    self.recover(cid)
                else:
                    getattr(self.b, action)(owner, mid)
            self.assert_expired_on_disk(cid)
            self.assertNotIn(RESULT, str(self.b.history(cid)))
            self.assertFalse(self.b.stop(cid)["stopped"])
            self.assertEqual(self.b.message(mid)["text"], RESULT)  # expiry is not deletion

    def test_reply_and_deadline_move_are_atomic(self):
        self.assign()
        self.b.db.execute("""CREATE TEMP TRIGGER abort_reply BEFORE INSERT ON messages
                             BEGIN SELECT RAISE(ABORT, 'simulated insert failure'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.reply()
        self.restart()
        history = self.b.history(A)
        self.assertIsNone(history["job"]["pickup_expires"])
        self.assertEqual(history["conversation"]["expires"], self.now + 21600)
        self.assertEqual([m["status"] for m in history["messages"]], ["agent_processing"])
        self.assertFalse(self.b.dispatch_one())

    def test_concurrent_duplicates_and_one_winner(self):
        with ThreadPoolExecutor(max_workers=8) as pool:
            def many(action):
                return list(pool.map(lambda _: action(), range(12)))
            self.assertEqual(sum("duplicate" not in r for r in many(self.request)), 1)
            self.assertEqual(sum(many(self.b.dispatch_one)), 1)
            self.assertEqual(sum(r["claimed"] for r in many(lambda: self.b.claim("grok", A + ".1"))), 1)
            replies = many(self.reply)
            self.assertEqual(sum("duplicate" not in r for r in replies), 1)
            mid = replies[0]["id"]
            claims = many(lambda: self.b.claim(OWNER, mid))
            self.assertEqual(sum(r["claimed"] for r in claims), 1)
            self.assertEqual([r["text"] for r in claims if "text" in r], [RESULT])
            self.restart()
            self.assertFalse(self.b.claim(OWNER, mid)["claimed"])
            self.assertEqual(self.recover()["messages"][1]["text"], RESULT)
            completed = many(lambda: self.b.finish(OWNER, mid))
            self.assertEqual(sum("duplicate" not in r for r in completed), 1)
        self.assertFalse(self.b.stop(A)["stopped"])
        self.assertEqual(self.b.history(A)["conversation"]["state"], "completed")
        self.assertFalse(self.b.dispatch_one())
        self.assertEqual(len(self.sent), 1)

    def test_stop_before_dispatch_during_execution_and_after_pickup(self):
        for stage in range(5):
            cid = A[:-1] + str(stage)
            mid = "reply-" + cid + ".1"
            self.request(cid)
            if stage >= 1:
                self.b.dispatch_one()
            if stage >= 2:
                self.b.claim("grok", cid + ".1")
            if stage >= 3:
                self.reply(cid)
            if stage >= 4:
                self.b.claim(OWNER, mid)
            self.assertTrue(self.b.stop(cid)["stopped"])
            self.restart()
            self.assertTrue(self.b.stop(cid)["stopped"])
            for action, args in ((self.b.claim, ("grok", cid + ".1")), (self.b.claim, (OWNER, mid)),
                                 (self.b.finish, (OWNER, mid)), (self.recover, (cid,))):
                with self.assertRaises(Rejected):
                    action(*args)
            if stage < 3:
                with self.assertRaises(Rejected):
                    self.reply(cid)
            history = self.b.history(cid)
            self.assertEqual(history["conversation"]["state"], "stopped")
            self.assertEqual(history["messages"][-1]["status"], "stopped")
            self.assertEqual(sum(r["stage"] == "conversation_stopped" for r in history["audit"]), 1)
            self.assertNotIn(RESULT, str(history))
            self.assertFalse(self.b.dispatch_one())

    def test_in_flight_post_cannot_overwrite_stop_expiry_or_early_callback(self):
        for cid, outcome in ((A, "stopped"), (B, "expired"), (SAME_THREAD, "replied")):
            self.request(cid)
            entered, release = threading.Event(), threading.Event()

            def pending_post(*_args):
                entered.set()
                self.assertTrue(release.wait(5))
                return (503 if outcome == "replied" else 200), b""

            self.b.post = pending_post
            with ThreadPoolExecutor(max_workers=1) as pool:
                pending = pool.submit(self.b.dispatch_one)
                try:
                    self.assertTrue(entered.wait(5))
                    if outcome == "stopped":
                        self.b.stop(cid)
                    elif outcome == "expired":
                        self.now += 21600
                    else:
                        self.b.claim("grok", cid + ".1")
                        self.reply(cid)
                finally:
                    release.set()
                self.assertTrue(pending.result())
            self.assertEqual(self.b.message(cid + ".1")["status"], outcome)
            self.assertFalse(self.b.dispatch_one())

    def test_timeout_and_interrupted_post_never_queue_another_run(self):
        for cid, error in ((A, TimeoutError), (B, SystemExit)):
            self.request(cid)

            def interrupted(_url, payload, _headers):
                self.sent.append(payload)
                raise error()

            self.b.post = interrupted
            if error is SystemExit:
                with self.assertRaises(SystemExit):
                    self.b.dispatch_one()
                self.assertEqual(self.b.message(cid + ".1")["status"], "dispatching")
            else:
                self.b.dispatch_one()
            self.restart()
            self.assertEqual(self.request(cid)["status"], "delivery_unknown")
            self.assertFalse(self.b.dispatch_one())
            self.assertEqual(self.b.message(cid + ".1")["attempts"], 1)
            # A real callback can resolve the ambiguity until the execution cutoff.
            self.now += 1800
            self.b.claim("grok", cid + ".1")
            self.assertEqual(self.reply(cid)["status"], "awaiting_pickup")
        self.assertEqual(len(self.sent), 2)

    def test_failed_post_is_terminal_and_never_replayed(self):
        for cid, status in ((A, 403), (B, 503), (SAME_THREAD, None)):
            self.request(cid)
            if status is None:
                del os.environ["GROK_WEBHOOK_KEY"]
            self.b.post = lambda *_: (status, b"")
            self.assertTrue(self.b.dispatch_one())
            self.restart()
            self.assertEqual(self.b.history(cid)["conversation"]["state"], "failed")
            self.assertEqual(self.b.message(cid + ".1")["status"], "failed")
            with self.assertRaises(Rejected):
                self.b.claim("grok", cid + ".1")
            with self.assertRaises(Rejected):
                self.reply(cid)
            self.assertFalse(self.b.dispatch_one())

    def test_legacy_schema_and_reserved_namespace_collision(self):
        self.db_path += ".legacy"
        with closing(sqlite3.connect(self.db_path, isolation_level=None)) as old:
            old.execute("CREATE TABLE conversations(id TEXT PRIMARY KEY,state TEXT,expires REAL)")
            old.execute("INSERT INTO conversations VALUES('ordinary','active',?)", (self.now + 300,))
        self.restart()
        self.assertEqual(self.b.history("ordinary")["conversation"]["expires"], self.now + 300)
        self.assign()
        self.reply()
        # Positional inserts from 0.2 still fit the original schema.
        self.b.db.execute("INSERT INTO conversations VALUES('legacy2','completed',?)", (self.now,))
        self.restart()
        self.assertEqual(self.b.history("legacy2")["conversation"]["state"], "completed")
        self.b.db.execute("INSERT INTO conversations VALUES(?, 'active',?)", (B, self.now + 200))
        with self.assertRaisesRegex(ValueError, "reserved cx2"):
            self.open_bridge()

    def test_only_claimed_cx2_reply_can_be_recovered(self):
        for cid in (A, "ordinary", A.replace("cx2.", "cx1.")):
            with self.assertRaises(Rejected):
                self.recover(cid)
        self.assign()
        with self.assertRaises(Rejected):
            self.recover()
        mid = self.reply()["id"]
        with self.assertRaises(Rejected):
            self.recover()
        self.b.claim(OWNER, mid)
        self.b.finish(OWNER, mid)
        with self.assertRaises(Rejected):
            self.recover()
        self.assertNotIn(RESULT, str(self.b.history(A)))

    def test_legacy_nonfinal_and_stopped_final_cannot_complete(self):
        self.subscribe()
        for cid in ("ordinary", A.replace("cx2.", "cx1.")):
            self.assign(cid)
            mid = self.reply(cid)["id"]
            owner = owner_recipient(mid)
            if owner == "dot":
                self.b.dispatch_one()
            self.b.claim(owner, mid)
            with self.assertRaises(Rejected):
                self.b.finish(owner, mid)
            with self.assertRaises(Rejected):
                self.recover(cid)
            self.assertEqual(self.b.history(cid)["messages"][-1]["text"], RESULT)
            final = self.request(cid, message_id=cid + ".2", reply_to=mid, final=True)
            self.b.dispatch_one()
            self.b.claim("grok", final["id"])
            self.b.stop(cid)
            with self.assertRaises(Rejected):
                self.b.finish("grok", final["id"])
            self.assertEqual(self.b.history(cid)["conversation"]["state"], "stopped")

    def test_loopback_lost_claim_owner_only_read_and_nonfinal_completion(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.bridge = self.b
        self.b.db.execute("INSERT INTO tokens VALUES(?,?,?,?)", (digest("test-owner"), "local", "access", self.now+60))
        worker = threading.Thread(target=server.serve_forever, args=(0.03,), daemon=True)
        worker.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        def http(path, data=None, token=None, expected=200):
            headers = {"Content-Type": "application/json"}
            if token:
                headers["Authorization"] = "Bearer " + token
            with closing(HTTPConnection(*server.server_address, timeout=3)) as con:
                con.request("POST" if data else "GET", path, json.dumps(data) if data else None, headers)
                response = con.getresponse()
                self.assertEqual(response.status, expected)
                return json.loads(response.read())

        def call(name, **args):
            return {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}}

        def mcp(name, **args):
            response = http("/mcp", call(name, **args), "test-owner")
            self.assertNotIn("error", response)
            return json.loads(response["result"]["content"][0]["text"])

        advertised = http("/mcp", {"jsonrpc": "2.0", "method": "tools/list", "id": 1}, "test-owner")
        schemas = {t["name"]: t["inputSchema"] for t in advertised["result"]["tools"]}
        self.assertEqual(set(schemas), {"send_message", "claim_message", "complete_message",
                                        "stop_conversation", "get_conversation"})
        self.assertEqual(schemas["get_conversation"]["required"], ["conversation_id"])
        self.assertEqual(schemas["get_conversation"]["properties"]["include_claimed_result"]["type"], "boolean")
        self.assertEqual(mcp("get_conversation", conversation_id=A)["route"]["mode"], "codex-job-v1")
        mcp("send_message", conversation_id=A, message_id=A + ".1", text="question")
        self.b.dispatch_one()
        path = urlsplit(self.sent[0]["callback_url"]).path
        http(path, {"action": "claim", "include_claimed_result": True}, expected=400)
        self.assertTrue(http(path, {"action": "claim"})["claimed"])
        mid = self.sent[0]["reply_message_id"]
        http("/messages", {"conversation_id": A, "message_id": mid, "text": RESULT, "reply_to": A + ".1"},
             "g"*48, 403)
        http("/stop", {"conversation_id": A}, "g"*48, 403)
        reply = http(path, {"action": "reply", "text": RESULT, "final": False,
                            "recipient": "dot", "conversation_id": B, "message_id": "other"})
        self.assertEqual((reply["id"], reply["recipient"], reply["conversation_id"]), (mid, OWNER, A))
        self.assertNotIn("text", reply)
        self.assertFalse(mcp("claim_message", message_id="")["claimed"])
        before = mcp("get_conversation", conversation_id=A)
        self.assertEqual(before["messages"][1]["status"], "awaiting_pickup")
        self.assertTrue(all("text" not in m for m in before["messages"]))
        self.assertNotIn(RESULT, str(before))
        self.assertNotIn(path, str(before))
        options = {"conversation_id": A, "include_claimed_result": True}
        manual = call("get_conversation", **options)
        self.assertIn("error", http("/mcp", manual, "test-owner"))

        # The bridge committed the claim, but the caller lost its response.
        mcp("claim_message", message_id=mid)
        duplicate = mcp("claim_message", message_id=mid)
        self.assertFalse(duplicate["claimed"])
        self.assertNotIn("text", duplicate)
        for invalid in ("true", 1, None, []):
            request = call("get_conversation", conversation_id=A, include_claimed_result=invalid)
            self.assertIn("error", http("/mcp", request, "test-owner"))
        http("/mcp", manual, "g"*48, 403)
        http("/mcp", manual, "a"*48, 403)
        http("/mcp", manual, expected=401)
        http(path, {"action": "get_conversation", **options}, expected=400)
        for token in ("g"*48, "a"*48, "test-owner"):
            raw = http("/conversations/" + A + "?include_claimed_result=true", token=token)
            self.assertNotIn("text", raw["messages"][1])
        status = mcp("get_conversation", conversation_id=A)
        self.assertNotIn("text", status["messages"][1])
        self.now += 5
        for _ in range(2):
            recovery = mcp("get_conversation", **options)
            self.assertEqual(recovery["messages"][1].pop("text"), RESULT)
            self.assertEqual(recovery, status)
        self.assertEqual(mcp("get_conversation", conversation_id=A, include_claimed_result=False), status)
        self.assertEqual(mcp("complete_message", message_id=mid)["status"], "completed")
        self.assertIn("error", http("/mcp", manual, "test-owner"))
        self.assertFalse(self.b.dispatch_one())
        self.assertEqual(len(self.sent), 1)


if __name__ == "__main__":
    unittest.main()
