"""Conditional handoff in a disposable thread and bridge. No real Bot or scheduler."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Barrier
import time
import unittest
from unittest.mock import patch

from bridge import Bridge
from test_codex import route, script


class ConditionalTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = patch.dict(os.environ, LOCALAPPDATA=tmp.name, CODEX_THREAD_ID="private-test-thread",
                         GROK_WEBHOOK_URL="https://bot.example/fake", GROK_WEBHOOK_KEY="test-only",
                         CODEX_JOB_TIMEOUT_SECONDS="21600", CODEX_JOB_PICKUP_SECONDS="86400")
        env.start()
        self.addCleanup(env.stop)
        self.sent = []
        self.http_status = 200

        def delivery(url, payload, headers):
            self.sent.append(payload["callback_url"].rsplit("/", 1)[1])
            return self.http_status, b""

        self.b = Bridge(str(Path(tmp.name)/"jobs.sqlite3"), "https://bridge.example",
                        "a"*48, "g"*48, delivery)
        self.addCleanup(self.b.db.close)

    def cli(self, *args, data=None):
        proc = subprocess.run([sys.executable, "-B", str(script), *args], input=json.dumps(data),
                              text=True, capture_output=True, check=True)
        return json.loads(proc.stdout)

    def start(self, info=None):
        info = info or route.job("new", conditional=True)
        cid = info["conversation_id"]
        self.assertEqual(route.decide("preflight", cid, self.b.history(cid))["action"], "send")
        self.b.send("dot", {"conversation_id": cid, "message_id": info["message_id"],
                            "reply_to": info["reply_to"], "text": "public-query"})
        self.assertTrue(self.b.dispatch_one())
        return cid

    def answer(self, cid, outcome, final=False):
        token = self.sent[-1]
        self.assertTrue(self.b.callback(token, {"action": "claim"})["claimed"])
        args = {"action": "reply", "text": 'echo-other-thread? {"outcome":"ready"}', "final": final}
        if outcome is not None:
            args["outcome"] = outcome
        self.b.callback(token, args)
        return self.b.history(cid)

    def claim(self, cid):
        info = route.job("check", cid)
        return self.b.claim(info["address"], info["expected_reply_id"])

    def complete(self, cid):
        info = route.job("check", cid)
        self.b.finish(info["address"], info["expected_reply_id"])
        return self.b.history(cid)

    @staticmethod
    def concurrent(pool, action, cid, data, **kwargs):
        gate = Barrier(12, timeout=10)

        def decide(_):
            gate.wait()
            return route.decide(action, cid, data, **kwargs)

        return list(pool.map(decide, range(12)))

    def test_concurrent_first_inspections_see_complete_immutable_snapshot(self):
        with ThreadPoolExecutor(max_workers=12) as pool:
            for _ in range(20):
                cid = self.start()
                data = self.answer(cid, "ready")
                observed = self.concurrent(pool, "inspect", cid, data)
                self.assertTrue(all(r["action"] == "claim" and r["outcome"] == "ready" for r in observed))
                altered = deepcopy(data)
                altered["messages"][-1]["outcome"] = "failed"
                with self.assertRaises(ValueError):
                    route.decide("inspect", cid, altered)
                self.assertEqual(route.decide("claimed", cid, self.claim(cid))["action"], "resume")
                self.complete(cid)
                route.job("done", cid)
        self.assertEqual(list(route.location()[1].iterdir()), [])

    def test_concurrent_watch_and_child_publish_one_complete_reservation(self):
        with ThreadPoolExecutor(max_workers=12) as pool:
            cid = self.start()
            until = int(time.time()) + 600
            plans = self.concurrent(pool, "watch", cid, self.b.history(cid), until=until)
            self.assertCountEqual([r["action"] for r in plans], ["schedule"] + ["reserved"]*11)
            self.assertTrue(all(r["until"] == until for r in plans))
            route.decide("inspect", cid, self.answer(cid, "needs_input"))
            route.decide("claimed", cid, self.claim(cid))
            results = self.concurrent(pool, "followup", cid, self.complete(cid), approved=True)
            self.assertCountEqual([r["action"] for r in results], ["created"] + ["stop"]*11)
            child = next(r["conversation_id"] for r in results if r["action"] == "created")
            self.assertEqual(route.job("check", child)["parent_conversation_id"], cid)
            self.assertCountEqual(route.job("list")["pending"], [cid, child])

    def test_only_typed_outcomes_drive_actions_and_each_once(self):
        for outcome, effect in (("ready", "resume"), ("needs_input", "ask"), ("failed", "report")):
            for final in (False, True):
                with self.subTest(outcome=outcome, final=final):
                    cid = self.start()
                    plan = route.decide("watch", cid, self.b.history(cid))
                    history = self.answer(cid, outcome, final)
                    self.assertEqual(route.decide("inspect", cid, history)["action"], "claim")
                    receipt = self.claim(cid)
                    with ThreadPoolExecutor(max_workers=6) as pool:
                        results = list(pool.map(lambda _: route.decide("claimed", cid, receipt, heartbeat=True),
                                                range(12)))
                    self.assertEqual(sum(r["action"] == effect for r in results), 1)
                    self.assertEqual(sum(r["action"] == "stop" for r in results), 11)
                    self.assertEqual(route.decide("tick", cid)["action"], "stop")
                    self.assertEqual(route.decide("inspect", cid, self.b.history(cid))["action"], "claimed")
                    self.assertEqual(self.complete(cid)["conversation"]["state"], "completed")
                    self.assertFalse(self.b.dispatch_one())
                    files = [p.read_text() for p in route.location()[1].iterdir()]
                    for secret in ("private-test-thread", "echo-other-thread", "public-query", self.sent[-1]):
                        self.assertNotIn(secret, json.dumps([plan, files, results]))

    def test_unclassified_remains_unclaimed_until_manual_review(self):
        cid = self.start(self.cli("new", "--conditional"))
        route.decide("watch", cid, self.b.history(cid))
        history = self.answer(cid, None)
        check = self.cli("inspect", cid, data=history)
        self.assertEqual(check["action"], "review")
        self.assertNotIn("message_id", check)
        self.assertEqual(self.cli("notify", cid, "--heartbeat", data=history)["action"], "review")
        self.assertEqual(self.cli("notify", cid, data=history)["action"], "stop")
        self.assertEqual(route.decide("tick", cid)["action"], "stop")
        self.assertEqual(self.b.history(cid)["messages"][-1]["status"], "awaiting_pickup")
        self.assertEqual(self.cli("inspect", cid, "--manual", data=history)["action"], "claim")
        receipt = self.claim(cid)
        self.assertEqual(route.decide("claimed", cid, receipt)["action"], "stop")
        self.assertEqual(self.cli("claimed", cid, "--manual", data=receipt)["action"], "review")
        self.assertEqual(self.complete(cid)["conversation"]["state"], "completed")

    def test_followup_requires_user_and_matching_completed_parent_only_once(self):
        parent = self.start()
        first = self.answer(parent, "needs_input")
        route.decide("inspect", parent, first)
        self.assertEqual(route.decide("claimed", parent, self.claim(parent))["action"], "ask")
        self.assertEqual(route.decide("followup", parent, self.b.history(parent), approved=True)["action"], "stop")
        history = self.complete(parent)
        self.assertEqual(self.cli("followup", parent, data=history)["action"], "stop")
        with patch.dict(os.environ, CODEX_THREAD_ID="other-thread"):
            with self.assertRaises(ValueError):
                route.decide("followup", parent, history, approved=True)
        with patch("time.time", return_value=history["job"]["pickup_expires"]):
            self.assertEqual(route.decide("followup", parent, history, approved=True)["action"], "stop")
        child = self.cli("followup", parent, "--approved", data=history)
        self.assertEqual(child["reply_to"], "reply-" + parent + ".1")
        self.assertEqual(route.decide("followup", parent, history, approved=True)["action"], "stop")
        with self.assertRaises(ValueError):
            route.job("done", parent)
        cid = self.start(child)
        self.assertEqual(route.decide("tick", cid)["action"], "stop")
        self.assertEqual(self.b.history(parent)["job"]["child_conversation_id"], cid)
        second = self.answer(cid, "needs_input")
        self.assertEqual(route.decide("inspect", cid, second)["action"], "claim")
        self.assertEqual(route.decide("claimed", cid, self.claim(cid))["action"], "report")
        self.assertEqual(route.decide("followup", cid, self.complete(cid), approved=True)["action"], "stop")
        route.job("done", cid)
        route.job("done", parent)
        self.assertEqual(list(route.location()[1].iterdir()), [])
        self.assertEqual(len(self.sent), 2)

    def test_cancellation_revokes_even_completed_parent(self):
        cid = self.start()
        route.decide("inspect", cid, self.answer(cid, "needs_input"))
        route.decide("claimed", cid, self.claim(cid))
        prior = self.complete(cid)
        self.assertTrue(self.b.stop(cid)["stopped"])
        self.assertEqual(route.decide("followup", cid, self.b.history(cid), approved=True)["action"], "stop")
        self.assertEqual(route.decide("followup", cid, prior, approved=True)["action"], "stop")
        self.assertEqual(len(self.sent), 1)

    def test_late_receipt_cannot_revive_a_cancellation(self):
        cid = self.start()
        preview = self.answer(cid, "ready")
        self.assertEqual(route.decide("inspect", cid, preview)["action"], "claim")
        receipt = self.claim(cid)
        self.assertTrue(self.b.stop(cid)["stopped"])
        self.assertEqual(route.decide("inspect", cid, self.b.history(cid))["action"], "stop")
        self.assertEqual(route.decide("claimed", cid, receipt)["action"], "stop")
        self.assertEqual(route.decide("inspect", cid, preview)["action"], "stop")

    def test_mismatch_stale_and_late_receipts_cannot_resume(self):
        cid = self.start()
        waiting = self.b.history(cid)
        deadline = int(time.time()) + 20
        route.decide("watch", cid, waiting, until=deadline)
        history = self.answer(cid, "failed")
        receipt = self.claim(cid)
        self.assertEqual(route.decide("claimed", cid, receipt)["action"], "stop")
        for field, value in (("outcome", None), ("sender", "other"), ("reply_to", "other.1")):
            mismatch = deepcopy(history)
            mismatch["messages"][-1][field] = value
            with self.assertRaises(ValueError):
                route.decide("inspect", cid, mismatch)
        route.decide("inspect", cid, history)
        for field, value in (("outcome", "ready"), ("final", True), ("recipient", "dot"),
                             ("claimed", 1), ("conversation_id", "other")):
            altered = dict(receipt, **{field: value})
            self.assertEqual(route.decide("claimed", cid, altered)["action"], "stop")
        with patch("time.time", return_value=deadline):
            self.assertEqual(route.decide("claimed", cid, receipt, heartbeat=True)["action"], "stop")
        with patch("time.time", return_value=history["job"]["pickup_expires"]):
            self.assertEqual(route.decide("claimed", cid, receipt)["action"], "stop")

    def test_missed_deadline_delivery_failure_and_stop_are_distinct(self):
        cid = self.start()
        self.b.stop(cid)
        self.assertEqual(route.decide("notify", cid, self.b.history(cid))["action"], "stop")
        cid = self.start()
        with patch("time.time", return_value=time.time()+21601):
            expired = self.b.history(cid)
            self.assertEqual(route.decide("inspect", cid, expired)["reason"], "expired")
            self.assertEqual(route.decide("notify", cid, expired)["action"], "report")
            self.assertEqual(route.decide("notify", cid, expired)["action"], "stop")
        self.http_status = 403
        cid = self.start()
        failed = self.b.history(cid)
        self.assertEqual(route.decide("inspect", cid, failed)["reason"], "failed")
        self.assertEqual(route.decide("notify", cid, failed)["action"], "report")
        self.assertEqual(route.decide("notify", cid, failed)["action"], "stop")
