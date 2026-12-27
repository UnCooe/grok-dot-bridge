"""Run against an actual legacy queue with an in-memory, explicitly fake Bot."""
from copy import deepcopy
import os
from pathlib import Path
import queue
import secrets
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import bridge
from agent_relay.core import Relay, RelayError
from agent_relay.legacy import JobBridge, route


class LegacyIntegration(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        env = patch.dict(os.environ, GROK_WEBHOOK_URL="https://fake.invalid/hook",
                         GROK_WEBHOOK_KEY="fixture", CODEX_JOB_TIMEOUT_SECONDS="10")
        env.start()
        self.addCleanup(env.stop)
        self.packets = []
        self.queued = queue.Queue()

        def fake_post(url, packet, headers):
            self.packets.append(packet)
            return 202, b""

        class ObservableBridge(JobBridge):
            def send(inner, sender, args, **kwargs):
                result = super().send(sender, args, **kwargs)
                if sender == "dot":
                    self.queued.put(result["conversation_id"])
                return result

        self.old = ObservableBridge(root / "old.db", "https://test.invalid",
                                    "a" * 48, "b" * 48, fake_post)
        self.addCleanup(self.old.db.close)
        self.key = secrets.token_urlsafe(32)
        self.other_key = secrets.token_urlsafe(32)
        self.config = {"agents": {
            "sender": {"token": self.key, "allow": ["target"]},
            "other": {"token": self.other_key, "allow": ["target"]},
            "target": {"adapter": "legacy"},
        }}
        self.path = root / "relay.db"
        self.open_relay()

    def open_relay(self):
        self.relay = Relay(self.config, self.path, adapters={"legacy": self.old})
        self.addCleanup(self.relay.close)
        self.old.attach(self.relay)

    def send(self, session):
        return self.relay.call(self.key, "send_message", {
            "to": "target", "require_auto": True, "session": session,
            "request_id": "once", "text": "same question"})["task_id"]

    def deliver(self, tid):
        self.assertEqual(self.queued.get(timeout=3), route(tid))
        self.assertTrue(self.old.dispatch_one())
        packet = self.packets[-1]
        self.assertEqual(packet["conversation_id"], route(tid))
        self.assertEqual(packet["recipient"], "grok")
        self.assertEqual(packet["text"], "same question")
        token = packet["callback_url"].rsplit("/", 1)[1]
        self.assertTrue(self.old.callback(token, {"action": "claim"})["claimed"])
        return token

    def answer(self, token, text, outcome=None):
        args = {"action": "reply", "text": text, "final": False}
        if outcome:
            args["outcome"] = outcome
        self.old.callback(token, args)

    def receive(self, tid, session, key=None):
        return self.relay.call(key or self.key, "receive_message",
                               {"task_id": tid, "session": session})

    def test_original_and_relay_jobs_finish_in_reverse_without_crossing(self):
        # A pre-existing job has its own pickup. It must survive the relay round.
        old_cid = "cx3." + "1"*24 + "." + "2"*24
        self.old.send("dot", {"conversation_id": old_cid, "message_id": old_cid + ".1",
                              "text": "existing"})
        self.queued.get(timeout=3)
        self.old.dispatch_one()
        old_token = self.packets[-1]["callback_url"].rsplit("/", 1)[1]
        self.old.callback(old_token, {"action": "claim"})
        a = self.send("chat-a")
        one = self.deliver(a)
        b = self.send("chat-b")
        two = self.deliver(b)
        self.assertNotEqual(a, b)
        self.assertEqual(self.send("chat-b"), b)
        self.answer(two, "second, more?", "ready")
        self.answer(old_token, "existing reply", "ready")
        self.answer(one, "first", "ready")
        # No client reads while the Bot replies. Close waits for the commits.
        self.relay.close()
        self.assertEqual(len(self.packets), 3)
        self.assertFalse(self.old.dispatch_one())
        self.assertFalse(self.old.receive("dot")["claimed"])
        for tid in (a, b):
            self.assertEqual(self.old.history(route(tid))["conversation"]["state"], "completed")
        original = self.old.claim("codex:" + "1"*24, "reply-" + old_cid + ".1")
        self.assertEqual(original["text"], "existing reply")
        self.open_relay()
        with self.assertRaises(RelayError):
            self.receive(a, "chat-b")
        with self.assertRaises(RelayError):
            self.receive(b, "chat-b", self.other_key)
        self.assertEqual(self.receive(a, "chat-a")["result"], "first")
        self.assertEqual(self.receive(b, "chat-b")["result"], "second, more?")

    def test_classification_and_unknown_never_prompt_a_followup(self):
        tasks = []
        for name in ("failed", "needs_input", "unclassified"):
            tid = self.send(name)
            token = self.deliver(tid)
            self.answer(token, "question?", None if name == "unclassified" else name)
            tasks.append(tid)
        self.relay.close()
        self.open_relay()
        self.assertEqual(self.receive(tasks[0], "failed")["status"], "failed")
        self.assertEqual(self.receive(tasks[1], "needs_input")["status"], "input_required")
        self.assertIsNone(self.receive(tasks[2], "unclassified")["result"])
        self.assertEqual(self.receive(tasks[2], "unclassified")["status"], "unknown")
        self.assertEqual(self.old.history(route(tasks[1]))["conversation"]["state"], "stopped")
        unclassified = self.old.history(route(tasks[2]))["messages"][-1]
        self.assertEqual(unclassified["status"], "awaiting_pickup")
        self.assertFalse(self.old.dispatch_one())
        self.assertEqual(len(self.packets), 3)

    def test_shutdown_with_outstanding_work_never_sends_again(self):
        task = self.send("late")
        tok = self.deliver(task)
        self.relay.close()
        self.answer(tok, "late", "ready")
        self.open_relay()
        self.assertEqual(self.send("late"), task)
        self.assertEqual(self.receive(task, "late")["result"], "late")
        self.assertEqual(self.old.history(route(task))["messages"][-1]["status"], "completed")
        self.assertFalse(self.old.dispatch_one())
        self.assertEqual(len(self.packets), 1)

    def test_no_blocked_workers_and_recovery_before_a_late_callback(self):
        # More jobs than executor slots. None of the Bot replies have arrived.
        jobs = []
        for index in range(8):
            tid = self.send(str(index))
            jobs.append((tid, self.deliver(tid)))
        self.relay.close()
        self.open_relay()
        for i in reversed(range(len(jobs))):
            tid, token = jobs[i]
            self.answer(token, str(i), "ready")
            self.assertEqual(self.receive(tid, str(i))["result"], str(i))
        self.assertFalse(self.old.dispatch_one())

    def test_failure_and_stop_are_final(self):
        tid = self.send("failed")
        self.queued.get(timeout=3)
        with patch.object(self.old, "post", return_value=(400, b"")):
            self.assertTrue(self.old.dispatch_one())
        self.assertEqual(self.receive(tid, "failed")["status"], "failed")
        tid = self.send("stopped")
        self.deliver(tid)
        self.old.stop(route(tid))
        self.assertEqual(self.receive(tid, "stopped")["status"], "failed")

    def test_revoked_queue_cannot_leak_through_restart_or_rollback(self):
        disabled = deepcopy(self.config)
        disabled["agents"]["sender"]["allow"] = []
        for mode in ("live", "restart"):
            tid = self.send(mode)
            cid = self.queued.get(timeout=3)
            self.assertEqual(route(tid), cid)
            # An old-version worker cannot mistake the held job for its own.
            self.assertIsNone(bridge.Bridge._next_delivery(self.old, float("inf")))
            if mode == "live":
                self.relay.reconfigure(disabled)
            else:
                self.relay.close()
                with patch.object(self, "config", disabled):
                    self.open_relay()
            self.old.dispatch_one()
            self.assertEqual(self.packets, [])
            self.assertEqual(self.old.history(cid)["messages"][0]["status"], "failed")
            self.relay.reconfigure(self.config)
            self.assertEqual(self.receive(tid, mode)["status"], "failed")

    def test_stored_receipt_recovery_does_not_create_a_continuation(self):
        tid = self.send("gap")
        token = self.deliver(tid)
        with patch.object(self.old, "on_stored", side_effect=sqlite3.OperationalError):
            self.answer(token, "please clarify", "needs_input")
        self.assertEqual(self.receive(tid, "gap")["status"], "input_required")
        self.relay.close()
        self.open_relay()
        old = self.old.history(route(tid))
        self.assertEqual(old["conversation"]["state"], "stopped")
        self.assertEqual(old["messages"][-1]["status"], "completed")
        self.assertEqual(len(self.packets), 1)

    def test_no_pickup_until_reauthorized(self):
        tid = self.send("revoke")
        token = self.deliver(tid)
        disabled = deepcopy(self.config)
        disabled["agents"]["sender"]["allow"] = []
        self.relay.reconfigure(disabled)
        self.answer(token, "delivered after revocation", "ready")
        self.assertEqual(self.old.history(route(tid))["messages"][-1]["status"], "awaiting_pickup")
        with self.assertRaises(RelayError):
            self.receive(tid, "revoke")
        self.relay.reconfigure(self.config)
        self.assertEqual(self.receive(tid, "revoke")["result"], "delivered after revocation")
        self.assertEqual(len(self.packets), 1)
