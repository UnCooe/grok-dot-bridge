"""Opt-in host for the original service and the local relay in ONE process.

Only this module knows the legacy owner API. The generic relay has a separate
database and identities, and never gets access to owner tools or credentials.
"""
from __future__ import annotations

import argparse
import hashlib
import os
from pathlib import Path
import sqlite3
import time

import bridge
from .config import RelayError, parse_json


def route(task_id: str) -> str:
    """A private namespace for relay-issued IDs, unrelated to client session IDs."""
    suffix = hashlib.sha256(("agent-relay/cx3/" + task_id).encode()).hexdigest()
    return f"cx3.{suffix[:24]}.{suffix[24:48]}"


class JobBridge(bridge.Bridge):
    """Use the legacy callback as the wakeup, including after a restart."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._relay = None
        self._waiting = {}
        self._failed = set()

    def attach(self, relay):
        # Run before accepting work. Reconcile known deliveries, never enqueue here.
        self._relay = relay
        self.on_policy_change()

    def on_policy_change(self):
        with self.lock:
            self._waiting.clear()
            # A crash can leave a durable result with a still-open receipt.
            for tid in self._relay.stored_ids(self):
                self.on_stored({"task_id": tid})
            for task in self._relay.unsettled(self):
                tid = task["task_id"]
                cid = route(tid)
                job = self.history(cid).get("job")
                if job:
                    self._waiting[cid] = (tid, job["execution_expires"])
                    self._reconcile(cid)
                elif task["status"] == "waiting":
                    self._relay.settle(self, tid, {"status": "unknown"})

    def __call__(self, task):
        """Submit once and free the dispatch worker immediately."""
        tid = task["task_id"]
        cid = route(tid)
        with self.lock:
            if self._relay is None or self.message(cid + ".1"):
                return {"status": "unknown"}
            if self._relay.adapter_status(self, tid) != "dispatching":
                return {"status": "failed", "result": "Route unavailable."}
            # This trusted, in-process owner entry turns the exact cx3 pair
            # into a dedicated address. No client ever receives a Dot token.
            try:
                self.send("dot", {"conversation_id": cid, "message_id": cid + ".1",
                                  "text": task["text"]}, relay_queued=True)
            except bridge.Rejected:
                return {"status": "failed", "result": "Legacy request rejected."}
            self._waiting[cid] = (tid, time.time() + self.job_timeout)
        return {"status": "waiting"}

    def _answer(self, cid):
        state = self.history(cid)
        if state["conversation"]["state"] in ("stopped", "failed"):
            return {"status": "failed", "result": "Legacy job stopped or failed."}
        if state["conversation"]["state"] != "active":
            return {"status": "unknown"}
        messages = state["messages"]
        if len(messages) == 1:
            return None
        if len(messages) != 2 or not bridge.is_job_result(messages[1]):
            return {"status": "unknown"}
        receipt = messages[1]
        status = {"ready": "completed", "needs_input": "input_required",
                  "failed": "failed"}.get(receipt["outcome"])
        if not status:
            # Leave unclassified content unclaimed for the owner.
            return {"status": "unknown"}
        if receipt["status"] == "awaiting_pickup":
            result = self.claim(bridge.codex_address(cid), "reply-" + cid + ".1")
            if not result.get("claimed"):
                return {"status": "unknown"}
        elif receipt["status"] == "agent_processing":
            # The previous process may have died between claim and relay commit.
            result = self.history(cid, include_claimed_result=True)["messages"][1]
        else:
            return {"status": "unknown"}
        return {"status": status, "result": result["text"]}

    def _reconcile(self, cid):
        with self.lock:
            item = self._waiting.get(cid)
            if item is None:
                return
            try:
                if self._relay.adapter_status(self, item[0]) not in ("dispatching", "waiting", "unknown"):
                    return
                answer = self._answer(cid)
                if answer is not None:
                    self._relay.settle(self, item[0], answer)
                    self._waiting.pop(cid, None)
            except (bridge.Rejected, RelayError, sqlite3.Error) as exc:
                # The original callback has committed. A relay problem must not
                # trick the Bot into retrying it. Keep its receipt recoverable.
                self._waiting.pop(cid, None)
                print("Legacy reconciliation deferred:", type(exc).__name__, flush=True)

    def callback(self, token, args):
        result = super().callback(token, args)
        if result and args.get("action") == "reply":
            self._reconcile(result["conversation_id"])
        return result

    def stop(self, cid):
        result = super().stop(cid)
        self._reconcile(cid)
        return result

    def fail_delivery(self, row, error):
        super().fail_delivery(row, error)
        # This runs inside the original transaction. Wait for it to commit.
        if row["conversation_id"] in self._waiting:
            self._failed.add(row["conversation_id"])

    def _next_delivery(self, now):
        # The old queue is durable. Revalidate just before its dispatch
        # transaction, including if the process restarted with a new policy.
        row = self.db.execute("""SELECT * FROM messages WHERE status IN ('queued','relay_queued')
                              AND next_attempt<=? ORDER BY rowid LIMIT 1""", (now,)).fetchone()
        if row and row["status"] == "relay_queued":
            item = self._waiting.get(row["conversation_id"])
            if not item or self._relay.adapter_status(self, item[0]) not in ("dispatching", "waiting"):
                self.fail_delivery(row, "Route unavailable")
                return None
        return row

    def dispatch_one(self):
        sent = super().dispatch_one()
        with self.lock:
            now = time.time()
            due = self._failed.union(cid for cid, (_, ends) in self._waiting.items() if ends <= now)
            self._failed.clear()
        for cid in due:
            self._reconcile(cid)
        return sent

    def on_stored(self, task):
        """Close a claimed receipt only AFTER the relay commits its copy."""
        cid = route(task["task_id"])
        mid = "reply-" + cid + ".1"
        with self.lock:
            self._waiting.pop(cid, None)
            receipt = self.message(mid)
            if receipt and receipt["status"] == "agent_processing" and bridge.is_job_result(receipt):
                self.finish(bridge.codex_address(cid), mid, close_continuation=True)


def main():
    from . import Relay, make_server
    import threading
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    bridge.load_env()
    original = Path(os.getenv("DB_PATH", "data/bridge.sqlite3"))
    if (original.resolve() == args.db.resolve() or
            (args.db.exists() and original.exists() and args.db.samefile(original))):
        parser.error("Use separate legacy and relay database files.")
    config = parse_json(args.config.read_bytes())
    host = bridge.configured_bridge(JobBridge)
    with Relay(config, args.db, adapters={"legacy": host}) as relay:
        host.attach(relay)
        server = make_server(relay, port=args.port)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            bridge.serve(host)
        finally:
            server.shutdown()
            server.server_close()
            worker.join()


if __name__ == "__main__":
    main()
