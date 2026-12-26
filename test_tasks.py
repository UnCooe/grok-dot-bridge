"""Public contracts for the read-only task inventory, against a local bridge."""
from copy import deepcopy
from contextlib import contextmanager
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from bridge import Bridge
from test_subscription import PLAN, sub

SCRIPT = Path(__file__).parent / "skills/grok-x-research/scripts/tasks.py"
spec = importlib.util.spec_from_file_location("tasks", SCRIPT)
tasks = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tasks)
route = tasks.route


def metadata(data):
    keys = set("route mode recipient conversation messages id state expires conversation_id sender reply_to "
               "final status received_at outcome job execution_expires pickup_expires parent_conversation_id "
               "child_conversation_id".split())
    if isinstance(data, dict):
        return {k:metadata(v) for k,v in data.items() if k in keys}
    if isinstance(data, list):
        return [metadata(i) for i in data]
    return data


class TaskTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        env = patch.dict(os.environ, LOCALAPPDATA=tmp.name, CODEX_THREAD_ID="first-private-chat",
                         GROK_WEBHOOK_URL="https://bot.example/send", GROK_WEBHOOK_KEY="not-real")
        env.start()
        self.addCleanup(env.stop)
        self.posts = []

        def fake(url, data, headers):
            self.posts.append(data)
            return 200,b""

        self.bridge = Bridge(str(self.root/"test.sqlite3"),"https://bridge.example","a"*48,"g"*48,fake)
        self.addCleanup(self.bridge.db.close)
        self.folder = route.location()[1]

    def snapshot(self):
        return {p.relative_to(self.root): p.read_bytes() if p.is_file() else None
                for p in (self.root/"Codex").rglob("*")}

    @contextmanager
    def readonly(self):
        old = self.snapshot()
        posts = len(self.posts)
        yield
        self.assertEqual(self.snapshot(), old)
        self.assertEqual(len(self.posts), posts)

    def cli(self,*args,data=None,ok=True):
        raw = data if isinstance(data,bytes) else json.dumps(data).encode()
        proc = subprocess.run([sys.executable,"-I","-B",str(SCRIPT),*args], input=raw,
                              capture_output=True,timeout=10)
        self.assertNotIn(b"private",proc.stdout+proc.stderr)
        if ok:
            self.assertEqual(proc.returncode,0,proc.stderr)
            return json.loads(proc.stdout)
        self.assertNotEqual(proc.returncode,0)
        self.assertEqual(proc.stdout,b"")

    def send(self,info):
        cid = info["conversation_id"]
        if info.get("mode"):
            self.assertEqual(route.decide("preflight",cid,self.bridge.history(cid))["action"],"send")
        self.bridge.send("dot",dict(conversation_id=cid,message_id=info["message_id"],
                                    text="private question",reply_to=info["reply_to"]))
        self.assertTrue(self.bridge.dispatch_one())
        return cid

    def reply(self,outcome=None,final=False):
        token = self.posts[-1]["callback_url"].split("/")[-1]
        self.bridge.callback(token,dict(action="claim"))
        reply = dict(action="reply",text="private answer",final=final)
        if outcome:
            reply["outcome"] = outcome
        self.bridge.callback(token,reply)

    def details(self,cid,op="inspect"):
        return tasks.manage(op,cid,approved=op=="cancel",data=metadata(self.bridge.history(cid)))

    def parent(self):
        info = route.job("new",conditional=True)
        cid = self.send(info)
        self.reply("needs_input")
        route.decide("inspect",cid,self.bridge.history(cid))
        receipt = self.bridge.claim(info["address"],info["expected_reply_id"])
        self.assertEqual(route.decide("claimed",cid,receipt)["action"],"ask")
        self.bridge.finish(info["address"],info["expected_reply_id"])
        return cid

    def subscribe(self):
        plan = dict(account="private_account", keyword="private search", interval_minutes=1,
                    until=int(time.time())+600, max_checks=3)
        sid = sub.run("create",approved=True,data=plan)["sid"]
        sub.run("bind",sid,plan=PLAN)
        with patch.object(time,"time",return_value=time.time()+61):
            cid = sub.run("tick",sid,plan=PLAN)["conversation_id"]
        return sid,cid

    def test_empty_and_missing_identity_do_not_create_state(self):
        with self.readonly():
            self.assertEqual(self.cli("list")["tasks"],[])
            self.cli("summary",ok=False)
            self.cli("summary","--appro",ok=False)
            self.cli("show","private-id",ok=False)
            self.assertEqual(self.cli("summary","--approved")["total"],0)
            with patch.dict(os.environ,CODEX_THREAD_ID=""):
                self.cli("list",ok=False)
        self.assertFalse((self.root/"Codex").exists())

    def test_three_kinds_unverified_until_checked_and_same_suffix(self):
        a = route.job("new")["conversation_id"]
        b = route.job("new",long_job=True)["conversation_id"]
        c = route.job("new",conditional=True)["conversation_id"]
        collision = a[:-24] + ("1" if a[-24] != "1" else "2") + a[-23:]
        (self.folder/collision).touch()
        with self.readonly():
            data = self.cli("list")
            self.assertEqual({it["kind"] for it in data["tasks"]},{"short","long","conditional"})
            self.assertEqual(len({it["label"] for it in data["tasks"]}),4)
            self.assertTrue(all(it["state"]=="handle" for it in data["tasks"]))
            self.cli("show",a[-8:],ok=False)
            for cid in (a,b,c):
                self.assertEqual(self.details(cid)["state"],"empty")
                self.assertEqual(self.details(cid,"cancel")["action"],"none")

    def test_short_four_messages_and_no_replay(self):
        info = route.job("new")
        cid = self.send(info)
        self.reply()
        with self.readonly():
            hist = self.bridge.history(cid)
            self.assertEqual(self.cli("inspect",cid,data=metadata(hist))["group"],"codex")
            self.assertEqual(self.details(cid,"cancel")["conversation_id"],cid)
        self.bridge.claim(info["address"],info["expected_reply_id"])
        self.assertEqual(self.details(cid)["state"],"claimed")
        info = route.job("check",cid,turn=2)
        self.send(info)
        self.reply(final=True)
        self.bridge.claim(info["address"],info["expected_reply_id"])
        self.bridge.finish(info["address"],info["expected_reply_id"])
        result = self.details(cid)
        self.assertEqual((result["state"],result["requests"],result["replies"]),("completed",2,2))
        self.assertEqual(self.details(cid,"cancel")["action"],"none")
        for bad in (0,1,2,3):
            hist = self.bridge.history(cid)
            hist["messages"][bad]["reply_to"] = "private-wrong-link"
            with self.assertRaises(ValueError):
                tasks.manage("cancel",cid,True,hist)

    def test_inspection_before_claim_never_records_a_snapshot(self):
        info = route.job("new",conditional=True)
        cid = self.send(info)
        self.assertEqual(self.details(cid)["group"],"grok")
        self.reply("ready")
        with self.readonly():
            checked = self.details(cid)
            self.assertEqual((checked["outcome"],checked["group"]),("ready","codex"))
            self.assertFalse((self.folder/(cid+".ready")).exists())
        self.bridge.claim(info["address"],info["expected_reply_id"])
        with self.readonly():
            self.assertEqual(self.details(cid)["next"],"verify_receipt")
            self.assertFalse((self.folder/(cid+".taken")).exists())

    def test_review_is_keyed_not_positional_and_ignores_unknown_ids(self):
        first = self.send(route.job("new",long_job=True))
        self.reply()
        second = self.send(route.job("new",conditional=True))
        third = route.job("new")["conversation_id"]
        fourth = route.job("new")["conversation_id"]
        data = {third:metadata(self.bridge.history(first)),second:metadata(self.bridge.history(second)),
                first:metadata(self.bridge.history(first)), "private-unknown-id": {}}
        with self.readonly():
            result = self.cli("review",data=data)
            self.assertEqual(result["groups"],{"grok":1,"codex":1,"review":2})
            self.assertEqual(result["ignored"],1)
            self.assertEqual((result["requests_verified"], result["replies_verified"]),(2,1))
            rows = {it["id"]:it for it in result["tasks"]}
            for cid in (third,fourth):
                self.assertEqual(rows[cid]["state"],"unverified")
            self.assertEqual(rows[first]["state"],"awaiting_pickup")
            self.assertEqual(rows[second]["state"],"waiting")

    def test_deadline_is_not_a_schedule_and_delivery_unknown_never_resends(self):
        cid = self.send(route.job("new",long_job=True))
        hist = self.bridge.history(cid)
        route.decide("watch",cid,hist,until=int(time.time())+60)
        hist["messages"][0]["status"] = "delivery_unknown"
        with self.readonly():
            result = tasks.manage("inspect",cid,data=hist)
            self.assertEqual(result["state"],"delivery_unknown")
            self.assertEqual(result["next"],"wait_same_id")
            self.assertFalse(result["watch_elapsed"])
            with patch.object(time,"time",return_value=time.time()+120):
                self.assertTrue(tasks.manage("inspect",cid,data=hist)["watch_elapsed"])
                self.assertEqual(tasks.manage("inspect",cid,data=hist)["state"],"delivery_unknown")

    def test_cancel_requires_exact_fresh_identity_and_leaves_data_intact(self):
        cid = self.send(route.job("new",conditional=True))
        hist = metadata(self.bridge.history(cid))
        with self.readonly():
            self.cli("cancel",cid,data=hist,ok=False)
            self.cli("cancel",cid,"--approved",data=b'{"id":1,"id":2}',ok=False)
            self.cli("cancel",cid,"--approved",data=b" "*65537,ok=False)
            for part,key in [("route","recipient"),("route","mode"),("conversation","id"),
                             ("job","parent_conversation_id"),("job","child_conversation_id")]:
                bad = deepcopy(hist)
                bad[part][key] = "private-bad"
                self.cli("cancel",cid,"--approved",data=bad,ok=False)
            got = self.cli("cancel",cid,"--approved",data=hist)
            self.assertEqual((got["action"],got["conversation_id"]),("stop_conversation",cid))
            self.assertEqual(self.bridge.history(cid)["conversation"]["state"],"active")
        self.bridge.stop(cid)
        self.assertEqual(self.details(cid)["state"],"stopped")
        self.assertEqual(self.details(cid,"cancel")["action"],"none")

    def test_parent_and_child_cancellations_are_independent(self):
        cid = self.parent()
        self.assertEqual(self.details(cid)["group"],"user")
        self.assertEqual(self.details(cid,"cancel")["action"],"stop_conversation")
        child = route.decide("followup",cid,self.bridge.history(cid),approved=True)
        self.assertEqual(self.details(cid,"cancel")["action"],"none")
        kid = self.send(child)
        self.assertEqual(self.details(cid)["child_id"],kid)
        self.assertEqual(self.details(kid)["parent_id"],cid)
        self.assertEqual(self.details(cid)["next"],"check_child")
        self.assertEqual(self.details(kid,"cancel")["conversation_id"],kid)
        self.bridge.stop(kid)
        route.job("done",kid)
        self.assertEqual(self.details(cid,"cancel")["action"],"none")
        other = self.parent()
        self.bridge.stop(other)
        self.assertEqual(self.details(other)["state"],"stopped")

    def test_subscription_owns_inflight_even_during_cleanup(self):
        sid,cid = self.subscribe()
        with self.readonly():
            result = self.cli("list")
            self.assertEqual(result["total"],1)
            item, = result["tasks"]
            self.assertEqual((item["id"],item["conversation_id"],item["checks"]),(sid,cid,1))
            self.assertEqual(item["max_checks"],3)
            self.assertEqual(self.cli("cancel",sid,"--approved")["action"],"cancel_subscription")
            self.cli("show",cid,ok=False)
            self.cli("cancel",cid,"--approved",data=metadata(self.bridge.history(cid)),ok=False)
        sub.run("cancel",sid)
        self.assertEqual(self.cli("cancel",sid,"--approved")["action"],"none")
        sub.run("clean",sid,removed=True)
        with self.readonly():
            self.assertEqual(self.cli("show",cid)["state"],"closed")
            self.cli("cancel",cid,"--approved",data=metadata(self.bridge.history(cid)),ok=False)

    def test_read_old_subscription_and_visible_expiry_without_upgrading(self):
        sid,cid = self.subscribe()
        with sub.transaction(sid) as state:
            state.pop("stats",None)
            state.pop("overlap_minutes",None)
            end = state["until"]
        with self.readonly(),patch.object(time,"time",return_value=end):
            row = tasks.manage("show",sid)
            self.assertEqual((row["state"],row["conversation_id"]),("expired",cid))
            self.assertNotIn("settled_checks",row)
            self.assertFalse((self.folder/(cid+".closed")).exists())

    def test_explicit_summary_is_counts_only_and_operations_are_local(self):
        first = route.job("new")["conversation_id"]
        sid,cid = self.subscribe()
        with patch.dict(os.environ,CODEX_THREAD_ID="second-private-chat"):
            second = route.job("new",long_job=True)["conversation_id"]
            with self.readonly():
                self.assertEqual(self.cli("list")["total"],1)
                for key in (first,sid,cid):
                    self.cli("show",key,ok=False)
                    self.cli("cancel",key,"--approved",data={},ok=False)
                summary = self.cli("summary","--approved")
                self.assertEqual(summary["counts"],dict(short=1,long=1,conditional=0,subscription=1))
                self.assertEqual((summary["checks_reserved"],summary["total"]),(1,3))
                for value in (first,sid,cid,second,PLAN):
                    self.assertNotIn(value.split(".")[-1],json.dumps(summary))
                for count in (*summary["counts"].values(),*(v for k,v in summary.items() if k!="counts")):
                    self.assertIs(type(count),int)

    def test_conflicting_claim_metadata_cannot_drive_action(self):
        cid = self.parent()
        data = self.bridge.history(cid)
        data["messages"][1]["outcome"] = "ready"
        with self.assertRaises(ValueError):
            tasks.manage("cancel",cid,True,data)
        (self.folder/(cid+".ready")).write_text("{")
        self.assertEqual(self.cli("show",cid)["state"],"unverified")
        self.cli("cancel",cid,"--approved",data=metadata(self.bridge.history(cid)),ok=False)

    def test_damaged_subscription_database_does_not_unmask_job(self):
        _,cid = self.subscribe()
        db = self.folder/"subscriptions.sqlite3"
        with sqlite3.connect(db) as locked:
            locked.execute("BEGIN EXCLUSIVE")
            self.cli("list",ok=False)
            self.cli("show",cid,ok=False)
            locked.rollback()
        locked.close()
        db.write_bytes(b"corrupt")
        with self.readonly():
            self.cli("list",ok=False)
            self.cli("cancel",cid,"--approved",data=metadata(self.bridge.history(cid)),ok=False)
            self.assertEqual(self.cli("summary","--approved")["unreadable_chats"],1)

    def test_uncommitted_subscription_reservation_is_never_actionable(self):
        plan = dict(account="Example",interval_minutes=1,until=int(time.time())+600,max_checks=3)
        sid = sub.run("create",approved=True,data=plan)["sid"]
        sub.run("bind",sid,plan=PLAN)
        with sub.transaction(sid) as state:
            cid = sub.tick(state,PLAN,time.time()+61)["conversation_id"]
            self.assertEqual(tasks.manage("show",cid)["state"],"unverified")
            self.assertEqual(tasks.manage("summary",approved=True)["unverified"],1)
            with self.assertRaises(ValueError):
                self.details(cid,"cancel")
        self.assertEqual(tasks.manage("list")["total"],1)


if __name__ == "__main__":
    unittest.main()
