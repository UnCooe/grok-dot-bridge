"""Local job handles for the owner’s Grok bridge. No network, tokens or message bodies."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import sys


def location():
    thread = os.environ.get("CODEX_THREAD_ID", "").strip()
    if not thread:
        raise ValueError("Missing CODEX_THREAD_ID; cannot bind a return address. Do not send.")
    tag = hashlib.sha256(("grok-x-research/v1/" + thread).encode()).hexdigest()[:24]
    root = os.getenv("LOCALAPPDATA") or os.getenv("XDG_STATE_HOME") or Path.home()/".local"/"state"
    return tag, Path(root)/"Codex"/"grok-x-research"/tag


def job(action, cid=None, turn=1):
    tag, directory = location()
    prefix = "cx1." + tag + "."
    if action == "list":
        return {"pending": sorted(p.name for p in directory.glob(prefix + "*")
                                  if re.fullmatch(re.escape(prefix) + r"[0-9a-f]{24}", p.name))}
    if action == "new":
        cid = prefix + secrets.token_hex(12)
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        (directory/cid).touch(mode=0o600, exist_ok=False)
    elif (not cid or not re.fullmatch(re.escape(prefix) + r"[0-9a-f]{24}", cid)
          or not (directory/cid).is_file()):
        raise ValueError("Not an open job of this thread. Do not read, claim or send.")
    if action == "done":
        (directory/cid).unlink()
        return {"removed_local_handle": cid}
    if action not in {"new", "check"} or turn not in range(1, 5):
        raise ValueError("Invalid action or round")
    mid = f"{cid}.{turn}"
    return {"conversation_id": cid, "address": "codex:" + tag, "message_id": mid,
            "reply_to": f"reply-{cid}.{turn-1}" if turn > 1 else None,
            "expected_reply_id": "reply-" + mid, "turn": turn}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("new")
    actions.add_parser("list")
    actions.add_parser("done").add_argument("cid")
    check = actions.add_parser("check")
    check.add_argument("cid")
    check.add_argument("--turn", type=int, choices=range(1, 5), default=1)
    args = parser.parse_args()
    try:
        print(json.dumps(job(**vars(args))))
    except (ValueError, OSError) as exc:
        sys.exit(str(exc))


if __name__ == "__main__":
    main()
