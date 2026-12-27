"""Local-only fixture for unmodified A2A project samples. See README.md."""
import contextlib
import hashlib
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import time
import uuid

import httpx

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
HOST = "127.0.0.1"
PY_SHA = "81e5f1bec7f6e47ff3e48ad4c3d405479337e002"
TS_SHA = "5e23fb60dbd79121f54b4ede75c0ef56c2fb0a1c"
PORTS = {"py": 9999, "ts": 41241}


def local(port):
    return f"http://{HOST}:{port}/"


def numeric():
    return str(10**11 + secrets.randbelow(9 * 10**11))


def expected(peer, number):
    if peer == "py":
        return f"Hello, World! I have received your request ({number})"
    if peer == "ts":
        return f"Hello World! You said: '{number}'. Thanks for your message!"
    raise ValueError("not a sample")


def check_checkout(directory, revision):
    def git(*args):
        return subprocess.check_output(["git", "-C", directory, *args], text=True).strip()

    assert git("rev-parse", "HEAD") == revision, f"check {directory.name} revision"
    assert not git("status", "--porcelain"), f"check {directory.name} working tree"


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def available(port):
    with socket.socket() as sock:
        sock.bind((HOST, port))
        return sock.getsockname()[1]


@contextlib.contextmanager
def process(cmd, cwd, log, port):
    # No .env, cloud settings, API keys or HTTP proxy inherited by the children.
    env = {k: os.environ[k] for k in (
        "PATH", "SYSTEMROOT", "SystemRoot", "WINDIR", "TEMP", "TMP", "ComSpec",
    ) if k in os.environ}
    env.update(NO_PROXY=HOST, TSX_DISABLE_CACHE="1")
    assert available(port) == port
    with log.open("wb") as f:
        child = subprocess.Popen(cmd, cwd=cwd, stdout=f, stderr=subprocess.STDOUT,
                                 stdin=subprocess.DEVNULL, env=env)
        try:
            deadline = time.monotonic() + 20
            while child.poll() is None:
                with socket.socket() as sock:
                    sock.settimeout(0.1)
                    if sock.connect_ex((HOST, port)) == 0:
                        break
                if time.monotonic() > deadline:
                    raise TimeoutError(f"{log.stem} did not start")
                time.sleep(0.1)
            if child.poll() is not None:
                raise RuntimeError(f"{log.stem} failed at startup, check dependencies")
            yield
        finally:
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait()


@contextlib.contextmanager
def samples(lab, tmp):
    py, ts = lab / "a2a-samples", lab / "a2a-js"
    check_checkout(py, PY_SHA)
    check_checkout(ts, TS_SHA)
    py_cmd = [sys.executable, "-E", "-B", "-s", "-u", "__main__.py"]
    ts_cmd = ["node", "--require", str(HERE / "loopback.cjs"), "--import", "tsx",
              "src/samples/agents/sample-agent/index.ts"]
    with process(py_cmd, py / "samples/python/agents/helloworld", tmp / "py.log", PORTS["py"]), \
         process(ts_cmd, ts, tmp / "ts.log", PORTS["ts"]):
        yield


def direct_checks():
    """Prove the fixtures work without relying on the bridge."""
    evidence = {}
    with httpx.Client(trust_env=False, timeout=8) as client:
        for peer, port in PORTS.items():
            url = local(port)
            card = client.get(url + ".well-known/agent-card.json").raise_for_status().json()
            assert any(i["protocolBinding"] == "JSONRPC" and i["protocolVersion"] == "1.0"
                       for i in card["supportedInterfaces"])
            number = numeric()
            rpc = {
                "jsonrpc": "2.0", "id": str(uuid.uuid4()), "method": "SendMessage",
                "params": {"message": {"role": "ROLE_USER", "messageId": str(uuid.uuid4()),
                                       "parts": [{"text": number}]}},
            }
            start = time.perf_counter()
            reply = client.post(url, headers={"A2A-Version": "1.0"}, json=rpc)
            data = reply.raise_for_status().json()
            assert data["id"] == rpc["id"] and "error" not in data, data.get("error")
            task = data["result"]["task"]
            assert task["status"]["state"] == "TASK_STATE_COMPLETED"
            assert task["artifacts"][0]["parts"][0]["text"] == expected(peer, number)
            evidence[peer] = {"card": card["name"], "source": PY_SHA if peer == "py" else TS_SHA,
                              "echo": True, "ms": round((time.perf_counter() - start) * 1000)}
    return evidence


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("assertions must be enabled")
    lab = Path(sys.argv[1]).resolve()
    with samples(lab, lab):
        print(json.dumps(direct_checks(), indent=2))
