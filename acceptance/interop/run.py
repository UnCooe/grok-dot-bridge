"""Black-box check with the official Python MCP client and two actual A2A SDKs."""
import asyncio
from contextlib import asynccontextmanager
import hashlib
import importlib.metadata
import json
from pathlib import Path
import secrets
import sys
from tempfile import TemporaryDirectory
import time
import uuid

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from samples import (PORTS, REPO, available, digest, direct_checks, expected,
                     local, numeric, process, samples)


def fingerprint():
    sources = {p.relative_to(REPO).as_posix(): digest(p)
               for p in sorted((REPO / "agent_relay").rglob("*.py"))}
    assert sources
    return hashlib.sha256(json.dumps(sources, sort_keys=True).encode()).hexdigest()


@asynccontextmanager
async def client(port, token):
    headers = {"Authorization": f"Bearer {token}"}
    async with httpx.AsyncClient(headers=headers, trust_env=False, timeout=10) as http:
        async with streamable_http_client(local(port) + "mcp", http_client=http) as (r, w, _):
            async with ClientSession(r, w) as session:
                hello = await session.initialize()
                assert hello.protocolVersion == "2025-11-25"
                tools = await session.list_tools()
                assert {t.name for t in tools.tools} >= {
                    "list_agents", "send_message", "receive_message", "reply_message"
                }
                yield session


async def call(session, tool, params=None):
    reply = await session.call_tool(tool, params or {})
    assert not reply.isError, (tool, reply.content)
    assert reply.structuredContent is not None, tool
    assert json.loads(reply.content[0].text) == reply.structuredContent
    return reply.structuredContent


async def denied(session, tool, params, marker):
    reply = await session.call_tool(tool, params)
    assert reply.isError and marker not in reply.model_dump_json(), tool


def message(to, text, chat, auto=True):
    return dict(to=to, text=text, request_id=str(uuid.uuid4()), session=chat, require_auto=auto)


def ticket(sent, request):
    return {"task_id": sent["task_id"], "session": request["session"]}


async def result(session, key):
    async with asyncio.timeout(10):
        while True:
            row = await call(session, "receive_message", key)
            if row["status"] not in {"accepted", "dispatching", "working"}:
                assert row["status"] == "completed", row["status"]
                assert row["task_id"] == key["task_id"]
                return row
            await asyncio.sleep(0.05)


async def mailbox(sender, peer, outsider, a, b):
    req = message(b, numeric(), f"{a}-desk", auto=False)
    sent = await call(sender, "send_message", req)
    key = ticket(sent, req)
    await denied(outsider, "reply_message", {"task_id": key["task_id"], "text": "no"}, req["text"])
    tasks = (await call(peer, "receive_message"))["tasks"]
    assert len(tasks) == 1 and tasks[0]["task_id"] == key["task_id"]
    assert tasks[0]["from"] == a and tasks[0]["text"] == req["text"]
    assert req["session"] not in json.dumps(tasks)
    answer = numeric()
    await call(peer, "reply_message", {"task_id": key["task_id"], "text": answer})
    assert (await result(sender, key))["result"] == answer
    assert not (await call(peer, "receive_message"))["tasks"]
    return key["task_id"]


async def access(port, tokens):
    # An authenticated but unrelated principal must not be able to read or reply,
    # even when given an exact task ID and the sender's correlation label.
    async with httpx.AsyncClient(trust_env=False, timeout=5) as http:
        no_auth = await http.post(local(port) + "mcp")
        assert no_auth.status_code == 401
    async with client(port, tokens["alice"]) as a, client(port, tokens["bob"]) as b, \
               client(port, tokens["eve"]) as e:
        contacts = (await call(a, "list_agents"))["agents"]
        assert {c["id"]: c["auto"] for c in contacts} == {"ts": True, "py": True, "bob": False}
        assert not (await call(e, "list_agents"))["agents"]
        n = numeric()
        await denied(e, "send_message", message("py", n, "chat"), n)
        await denied(a, "send_message", message("bob", n, "chat"), n)
        forward = await mailbox(a, b, e, "alice", "bob")
        reverse = await mailbox(b, a, e, "bob", "alice")
        assert forward != reverse
        req = message("py", n, "chat")
        key = ticket(await call(a, "send_message", req), req)
        value = await result(a, key)
        assert value["result"] == expected("py", n)
        await denied(e, "receive_message", key, n)
        await denied(a, "receive_message", dict(key, session="wrong"), n)
        await denied(a, "receive_message", {"task_id": key["task_id"]}, n)
        assert (await result(a, key))["result"] == value["result"]


async def exchange(port, token, tmp, proof):
    async with client(port, token) as a:
        # Hold caller, URL, bridge, input and tool schema fixed. Vary the selected contact.
        sample = numeric()
        for peer in ("py", "ts"):
            req = message(peer, sample, "desk")
            key = ticket(await call(a, "send_message", req), req)
            row = await result(a, key)
            assert row["to"] == peer and row["from"] == "alice"
            assert row["result"] == expected(peer, sample)
            assert fingerprint() == proof["bridge_sha256"]
            proof[peer + "_through_mcp"] = True
        # Two different chats submit exactly the same text. A is slower, B must finish first.
        text = numeric()
        slow, fast = message("ts", text, "chatA"), message("py", text, "chatB")
        first = ticket(await call(a, "send_message", slow), slow)
        second = ticket(await call(a, "send_message", fast), fast)
        assert first["task_id"] != second["task_id"]
        retry = await call(a, "send_message", slow)
        assert retry["task_id"] == first["task_id"]
        await denied(a, "send_message", dict(slow, text=numeric()), text)
        await denied(a, "receive_message", dict(first, session="chatB"), text)
        b, a1 = await result(a, second), await result(a, first)
        assert b["result"] == expected("py", text) and a1["result"] == expected("ts", text)
        assert a1["created_at"] <= b["created_at"] <= b["completed_at"] < a1["completed_at"]
        assert a1["remote_task_id"] and b["remote_task_id"]
        assert a1["remote_task_id"] != b["remote_task_id"]
        assert a1["to"] == "ts" and b["to"] == "py"
        proof["out_of_order"] = {"sent": ["ts", "py"], "completed": ["py", "ts"],
                                 "margin_ms": round(1000 * (a1["completed_at"] - b["completed_at"]))}
        for peer in ("py", "ts"):
            logs = (tmp / (peer + ".log")).read_text(encoding="utf-8")
            assert logs.count(expected(peer, sample)) == 1 and logs.count(expected(peer, text)) == 1
        proof["idempotent_retry"] = "one execution per recipient in sample logs"


async def wait_for_receiver(tmp, req, *, completed):
    # Observe the independent receiver only. No MCP polling or database reads.
    async with asyncio.timeout(10):
        while True:
            logs = (tmp / "ts.log").read_text(encoding="utf-8")
            _, marker, tail = logs.partition(expected("ts", req["text"]))
            if marker and (("finished with state: completed" in tail) == completed):
                return
            await asyncio.sleep(0.03)


async def interrupted(bridge, token, tmp):
    """Stop only our disposable relay between receiver start and response."""
    port = available(0)
    req = message("ts", numeric(), "interrupted")
    with bridge(port, "cut"):
        async with client(port, token) as a:
            sent = await call(a, "send_message", req)
        await wait_for_receiver(tmp, req, completed=False)
    await wait_for_receiver(tmp, req, completed=True)
    # The TS agent completed but the bridge was gone. A lost receipt is not a failure.
    port = available(0)
    with bridge(port, "cut"):
        async with client(port, token) as a:
            query = {k: req[k] for k in ("request_id", "session")}
            restored = await call(a, "receive_message", query)
            again = await call(a, "send_message", req)
            for row in (restored, again):
                assert row["task_id"] == sent["task_id"]
                assert row["status"] == "unknown" and row.get("result") is None
        await asyncio.sleep(1.1)
        logs = (tmp / "ts.log").read_text(encoding="utf-8")
        assert logs.count(expected("ts", req["text"])) == 1


async def offline(port, token, tmp):
    req = message("ts", numeric(), "offline")
    async with client(port, token) as a:
        key = ticket(await call(a, "send_message", req), req)
    left = time.time()
    await wait_for_receiver(tmp, req, completed=True)
    await asyncio.sleep(0.3)
    return req, key, left


async def check(lab, tmp):
    tokens = {k: secrets.token_urlsafe(32) for k in ("alice", "bob", "eve")}
    config = {"agents": {
        "alice": {"token": tokens["alice"], "allow": ["py", "ts", "bob"]},
        "bob": {"token": tokens["bob"], "allow": ["alice"]},
        "eve": {"token": tokens["eve"], "allow": []},
        **{k: {"a2a_url": local(p)} for k, p in PORTS.items()},
    }}
    cfg = tmp / "config.json"
    proof = {"bridge_sha256": fingerprint(), "mcp_sdk": importlib.metadata.version("mcp")}

    def bridge(port, name="main"):
        cfg.write_text(json.dumps(config), encoding="utf-8")
        cmd = [sys.executable, "-E", "-s", "-B", "-m", "agent_relay",
               "--config", str(cfg), "--db", str(tmp / (name + ".sqlite")), "--port", str(port)]
        return process(cmd, REPO, tmp / (name + ".log"), port)

    port = available(0)
    with bridge(port):
        with samples(lab, tmp):
            proof["direct"] = direct_checks()
            await exchange(port, tokens["alice"], tmp, proof)
            await access(port, tokens)
            proof["mailbox"] = "A to B and B to A with new task IDs and distinct replies"
            proof["denied"] = ["missing bearer", "unlisted contact", "manual recipient for auto request",
                               "same request ID with changed input",
                               "unrelated reader and responder", "wrong or omitted session"]
            await interrupted(bridge, tokens["alice"], tmp)
            proof["lost_receipt"] = "recovered by request_id as unknown, one receiver execution"
            req, key, left = await offline(port, tokens["alice"], tmp)
        before_restart = time.time()
    # Fresh test listeners avoid Windows TIME_WAIT. The task file and identities persist.
    port = available(0)
    with bridge(port):
        async with client(port, tokens["alice"]) as a:
            row = await result(a, key)
            assert left < row["completed_at"] < before_restart
            assert row["read_at"] >= before_restart
            assert row["result"] == expected("ts", req["text"])
            proof["offline"] = "caller left before completion, both samples stopped, bridge restarted, answer retrieved"
    config["agents"]["alice"]["allow"].remove("ts")
    port = available(0)
    with bridge(port):
        async with client(port, tokens["alice"]) as a:
            await denied(a, "receive_message", key, req["text"])
            proof["denied"].append("revoked recipient grant")
    assert fingerprint() == proof["bridge_sha256"]
    return proof


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("assertions must be enabled")
    lab = Path(sys.argv[1]).resolve()
    with TemporaryDirectory(dir=lab) as tmp:
        report = asyncio.run(check(lab, Path(tmp)))
    print(json.dumps(report, indent=2))
