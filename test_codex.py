"""Return-routing regression tests. All transports are fake or loopback."""
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from bridge import Bridge, Handler, Rejected, digest, owner_recipient

script = Path(__file__).parent/"skills"/"grok-x-research"/"scripts"/"route.py"
spec = importlib.util.spec_from_file_location("route", script)
route = importlib.util.module_from_spec(spec)
spec.loader.exec_module(route)


class CodexRouteTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        env = patch.dict(os.environ, {"GROK_WEBHOOK_URL": "https://bot.example/fake",
                                     "GROK_WEBHOOK_KEY": "test-only", "LOCALAPPDATA": self.tmp.name,
                                     "CALLBACK_HOSTS": "callback.example", "CODEX_THREAD_ID": "thread-a"})
        env.start()
        self.addCleanup(env.stop)
        self.out = []
        self.db_path = self.tmp.name + "/db.sqlite3"
        self.open_bridge()
        self.a = route.job("new")
        with patch.dict(os.environ, CODEX_THREAD_ID="thread-b"):
            self.b = route.job("new")

    def open_bridge(self):
        def fake_post(url, payload, headers):
            self.out.append(payload)
            return 200, json.dumps({"challenge": payload.get("challenge")}).encode()
        self.bridge = Bridge(self.db_path, "https://bridge.example", "a"*48, "g"*48, fake_post)

    def tearDown(self):
        self.bridge.db.close()

    def subscribe(self):
        self.bridge.subscribe({"name": "message.created", "arguments": {"recipient": "dot"},
                               "delivery": {"mode": "webhook", "url": "https://callback.example/events",
                                            "secret": "whsec_"+"YWJj"*8}})

    def request(self, job, final=False):
        msg = self.bridge.send("dot", {"conversation_id": job["conversation_id"],
             "message_id": job["message_id"], "text": "question", "reply_to": job["reply_to"], "final": final})
        self.assertEqual(msg["sender"], job["address"])
        self.assertTrue(self.bridge.dispatch_one())
        self.assertTrue(self.bridge.claim("grok", msg["id"])["claimed"])

    def reply(self, job, final=False):
        return self.bridge.send("grok", {"conversation_id": job["conversation_id"],
            "message_id": job["expected_reply_id"], "text": job["message_id"],
            "reply_to": job["message_id"], "final": final})

    def test_reverse_order_with_dot_and_two_threads(self):
        self.subscribe()
        self.request(self.a)
        self.request(self.b)
        self.reply(self.b)
        self.bridge.send("grok", {"conversation_id": "ordinary", "message_id": "g-first", "text": "dot"})
        self.reply(self.a)
        self.assertTrue(self.bridge.dispatch_one())
        self.assertFalse(self.bridge.dispatch_one())
        self.assertEqual([p["data"]["id"] for p in self.out if "data" in p], ["g-first"])
        self.assertEqual(self.bridge.receive("dot")["id"], "g-first")
        self.assertFalse(self.bridge.receive("dot")["claimed"])
        for job, other in [(self.a, self.b), (self.b, self.a)]:
            mid = job["expected_reply_id"]
            hist = self.bridge.history(job["conversation_id"])
            self.assertEqual(hist["route"]["recipient"], job["address"])
            self.assertEqual(hist["messages"][-1]["status"], "awaiting_pickup")
            self.assertEqual(hist["messages"][-1]["text"], job["message_id"])
            for wrong in ("dot", other["address"]):
                with self.assertRaises(Rejected):
                    self.bridge.claim(wrong, mid)
            self.assertTrue(self.bridge.claim(job["address"], mid)["claimed"])
        self.assertNotEqual(self.a["address"], self.b["address"])

    def test_four_rounds_and_duplicate_callback_without_dot_subscription(self):
        for turn in range(1, 5):
            job = route.job("check", self.a["conversation_id"], turn)
            self.request(job)
            self.reply(job, final=turn == 4)
            self.assertTrue(self.reply(job, final=turn == 4)["duplicate"])
            self.assertFalse(self.bridge.dispatch_one())
            mid = job["expected_reply_id"]
            self.assertTrue(self.bridge.claim(owner_recipient(mid), mid)["claimed"])
        with self.assertRaisesRegex(Rejected, "Final message"):
            self.bridge.send("dot", {"conversation_id": job["conversation_id"],
                "message_id": job["conversation_id"]+".5", "text": "ninth", "reply_to": mid})
        self.bridge.finish(job["address"], mid)
        state = self.bridge.history(job["conversation_id"])
        self.assertEqual((state["conversation"]["state"], len(state["messages"])), ("completed", 8))
        self.assertEqual(len(self.out), 4)

    def test_mixed_ids_unsolicited_and_malformed_routes_rejected(self):
        a, b = self.a, self.b
        with self.assertRaises(Rejected):
            self.bridge.send("grok", {"conversation_id": a["conversation_id"],
                                     "message_id": "other", "text": "new"})
        for cid, mid in [(a["conversation_id"], b["message_id"]),
                         ("ordinary", a["message_id"]), ("cx1.short", "m"),
                         (a["conversation_id"], a["conversation_id"]+".3")]:
            with self.assertRaises(Rejected):
                self.bridge.send("dot", {"conversation_id": cid, "message_id": mid, "text": "mixed"})
        self.request(a)
        self.request(b)
        with self.assertRaises(Rejected):
            self.reply(dict(a, conversation_id=b["conversation_id"]))
        self.reply(a)
        self.assertFalse(self.bridge.dispatch_one())
        with self.assertRaises(Rejected):
            self.bridge.send("dot", {"conversation_id": b["conversation_id"], "message_id": b["conversation_id"]+".2",
                                     "reply_to": a["expected_reply_id"], "text": "cross"})
        self.assertEqual(len(self.out), 2)

    def test_restart_then_concurrent_claim_exactly_once(self):
        self.request(self.a)
        self.reply(self.a)
        self.bridge.db.close()
        self.open_bridge()
        self.assertFalse(self.bridge.dispatch_one())
        with ThreadPoolExecutor(max_workers=8) as pool:
            seen = list(pool.map(lambda _: self.bridge.claim(
                self.a["address"], self.a["expected_reply_id"])["claimed"], range(12)))
        self.assertEqual(sum(seen), 1)
        final = route.job("check", self.a["conversation_id"], 2)
        self.request(final, final=True)
        self.bridge.finish("grok", final["message_id"])
        self.assertEqual(self.bridge.history(final["conversation_id"])["conversation"]["state"], "completed")

    def test_expiry_and_stop(self):
        for job, state in [(self.a, "stopped"), (self.b, "expired")]:
            self.request(job)
            self.reply(job)
            cid = job["conversation_id"]
            if state == "stopped":
                self.bridge.stop(cid)
            else:
                self.bridge.db.execute("UPDATE conversations SET expires=0 WHERE id=?", (cid,))
            self.assertEqual(self.bridge.history(cid)["messages"][-1]["status"], state)
            with self.assertRaises(Rejected):
                self.bridge.claim(job["address"], job["expected_reply_id"])

    def test_local_guard_and_recovery(self):
        other = route.job("new")
        own, foreign = self.a["conversation_id"], self.b["conversation_id"]
        self.assertCountEqual(route.job("list")["pending"], [own, other["conversation_id"]])
        with self.assertRaises(ValueError):
            route.job("check", foreign)
        with self.assertRaises(ValueError):
            route.job("done", foreign)
        with patch.dict(os.environ, CODEX_THREAD_ID=""):
            with self.assertRaises(ValueError):
                route.job("new")
        route.job("done", own)
        self.assertEqual(route.job("list")["pending"], [other["conversation_id"]])
        self.assertNotIn("thread-a", str(self.a))

    def test_mcp_to_grok_callback_to_exact_mcp_receipt(self):
        # Exercise the actual HTTP entry points using a temporary owner token.
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.bridge = self.bridge
        self.bridge.db.execute("INSERT INTO tokens VALUES(?,?,?,?)",
                               (digest("test-owner"), "local", "access", time.time()+60))
        worker = threading.Thread(target=server.serve_forever, args=(0.03,), daemon=True)
        worker.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        def post(path, data, owner=False):
            con = HTTPConnection(*server.server_address, timeout=3)
            try:
                headers = {"Content-Type": "application/json"}
                if owner:
                    headers["Authorization"] = "Bearer test-owner"
                con.request("POST", path, json.dumps(data), headers)
                response = con.getresponse()
                self.assertEqual(response.status, 200)
                return json.loads(response.read())
            finally:
                con.close()

        def mcp(name, **args):
            result = post("/mcp", {"jsonrpc": "2.0", "method": "tools/call", "id": 1,
                                   "params": {"name": name, "arguments": args}}, True)
            self.assertNotIn("error", result)
            return json.loads(result["result"]["content"][0]["text"])

        job = self.a
        cid, mid = job["conversation_id"], job["message_id"]
        pre = mcp("get_conversation", conversation_id=cid)
        self.assertEqual(pre["route"], {"mode": "codex-pickup-v1", "recipient": job["address"]})
        self.assertIsNone(pre["conversation"])
        self.assertEqual(mcp("send_message", conversation_id=cid, message_id=mid,
                             text="Q")["sender"], job["address"])
        self.assertTrue(self.bridge.dispatch_one())
        url = self.out[0]["callback_url"].removeprefix("https://bridge.example")
        self.assertTrue(post(url, {"action": "claim"})["claimed"])
        reply = post(url, {"action": "reply", "text": "result", "final": True})
        self.assertEqual(reply["recipient"], job["address"])
        self.assertFalse(mcp("claim_message", message_id="")["claimed"])
        self.assertEqual(mcp("claim_message", message_id=reply["id"])["text"], "result")
        self.assertEqual(mcp("complete_message", message_id=reply["id"])["status"], "completed")
        state = mcp("get_conversation", conversation_id=cid)
        self.assertEqual(state["conversation"]["state"], "completed")
        self.assertNotIn("callback_url", str(state))
        self.assertNotIn("event_accepted", str(state))
        self.assertEqual(len(self.out), 1)
