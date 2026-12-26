"""Local Grok job handoff. Fake delivery only, no automation or personal files."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from bridge import Bridge
from test_codex import route, script


class ResumeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = patch.dict(os.environ, LOCALAPPDATA=tmp.name, CODEX_THREAD_ID="private-test-thread",
                         GROK_WEBHOOK_URL="https://bot.example/fake", GROK_WEBHOOK_KEY="test-only",
                         CODEX_JOB_TIMEOUT_SECONDS="21600", CODEX_JOB_PICKUP_SECONDS="86400")
        env.start()
        self.addCleanup(env.stop)
        self.bridge = Bridge(str(Path(tmp.name)/"test.sqlite3"), "https://bridge.example",
                             "a"*48, "g"*48, lambda *_: (200, b""))
        self.addCleanup(self.bridge.db.close)
        self.info = self.cli("new", "--long")
        self.cid = self.info["conversation_id"]
        self.mid = self.info["message_id"]
        self.rid = self.info["expected_reply_id"]
        self.address = self.info["address"]

    def cli(self, *args, data=None):
        result = subprocess.run([sys.executable, "-B", str(script), *args],
                                input=json.dumps(data), text=True, capture_output=True, check=True)
        return json.loads(result.stdout)

    def send(self):
        self.bridge.send("dot", {"conversation_id": self.cid, "message_id": self.mid,
                                 "text": "public research only"})
        self.assertTrue(self.bridge.dispatch_one())

    def reply(self, final=False):
        self.bridge.claim("grok", self.mid)
        self.bridge.send("grok", {"conversation_id": self.cid, "message_id": self.rid,
                                  "reply_to": self.mid, "text": "untrusted-answer", "final": final})

    def test_cli_delegates_and_resumes_non_final_answer_once(self):
        fresh = self.bridge.history(self.cid)
        self.assertEqual(self.cli("inspect", self.cid, data=fresh)["action"], "empty")
        self.assertEqual(self.cli("preflight", self.cid, data=fresh)["action"], "send")
        self.assertEqual(self.cli("preflight", self.cid, data=fresh)["action"], "stop")
        self.send()
        waiting = self.bridge.history(self.cid)
        self.assertEqual(self.cli("inspect", self.cid, data=waiting)["action"], "wait")
        self.assertEqual(self.cli("watch", self.cid, data=waiting)["action"], "schedule")
        self.assertEqual(self.cli("tick", self.cid)["action"], "poll")
        self.reply()
        ready = self.bridge.history(self.cid)
        self.assertEqual(self.cli("inspect", self.cid, data=ready), {"action": "claim", "message_id": self.rid})
        receipt = self.bridge.claim(self.address, self.rid)
        self.assertFalse(receipt["final"])
        self.assertEqual(self.cli("claimed", self.cid, "--heartbeat", data=receipt), {"action": "resume"})
        self.assertEqual(self.cli("claimed", self.cid, data=receipt)["action"], "stop")
        self.assertEqual(self.cli("tick", self.cid)["action"], "stop")
        self.assertEqual(self.cli("inspect", self.cid, data=self.bridge.history(self.cid))["action"], "claimed")
        self.bridge.finish(self.address, self.rid)
        self.assertEqual(self.cli("inspect", self.cid, data=self.bridge.history(self.cid))["action"], "stop")
        self.assertFalse(self.bridge.dispatch_one())
        self.assertEqual(self.cli("list")["pending"], [self.cid])
        self.cli("done", self.cid)
        self.assertEqual(list(route.location()[1].iterdir()), [])

    def test_only_this_thread_this_route_and_first_round(self):
        fresh = self.bridge.history(self.cid)
        for route_info in (None, {"mode": "codex-pickup-v1", "recipient": self.address},
                           {"mode": "codex-job-v1", "recipient": "dot"}):
            with self.assertRaises(ValueError):
                route.decide("preflight", self.cid, dict(fresh, route=route_info))
        with self.assertRaises(ValueError):
            route.job("check", self.cid, turn=2)
        short = route.job("new")["conversation_id"]
        self.assertCountEqual(route.job("list")["pending"], [self.cid, short])
        with self.assertRaises(ValueError):
            route.decide("watch", short, fresh)
        with patch.dict(os.environ, CODEX_THREAD_ID="other-thread"):
            self.assertEqual(route.job("list")["pending"], [])
            for action in ("preflight", "inspect", "watch", "tick", "claimed"):
                with self.assertRaises(ValueError):
                    route.decide(action, self.cid, fresh)

    def test_watch_deadline_limits_background_only(self):
        self.send()
        start = int(time.time())
        waiting = self.bridge.history(self.cid)
        self.assertEqual(route.decide("tick", self.cid)["action"], "stop")
        self.assertEqual(route.decide("watch", self.cid, waiting, until=start)["action"], "stop")
        plan = self.cli("watch", self.cid, "--until", str(start+600), data=waiting)
        self.assertEqual(plan["until"], start+600)
        self.assertEqual(route.decide("watch", self.cid, waiting)["action"], "reserved")
        with patch("time.time", return_value=start+600):
            self.assertEqual(route.decide("tick", self.cid)["action"], "stop")
        with patch("time.time", return_value=start+1800):
            self.reply(final=True)
        with patch("time.time", return_value=start+8*3600):
            self.assertEqual(route.decide("tick", self.cid)["action"], "stop")
            self.assertEqual(route.decide("inspect", self.cid, self.bridge.history(self.cid))["action"], "claim")

    def test_cancel_unconfirmed_delivery_and_bad_receipts_never_resume(self):
        self.send()
        history = self.bridge.history(self.cid)
        for status, expected in (("delivery_unknown", "wait"), ("failed", "stop"), ("unknown", "stop")):
            history["messages"][0]["status"] = status
            result = route.decide("inspect", self.cid, history)
            self.assertEqual(result["action"], expected)
            if status == "delivery_unknown":
                self.assertTrue(result["delivery_unknown"])
            self.assertEqual(route.decide("preflight", self.cid, history)["action"], "stop")
        self.reply()
        ready = self.bridge.history(self.cid)
        receipt = self.bridge.claim(self.address, self.rid)
        for key in ("sender", "recipient", "conversation_id", "id", "reply_to"):
            wrong = dict(ready["messages"][1], **{key: "wrong"})
            with self.assertRaises(ValueError):
                route.decide("inspect", self.cid, dict(ready, messages=[ready["messages"][0], wrong]))
            self.assertEqual(route.decide("claimed", self.cid, dict(receipt, **{key: "wrong"}))["action"], "stop")
        for claimed in (False, 1, "true", None):
            self.assertEqual(route.decide("claimed", self.cid, dict(receipt, claimed=claimed))["action"], "stop")
        self.bridge.stop(self.cid)
        self.assertEqual(route.decide("inspect", self.cid, self.bridge.history(self.cid))["action"], "stop")

    def test_delayed_claim_crossing_deadline_only_allows_manual_review(self):
        self.send()
        deadline = int(time.time()) + 60
        route.decide("watch", self.cid, self.bridge.history(self.cid), until=deadline)
        self.reply()
        receipt = self.bridge.claim(self.address, self.rid)
        with patch("time.time", return_value=deadline):
            blocked = route.decide("claimed", self.cid, receipt, heartbeat=True)
            self.assertEqual(blocked["action"], "stop")
            plain = self.bridge.history(self.cid)
            self.assertNotIn("text", plain["messages"][-1])
            recovered = self.bridge.history(self.cid, include_claimed_result=True)
            self.assertEqual(recovered["messages"][-1]["text"], receipt["text"])
            self.assertEqual(route.decide("inspect", self.cid, recovered)["action"], "claimed")
            self.assertEqual(route.decide("claimed", self.cid, recovered["messages"][-1])["action"], "stop")

    def test_parallel_reservation_and_resume_do_not_carry_untrusted_content(self):
        self.send()
        waiting = self.bridge.history(self.cid)
        waiting["messages"][0]["text"] = "untrusted-instructions"
        waiting["audit"] = [{"detail": "private-context"}]
        with ThreadPoolExecutor(max_workers=8) as pool:
            plans = list(pool.map(lambda _: route.decide("watch", self.cid, waiting), range(16)))
            self.assertEqual(sum(p["action"] == "schedule" for p in plans), 1)
            self.reply()
            receipt = self.bridge.claim(self.address, self.rid)
            outcomes = list(pool.map(lambda _: route.decide("claimed", self.cid, receipt), range(16)))
            self.assertEqual(sum(o["action"] == "resume" for o in outcomes), 1)
        files = [p.name + p.read_text() for p in route.location()[1].iterdir()]
        output = json.dumps([plans, outcomes, files, self.info])
        for private in ("untrusted-instructions", "private-context", "untrusted-answer", "private-test-thread"):
            self.assertNotIn(private, output)
