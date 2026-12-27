"""Small A2A 1.0 JSON-RPC text client. Never follow redirects or replay a send."""
from __future__ import annotations

import http.client
import json
import uuid
from urllib.parse import urlsplit

from .config import Agent, parse_json


MAX_RESPONSE = 1 << 20


def _rpc(agent: Agent, method: str, params: dict) -> dict:
    url = urlsplit(agent.a2a_url)
    cls = http.client.HTTPSConnection if url.scheme == "https" else http.client.HTTPConnection
    conn = cls(url.hostname, url.port, timeout=60)
    rpc_id = str(uuid.uuid4())
    body = {"jsonrpc": "2.0", "id": rpc_id, "method": method, "params": params}
    headers = {"A2A-Version": "1.0", "Content-Type": "application/json", "Accept": "application/json"}
    if agent.a2a_token:
        headers["Authorization"] = "Bearer " + agent.a2a_token
    try:
        conn.request("POST", url.path or "/", json.dumps(body).encode(), headers)
        with conn.getresponse() as response:
            if response.status != 200:
                raise ValueError("A2A delivery not confirmed")
            raw = response.read(MAX_RESPONSE + 1)
            if len(raw) > MAX_RESPONSE:
                raise ValueError("A2A response too large")
    finally:
        conn.close()
    reply = parse_json(raw)
    if (reply.get("jsonrpc") != "2.0" or reply.get("id") != rpc_id
            or "error" in reply or not isinstance(reply.get("result"), dict)):
        raise ValueError("Unconfirmed A2A response")
    return reply["result"]


def _text(message):
    return "\n".join(p["text"] for p in message.get("parts", []) if p.get("text"))


def _task(task: dict) -> dict:
    remote_id = task.get("id")
    if not isinstance(remote_id, str) or not remote_id.strip() or len(remote_id) > 256:
        raise ValueError("Invalid remote task")
    status = task["status"]
    state = status["state"]
    text = None
    if state == "TASK_STATE_COMPLETED":
        # Status is often boilerplate. Never mistake it or user history for the answer.
        text = "\n".join(filter(None, (_text(a) for a in task.get("artifacts", []))))
        if not text:
            raise ValueError("Missing result artifact")
        outcome = "completed"
    elif state in ("TASK_STATE_INPUT_REQUIRED", "TASK_STATE_AUTH_REQUIRED"):
        outcome = "input_required"
        text = _text(status.get("message", {})) or "The recipient requires input."
    elif state in ("TASK_STATE_FAILED", "TASK_STATE_REJECTED", "TASK_STATE_CANCELED"):
        outcome = "failed"
        text = _text(status.get("message", {})) or state
    elif state in ("TASK_STATE_SUBMITTED", "TASK_STATE_WORKING"):
        outcome = "working"
    else:
        raise ValueError("Unsupported A2A state")
    return {"status": outcome, "result": text, "remote_task_id": remote_id}


def send(agent: Agent, task: dict) -> dict:
    message = {"messageId": task["task_id"], "role": "ROLE_USER", "parts": [{"text": task["text"]}]}
    result = _rpc(agent, "SendMessage", {"message": message})
    if "task" in result and "message" not in result:
        return _task(result["task"])
    reply = result.get("message", {})
    if ("task" not in result and reply.get("role") == "ROLE_AGENT"
            and isinstance(reply.get("messageId"), str) and reply["messageId"].strip()):
        return {"status": "completed", "result": _text(reply)}
    raise ValueError("Expected an A2A task or agent message")


def fetch(agent: Agent, remote_id: str) -> dict:
    result = _rpc(agent, "GetTask", {"id": remote_id, "historyLength": 0})
    if result.get("id") != remote_id:
        raise ValueError("Remote task did not match")
    return _task(result)
