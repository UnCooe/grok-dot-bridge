"""Read-only inventory and exact-target checks for the owner's Codex tasks."""
import argparse
from collections import Counter
from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3
import stat
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
import route


TAG = "[0-9a-f]{24}"
PLAN = "[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
KINDS = {"cx1": "short", "cx2": "long", "cx3": "conditional", "xs": "subscription"}
PHASES = ("idle", "preflight", "sent", "claiming", "ack", "checking")
REASONS = ("expired", "insufficient_time", "cancelled", "limit", "interrupted_claiming",
           "interrupted_claim", "interrupted_ack", "interrupted_checking", "delivery_stopped",
           "uncertain_send", "unclassified", "needs_input", "failed", "invalid_reply",
           "verification_incomplete")
ERRORS = (ValueError, LookupError, TypeError, AttributeError, RecursionError, OSError, sqlite3.Error)


def require(ok):
    if not ok:
        raise ValueError("Check the original task and its local records.")


def unique(pairs):
    obj = dict(pairs)
    require(len(obj) == len(pairs))
    return obj


def present(path, folder=False):
    try:
        meta = path.lstat()
    except FileNotFoundError:
        return False
    require(not getattr(meta, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)
    require(stat.S_ISDIR(meta.st_mode) if folder else stat.S_ISREG(meta.st_mode))
    return True


def marker(path):
    require(present(path))
    with path.open("rb") as f:
        data = f.read(1025)
    require(len(data) <= 1024)
    return data.decode("ascii")


def read_watch(folder):
    # status in subscription.py can expire or migrate a row. Use a separate
    # read-only SQLite connection with normal locking and no WAL side effects.
    path = folder / "subscriptions.sqlite3"
    for suffix in ("-wal", "-shm", "-journal"):
        require(not present(folder / (path.name + suffix)))
    if not present(path):
        return None
    with path.open("rb") as stream:
        require(stream.read(20)[18:] == b"\x01\x01")
    with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True, timeout=0.1)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 1024 * 1024)
        rows = db.execute("SELECT id, state FROM watch LIMIT 2").fetchall()
    if not rows:
        return None
    require(len(rows) == 1 and rows[0][0] == 1)
    s = json.loads(rows[0][1], object_pairs_hook=unique)
    sid, cid, plan = s["sid"], s["conversation_id"], s["plan_id"]
    state, phase = s["status"], s["phase"]
    require(re.fullmatch(rf"xs\.{folder.name}\.{TAG}", sid) and s["name"] == "Grok X " + sid[-12:])
    require(state in ("pending", "active", "stopped") and phase in PHASES)
    require(s["mode"] in ("live", "replay") and (s["reason"] in REASONS if state == "stopped" else s["reason"] is None))
    if plan is None:
        require(state != "active")
    else:
        require(state != "pending" and re.fullmatch(PLAN, plan))
    require((cid is None) == (phase == "idle") and (state != "pending" or cid is None))
    require(all(type(s[k]) is int for k in ("interval_minutes", "max_checks", "checks", "until")))
    require(1 <= s["interval_minutes"] <= 1440 and 0 <= s["checks"] <= s["max_checks"] <= 100)
    require(route.valid_time(s["until"]) and route.valid_time(s["next_check"]))
    require(isinstance(s["seen"], list) and len(s["seen"]) <= 5*s["checks"])
    require(all(re.fullmatch(r"[1-9][0-9]{0,19}", n) for n in s["seen"]) and len(set(s["seen"])) == len(s["seen"]))
    if cid is not None:
        require(s["checks"] > 0 and re.fullmatch(rf"cx3\.{folder.name}\.{TAG}", cid))
        require(marker(folder / cid) == "" and not present(folder / (cid + ".child")))
    if state != "stopped" and s["until"] <= time.time():
        state = "expired"  # Observed deadline only. Do not change the database.
    result = dict(id=sid, kind="subscription", state=state, mode=s["mode"], phase=phase,
                  reason=s["reason"], conversation_id=cid, until=s["until"], checks=s["checks"],
                  max_checks=s["max_checks"], interval_minutes=s["interval_minutes"],
                  next_check=s["next_check"], matches=len(s["seen"]),
                  next={"pending": "verify_schedule", "active": "subscription_only",
                        "expired": "reconcile_subscription", "stopped": "reconcile_subscription"}[state])
    if "stats" in s:
        stats = s["stats"]
        for k in ("settled_checks", "notification_decisions", "duplicates", "late_matches"):
            require(type(stats[k]) is int and 0 <= stats[k] <= 5*s["checks"])
            result[k] = stats[k]
        require(result["notification_decisions"] <= result["settled_checks"] <= s["checks"])
    return result


def local_job(folder, cid):
    parent = marker(folder / cid)
    item = dict(id=cid, kind=KINDS[cid[:3]], state="handle", next="check_bridge")
    if cid.startswith("cx1."):
        require(not parent)
        return item
    child = folder / (cid + ".child")
    if parent:
        require(cid.startswith("cx3.") and re.fullmatch(rf"cx3\.{folder.name}\.{TAG}", parent))
        require(not marker(folder / parent) and marker(folder / (parent + ".child")) == cid)
        item["parent_id"] = parent
    if present(child):
        value = marker(child)
        require(not parent and cid.startswith("cx3.") and value != cid)
        require(re.fullmatch(rf"cx3\.{folder.name}\.{TAG}", value))
        # Reconciled children can already have been removed before their parent.
        if present(folder / value):
            require(marker(folder / value) == cid)
        item["child_id"] = value
    watch = folder / (cid + ".watch")
    if present(watch):
        value = marker(watch)
        require(re.fullmatch("[1-9][0-9]{0,11}", value))
        until = int(value)
        require(route.valid_time(until))
        item.update(watch_until=until, watch_elapsed=until <= time.time())
    for key in ("sent", "ready", "notified", "taken", "closed"):
        if present(folder / (cid + "." + key)):
            if key != "ready":
                require(marker(folder / (cid + "." + key)) == "")
            item[key] = True
            item["state"] = {"sent": "send_reserved", "taken": "receipt_recorded", "ready": "observed",
                             "notified": "notice_recorded", "closed": "closed"}[key]
    if item.get("ready"):
        snap = json.loads(marker(folder / (cid + ".ready")), object_pairs_hook=unique)
        require(item["kind"] == "conditional" and snap["outcome"] in route.OUTCOMES and
                type(snap["final"]) is bool and route.valid_time(snap["until"]))
        item.update(observed_outcome=snap["outcome"], observed_until=snap["until"], observed_final=snap["final"])
    if item["kind"] == "conditional" and item.get("taken"):
        require(item.get("ready"))
    if item.get("closed"):
        # This may be an in-flight subscription CID retained by clean.
        item["next"] = "reconcile_only"
    elif item.get("taken"):
        item["next"] = "verify_receipt"
    return item


def inventory(folder):
    if not present(folder, folder=True):
        return []
    # Gather handles before checking the subscription: tick creates its handle
    # before committing the corresponding subscription transaction.
    ids = sorted(p.name for p in folder.iterdir() if re.fullmatch(rf"cx[123]\.{folder.name}\.{TAG}", p.name))
    watch = read_watch(folder)
    items = [watch] if watch else []
    for cid in ids:
        if watch and cid == watch["conversation_id"]:
            continue
        try:
            item = local_job(folder, cid)
            # tick may already have created a new file while SQLite readers
            # still see the old idle subscription. Do not treat a bare cx3 as
            # independently actionable until its origin can be established.
            if (watch and watch["phase"] == "idle" and watch["state"] == "active"
                    and item["kind"] == "conditional" and item["state"] == "handle"
                    and not item.get("parent_id") and not item.get("child_id")):
                item.update(state="unverified", next="reconcile_only")
            items.append(item)
        except ERRORS:
            items.append(dict(id=cid, kind=KINDS[cid[:3]], state="unverified", next="reconcile_only"))
    # Keep the display alias short, extending collisions within this snapshot.
    for n in range(8, 25, 4):
        labels = [i["id"].split(".")[0] + "-" + i["id"][-n:] for i in items]
        if len(set(labels)) == len(labels):
            break
    for item, label in zip(items, labels):
        item["label"] = label
    return items


def summary(root):
    result = dict(counts=dict.fromkeys(KINDS.values(), 0), unreadable_chats=0, unverified=0,
                  checks_reserved=0, closed=0, total=0)
    if present(root, folder=True):
        for entry in root.iterdir():
            if not re.fullmatch(TAG, entry.name):
                continue
            try:
                items = inventory(entry)
            except ERRORS:
                result["unreadable_chats"] += 1
                continue
            for row in items:
                result["total"] += 1
                result["counts"][row["kind"]] += 1
                result["checks_reserved"] += row.get("checks", 0)
                result["unverified"] += row["state"] == "unverified"
                result["closed"] += row["state"] == "closed"
    return result


def check_messages(row, data):
    cid, short = row["id"], row["kind"] == "short"
    info = route.job("check", cid)
    require(data["route"]["mode"] == info.get("mode", "codex-pickup-v1") and
            data["route"]["recipient"] == info["address"])
    conv, rows = data["conversation"], data["messages"]
    require(isinstance(rows, list))
    if conv is None:
        require(not rows and data.get("job") is None and not row.get("ready") and not row.get("taken"))
        return dict(state="empty", next="reconcile_only", requests=0, replies=0)

    require(conv["id"] == cid and route.valid_time(conv["expires"]))
    require(1 <= len(rows) <= (8 if short else 2))
    state = conv["state"]
    require(state in ("active", "completed", "expired", "failed", "stopped"))
    result = dict(expires=conv["expires"], requests=(len(rows)+1)//2, replies=len(rows)//2)
    if not short:
        # Pure validator. route.decide("inspect", ...) also records observations.
        route.inspect_history(info, data)
        job = data["job"]
        if row.get("ready") or row.get("taken"):
            require(len(rows) == 2)
        require(route.valid_time(job["execution_expires"]))
        until = job["pickup_expires"]
        require((until is None if len(rows) == 1 else route.valid_time(until))
                and conv["expires"] == (until or job["execution_expires"]))
        result.update(execution_expires=job["execution_expires"], pickup_expires=until)
        if row["kind"] == "conditional":
            if job["child_conversation_id"] is not None:
                require(job["child_conversation_id"] == row.get("child_id") and
                        not row.get("parent_id") and state == "completed" and
                        rows[-1].get("outcome") == "needs_input")
            if len(rows) == 2:
                result["outcome"] = rows[1]["outcome"]  # validated by route.inspect_history
                if row.get("ready"):
                    require(row["observed_outcome"] == result["outcome"] and row["observed_until"] == until
                            and row["observed_final"] is rows[1]["final"])
    else:
        require(data.get("job") is None)
        for i, msg in enumerate(rows):
            turn = route.job("check", cid, turn=1+i//2)
            # An outgoing short acknowledgement can be final.
            require(type(msg["final"]) is bool and
                    route.matches(turn, msg if i % 2 else dict(msg, final=False), bool(i % 2)))
    for prev in rows[:-1]:
        require(prev["status"] == "replied" and prev["final"] is False
                and isinstance(prev["received_at"], str) and prev["received_at"])
    last = rows[-1]
    status, reply = last["status"], len(rows) % 2 == 0
    received = last["received_at"]
    require(received is None or isinstance(received, str) and received)
    if state != "active":
        revoked = (state == "stopped" and status == "completed" and result.get("outcome") == "needs_input"
                   and not row.get("parent_id"))
        require(status == state or revoked or short and status == "failed" and state in ("expired", "stopped"))
        if status == "completed":
            require(received and (last["final"] if short else reply))
        result.update(state=state, next="review_closure")
        if state == "completed" and result.get("outcome") == "needs_input":
            if row.get("child_id"):
                result["next"] = "check_child"
            elif not row.get("parent_id") and result["expires"] > time.time():
                result["next"] = "await_user" if row.get("taken") and row.get("ready") else "reconcile_only"
        return result

    require(conv["expires"] > time.time())
    if reply:
        if status == "awaiting_pickup":
            require(received is None and not row.get("taken"))
            step = "manual_review" if result.get("outcome") == "unclassified" else "original_workflow"
            result.update(state=status, next=step)
        else:
            require(status == "agent_processing" and received)
            result.update(state="claimed", next="verify_receipt")
    else:
        require(status in ("queued", "dispatching", "routine_accepted", "agent_processing",
                           "delivery_unknown") or short and status == "failed")
        require((status == "agent_processing") == bool(received))
        result.update(state=status if status in ("delivery_unknown", "failed") else "waiting",
                      delivery=status, next="reconcile_only" if status == "failed" else "wait_same_id")
    return result


def reviewed(row, data):
    require(row["state"] != "unverified")
    result = check_messages(row, data)
    if row.get("closed"):
        result["next"] = "reconcile_only"
    return dict(row, local_state=row["state"], source="bridge", **result)


def group(row):
    if row["kind"] == "subscription":
        return "subscriptions" if row["state"] == "active" else "review"
    if row["next"] in ("reconcile_only", "verify_receipt", "manual_review"):
        return "review"
    if row["state"] == "delivery_unknown":
        return "review"
    if row["next"] == "await_user":
        return "user"
    if row["state"] == "awaiting_pickup":
        return "codex"
    if row["state"] == "waiting":
        return "grok"
    return "finished"


def review(items, data):
    # Index by complete ID, never by array order. One inconclusive lookup
    # should not hide another answer or cause an extra round of work.
    require(isinstance(data, dict))
    results = []
    unused = set(data)
    for item in items:
        cid = item["id"]
        if item["kind"] == "subscription":
            row = dict(item, source="local")
        else:
            unused.discard(cid)
            try:
                row = reviewed(item, data[cid])
            except ERRORS:
                row = dict(item, source="local", local_state=item["state"],
                           state="unverified", next="reconcile_only")
        results.append(dict(row, group=group(row)))
    return dict(tasks=results, groups=dict(Counter(r["group"] for r in results)), ignored=len(unused),
                requests_verified=sum(r.get("requests", 0) for r in results),
                replies_verified=sum(r.get("replies", 0) for r in results))


def manage(action, target=None, approved=False, data=None):
    tag, folder = route.location()
    if action in ("summary", "cancel"):
        require(approved is True)
    if present(folder.parent.parent, folder=True):
        present(folder.parent, folder=True)
    if action == "summary":
        return summary(folder.parent)
    if action not in ("list", "review"):
        require(re.fullmatch(rf"(?:cx[123]|xs)\.{tag}\.{TAG}", target))
    items = inventory(folder)
    if action == "list":
        return dict(source="local", tasks=items, total=len(items))
    if action == "review":
        return review(items, data)
    row, = [item for item in items if item["id"] == target]
    if action == "show":
        return dict(source="local", **row)
    require(action in ("inspect", "cancel") and row["state"] != "unverified")
    if row["kind"] == "subscription":
        require(action == "cancel")
        step = "cancel_subscription" if row["state"] in ("pending", "active") else "none"
        return dict(action=step, sid=target, state=row["state"], source="local")
    result = reviewed(row, data)
    if action == "inspect":
        return dict(result, group=group(result))
    require(not row.get("closed"))

    # Only the existing authenticated tool can stop an exact conversation.
    # Cancelling a parent never selects its child or cancels its schedule.
    state = data["conversation"]["state"] if data["conversation"] is not None else None
    revoke = (state == "completed" and result.get("outcome") == "needs_input"
              and not row.get("parent_id") and result["expires"] > time.time())
    allowed = not row.get("child_id") and (state == "active" or revoke)
    return dict(action="stop_conversation" if allowed else "none", conversation_id=target,
                state=result["state"], source="bridge")


class Parser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, "Invalid task command. Use --help.\n")


def main():
    parser = Parser(description=__doc__, allow_abbrev=False)
    sub = parser.add_subparsers(dest="action", required=True)
    for name in ("list", "show", "summary", "review", "inspect", "cancel"):
        command = sub.add_parser(name, allow_abbrev=False)
        if name in ("show", "inspect", "cancel"):
            command.add_argument("target")
        if name in ("summary", "cancel"):
            command.add_argument("--approved", action="store_true", required=True)
    params = vars(parser.parse_args())
    try:
        if params["action"] in ("inspect", "review") or (
                params["action"] == "cancel" and params["target"].startswith("cx")):
            limit = 1024 * 1024 if params["action"] == "review" else 65536
            raw = sys.stdin.buffer.read(limit + 1)
            require(len(raw) <= limit)
            params["data"] = json.loads(raw.decode("utf8"), object_pairs_hook=unique)
        print(json.dumps(manage(**params), allow_nan=False))
    except ERRORS:
        sys.exit("Could not verify this task. Check its exact original chat and records. No action taken.")


if __name__ == "__main__":
    main()
