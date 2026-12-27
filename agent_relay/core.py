"""Durable one-request/one-answer relay for a single owner's agents."""
from __future__ import annotations

import hashlib
import sqlite3
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

from . import a2a
from .config import Agent, Policy, RelayError


_SCHEMA = """
CREATE TABLE IF NOT EXISTS relay_tasks (
    task_id TEXT PRIMARY KEY,
    sender TEXT NOT NULL,
    session TEXT NOT NULL,
    request_id TEXT NOT NULL,
    recipient TEXT NOT NULL,
    route TEXT NOT NULL,
    require_auto INTEGER NOT NULL,
    text TEXT NOT NULL,
    status TEXT NOT NULL,
    result TEXT,
    remote_task_id TEXT,
    created_at REAL NOT NULL,
    started_at REAL,
    completed_at REAL,
    read_at REAL,
    checks INTEGER NOT NULL DEFAULT 0,
    next_check REAL NOT NULL DEFAULT 0,
    UNIQUE(sender, session, request_id)
);
CREATE INDEX IF NOT EXISTS relay_pending ON relay_tasks(recipient, status, created_at);
CREATE INDEX IF NOT EXISTS relay_working ON relay_tasks(status, next_check);
CREATE UNIQUE INDEX IF NOT EXISTS relay_remote ON relay_tasks(route, remote_task_id)
    WHERE remote_task_id IS NOT NULL;
"""

OUTCOMES = ("completed", "failed", "input_required")
MAX_TEXT = 16384
MAX_RESULT = 65536
CHECK_DELAYS = (1, 2, 4, 8, 15, 30, 60, 120, 240, 300, 300, 300)


def _string(value, limit=128):
    if not isinstance(value, str) or not value.strip() or len(value) > limit or "\x00" in value:
        raise RelayError("invalid_argument")
    try:
        value.encode("utf-8")
    except UnicodeError:
        raise RelayError("invalid_argument") from None
    return value


def _route(agent: Agent) -> str:
    if agent.a2a_url:
        # Different tenants can serve the same task ID at the same URL.
        # A credential change pauses previous work rather than silently
        # fetching it as a different principal. Never persist the bearer.
        scope = agent.a2a_url + "\0" + (agent.a2a_token or "")
        return "a2a:" + hashlib.sha256(scope.encode()).hexdigest()
    return "adapter:" + agent.adapter if agent.adapter else "mailbox"


def _task(row):
    # Never disclose request ids, session selectors, credentials or route details.
    return {"from": row["sender"], "to": row["recipient"], **{
        key: row[key] for key in ("task_id", "text", "status", "result", "remote_task_id",
                                  "created_at", "started_at", "completed_at", "read_at")}}


def _receipt(row, duplicate):
    # A send response is a receipt, even if a previous attempt already finished.
    return {"task_id": row["task_id"], "from": row["sender"], "to": row["recipient"],
            "created_at": row["created_at"], "status": row["status"], "duplicate": duplicate}


def _outcome(answer, *, a2a_result):
    if isinstance(answer, str):
        answer = {"status": "completed", "result": answer}
    state = answer["status"]
    rid = answer.get("remote_task_id") if a2a_result else None
    if rid is not None:
        _string(rid, 256)
    if state == "working" and rid:
        return state, None, rid
    if state not in OUTCOMES:
        raise ValueError("Adapter did not confirm an outcome")
    return state, _string(answer["result"], MAX_RESULT), rid


class Relay:
    """One instance owns one SQLite file. Release the DB lock before external calls."""

    def __init__(self, config: dict, db_path, *, adapters=None, check_delays=CHECK_DELAYS):
        self._adapters = dict(adapters or {})
        self._policy = Policy(config, self._adapters)
        self._lock = threading.RLock()
        self._wake = threading.Condition(self._lock)
        self._delays = tuple(check_delays)
        if len(self._delays) > 64 or any(not 0.01 <= d <= 3600 for d in self._delays):
            raise ValueError("Invalid reconciliation delays")
        self._closed = False
        self._refreshing = set()
        db = self._db = sqlite3.connect(db_path, timeout=1, check_same_thread=False)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA locking_mode=EXCLUSIVE")
            db.execute("PRAGMA synchronous=FULL")
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if tables - {"relay_tasks"}:
                raise ValueError("Use a separate relay database")
            db.executescript(_SCHEMA)
            with db:
                # Delivery may already have taken effect. Never replay an in-flight send.
                db.execute("UPDATE relay_tasks SET status='unknown' WHERE status='dispatching'")
                self._pending = db.execute("""SELECT task_id FROM relay_tasks
                                              WHERE status='accepted' AND route!='mailbox'""").fetchall()
        except BaseException:
            db.close()
            raise
        self._pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="relay")
        self._monitor = threading.Thread(target=self._watch, name="relay-checks", daemon=True)
        self._monitor.start()

    def start_pending(self):
        """Start previously committed, never-attempted work once the host is ready."""
        with self._lock:
            if self._closed:
                raise RelayError("closed")
            for task in self._pending:
                self._pool.submit(self._run, task["task_id"])
            self._pending.clear()

    def close(self):
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._wake.notify()
        self._monitor.join()
        self._pool.shutdown(wait=True)
        with self._lock:
            self._db.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def reconfigure(self, config: dict):
        policy = Policy(config, self._adapters)
        with self._lock:
            self._policy = policy
            self._wake.notify()
        # Reconcile receipt ownership after changing policy. Never hold the
        # relay lock while entering another component's transaction.
        for adapter in self._adapters.values():
            if hasattr(adapter, "on_policy_change"):
                adapter.on_policy_change()

    def identify(self, token: str) -> str:
        with self._lock:
            if self._closed:
                raise RelayError("closed")
            return self._policy.identify(token)

    def call(self, token: str, name: str, arguments: dict) -> dict:
        with self._lock:
            actor = self.identify(token)
            if not isinstance(arguments, dict):
                raise RelayError("invalid_argument")
            args = dict(arguments)
            if name == "list_agents" and not args:
                return {"agents": [{"id": target, "auto": self._policy.agents[target].auto}
                                   for target in sorted(self._policy.agents[actor].allow)]}
            if name in ("send_message", "receive_message"):
                session = _string(args.pop("session")) if "session" in args else ""
                if name == "send_message" and args.keys() <= {"to", "text", "request_id", "require_auto"}:
                    return self._send(actor, session, args)
                if name == "receive_message" and (not args or set(args) in ({"task_id"}, {"request_id"})):
                    return self._receive(actor, session, args)
            if name == "reply_message" and args.keys() <= {"task_id", "text", "status"}:
                return self._reply(actor, args)
            raise RelayError("invalid_argument")

    def _get(self, task_id):
        return self._db.execute("SELECT * FROM relay_tasks WHERE task_id=?", (task_id,)).fetchone()

    def _find(self, actor, session, key):
        return self._db.execute("""SELECT * FROM relay_tasks WHERE sender=? AND session=?
                                   AND request_id=?""", (actor, session, key)).fetchone()

    def _permitted(self, row):
        return (row is not None and self._policy.permits(row["sender"], row["recipient"])
                and row["route"] == _route(self._policy.agents[row["recipient"]]))

    def _owned(self, adapter, row):
        if not self._permitted(row) or adapter is None:
            return False
        name = self._policy.agents[row["recipient"]].adapter
        return name is not None and self._adapters[name] is adapter

    def unsettled(self, adapter):
        """Private adapter recovery API. Never re-send tasks returned here."""
        with self._lock:
            if self._closed:
                raise RelayError("closed")
            rows = self._db.execute("""SELECT * FROM relay_tasks
                                       WHERE status IN ('dispatching','waiting','unknown')""")
            return [_task(row) for row in rows if self._owned(adapter, row)]

    def adapter_status(self, adapter, task_id):
        """Check current authority at final dispatch, not just at enqueue time."""
        with self._lock:
            if self._closed:
                return None
            row = self._get(task_id)
            return row["status"] if self._owned(adapter, row) else None

    def stored_ids(self, adapter):
        """Recovery after a crash between committing a result and acknowledging it."""
        with self._lock:
            if self._closed:
                raise RelayError("closed")
            rows = self._db.execute("""SELECT task_id, sender, recipient, route FROM relay_tasks
                                      WHERE route LIKE 'adapter:%' AND completed_at IS NOT NULL""")
            return [row["task_id"] for row in rows if self._owned(adapter, row)]

    def settle(self, adapter, task_id, answer):
        """Finalize a verified external callback without letting a later return overwrite it."""
        with self._lock:
            if self._closed:
                raise RelayError("closed")
            row = self._get(_string(task_id))
            if not self._owned(adapter, row):
                raise RelayError("not_found")
            if isinstance(answer, dict) and answer.get("status") == "unknown":
                if row["status"] not in ("dispatching", "waiting", "unknown"):
                    raise RelayError("reply_conflict")
                with self._db:
                    self._db.execute("UPDATE relay_tasks SET status='unknown' WHERE task_id=?", (task_id,))
                return _task(self._get(task_id))
            try:
                state, value, _ = _outcome(answer, a2a_result=False)
            except (ValueError, KeyError, TypeError):
                raise RelayError("invalid_argument") from None
            if row["status"] not in ("dispatching", "waiting", "unknown"):
                if (row["status"], row["result"]) == (state, value):
                    return _task(row)
                raise RelayError("reply_conflict")
            with self._db:
                self._db.execute("UPDATE relay_tasks SET status=?,result=?,completed_at=? WHERE task_id=?",
                                 (state, value, time.time(), task_id))
            stored = _task(self._get(task_id))
        if hasattr(adapter, "on_stored"):
            adapter.on_stored(dict(stored))
        return stored

    def _send(self, actor, session, args):
        to = _string(args.get("to"), 80)
        key = _string(args.get("request_id"))
        text = _string(args.get("text"), MAX_TEXT)
        require = args.get("require_auto", False)
        if type(require) is not bool:
            raise RelayError("invalid_argument")
        if not self._policy.permits(actor, to):
            raise RelayError("not_authorized")
        agent = self._policy.agents[to]
        row = self._find(actor, session, key)
        if row is not None:
            if (row["recipient"], row["text"], row["require_auto"]) != (to, text, require):
                raise RelayError("request_conflict")
            if not self._permitted(row):
                raise RelayError("route_changed")
            return _receipt(row, True)
        if require and not agent.auto:
            raise RelayError("auto_unavailable")
        tid = str(uuid.uuid4())
        with self._db:
            self._db.execute("""INSERT INTO relay_tasks
                (task_id,sender,session,request_id,recipient,route,require_auto,text,status,created_at)
                VALUES (?,?,?,?,?,?,?,?,'accepted',?)""",
                (tid, actor, session, key, to, _route(agent), require, text, time.time()))
        if agent.auto:
            self._pool.submit(self._run, tid)
        return _receipt(self._get(tid), False)

    def _receive(self, actor, session, args):
        if not args:
            if session:
                raise RelayError("invalid_argument")
            tasks = []
            rows = self._db.execute("""SELECT * FROM relay_tasks WHERE recipient=?
                                       AND route='mailbox' AND status='accepted' ORDER BY created_at""",
                                    (actor,))
            for row in rows:
                if self._permitted(row):
                    tasks.append(_task(row))
                    if len(tasks) == 20:
                        break
            return {"tasks": tasks}
        row = (self._get(_string(args["task_id"])) if "task_id" in args else
               self._find(actor, session, _string(args["request_id"])))
        if not self._permitted(row):
            raise RelayError("not_found")
        if row["recipient"] == actor and row["route"] == "mailbox" and not session:
            return _task(row)
        if row["sender"] != actor or row["session"] != session:
            raise RelayError("not_found")
        tid = row["task_id"]
        if row["status"] in OUTCOMES and row["read_at"] is None:
            with self._db:
                self._db.execute("UPDATE relay_tasks SET read_at=? WHERE task_id=?", (time.time(), tid))
            row = self._get(tid)
        elif (row["status"] == "working" and row["checks"] >= len(self._delays)
              and row["next_check"] <= time.time() and tid not in self._refreshing
              and len(self._refreshing) < 2):
            # After automatic checks run out, a lookup can request one rate-limited refresh.
            self._refresh(tid)
        return _task(row)

    def _reply(self, actor, args):
        tid = _string(args.get("task_id"))
        text = _string(args.get("text"), MAX_RESULT)
        state = args.get("status", "completed")
        if state not in OUTCOMES:
            raise RelayError("invalid_argument")
        row = self._get(tid)
        if not self._permitted(row) or row["recipient"] != actor or row["route"] != "mailbox":
            raise RelayError("not_found")
        if row["status"] == "accepted":
            with self._db:
                self._db.execute("UPDATE relay_tasks SET status=?,result=?,completed_at=? WHERE task_id=?",
                                 (state, text, time.time(), tid))
        elif (row["status"], row["result"]) != (state, text):
            raise RelayError("reply_conflict")
        return _task(self._get(tid))

    def _refresh(self, tid):
        self._refreshing.add(tid)
        self._pool.submit(self._run, tid, True)

    def _watch(self):
        # GetTask can only reconcile work accepted by an already-triggered recipient.
        # Persist both retries consumed and the next eligible time across restarts.
        with self._wake:
            while not self._closed:
                wait = None
                rows = self._db.execute("""SELECT * FROM relay_tasks
                            WHERE status='working' AND checks<? ORDER BY next_check""",
                                        (len(self._delays),))
                for row in rows:
                    if len(self._refreshing) >= 2:
                        break
                    tid = row["task_id"]
                    if tid in self._refreshing or not self._permitted(row):
                        continue
                    delay = row["next_check"] - time.time()
                    if delay > 0:
                        wait = min(delay, 3600)
                        break
                    self._refresh(tid)
                rows.close()
                self._wake.wait(wait)

    def _run(self, tid, refresh=False):
        try:
            self._deliver(tid, refresh)
        finally:
            with self._wake:
                if refresh:
                    self._refreshing.discard(tid)
                self._wake.notify()

    def _deliver(self, tid, refresh):
        expected = "working" if refresh else "accepted"
        with self._lock, self._db:
            row = self._get(tid)
            if self._closed or row["status"] != expected:
                return
            agent = self._policy.agents.get(row["recipient"])
            if not self._permitted(row):
                # Never retarget a previously accepted request to a new endpoint.
                if not refresh:
                    self._db.execute("""UPDATE relay_tasks SET status='failed',result='Route unavailable',
                                        completed_at=? WHERE task_id=?""", (time.time(), tid))
                return
            if refresh:
                attempt = row["checks"] + 1
                delay = self._delays[attempt] if attempt < len(self._delays) else 5
                self._db.execute("UPDATE relay_tasks SET checks=?,next_check=? WHERE task_id=?",
                                 (attempt, time.time() + delay, tid))
            else:
                self._db.execute("UPDATE relay_tasks SET status='dispatching',started_at=? WHERE task_id=?",
                                 (time.time(), tid))
                row = self._get(tid)
            task = _task(row)
            callback = self._adapters.get(agent.adapter)

        try:
            if refresh:
                answer = a2a.fetch(agent, row["remote_task_id"])
            elif agent.a2a_url:
                answer = a2a.send(agent, task)
            else:
                answer = callback(dict(task))
            if callback is not None and isinstance(answer, dict) and answer.get("status") == "waiting":
                state, result, rid = "waiting", None, None
            else:
                state, result, rid = _outcome(answer, a2a_result=bool(agent.a2a_url))
        except Exception:
            # Do not echo raw exception text, remote errors or private response data.
            if refresh:
                return
            state, result, rid = "unknown", None, None
        completed = time.time() if state in OUTCOMES else None
        with self._lock, self._db:
            if self._get(tid)["status"] != ("working" if refresh else "dispatching"):
                return  # A callback may have settled the task before its send returned.
            if rid and not refresh:
                prior = self._db.execute("""SELECT task_id FROM relay_tasks
                                            WHERE route=? AND remote_task_id=?""",
                                         (row["route"], rid)).fetchone()
                if prior:
                    # Two independent requests must not share the same remote task.
                    self._db.execute("""UPDATE relay_tasks SET status='unknown'
                                        WHERE task_id=? AND status='working'""", (prior["task_id"],))
                    state, result, rid, completed = "unknown", None, None, None
            if state == "working" and not refresh and self._delays:
                self._db.execute("UPDATE relay_tasks SET next_check=? WHERE task_id=?",
                                 (time.time() + self._delays[0], tid))
            self._db.execute("""UPDATE relay_tasks SET status=?,result=?,remote_task_id=?,completed_at=?
                                WHERE task_id=? AND status=?""",
                             (state, result, rid, completed, tid, "working" if refresh else "dispatching"))
            stored = _task(self._get(tid))
        if completed is not None and hasattr(callback, "on_stored"):
            # Optional adapter cleanup is only safe after the result commit.
            callback.on_stored(stored)
