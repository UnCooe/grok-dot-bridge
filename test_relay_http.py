"""Loopback-only transport checks for MCP and the A2A JSON-RPC binding."""
import base64
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
import unittest

from agent_relay import Relay, make_server
from agent_relay.http import MAX_BODY, MODERN, PREFIX
from test_relay_core import A, ARGS, B, CONFIG, RelayCase, eventually


def _start_server(case, server):
    case.addCleanup(server.server_close)
    thread = threading.Thread(target=server.serve_forever, args=(.02,), daemon=True)
    thread.start()
    case.addCleanup(thread.join, 2)
    case.addCleanup(server.shutdown)
    return server.server_port


class MCPTests(unittest.TestCase):
    def setUp(self):
        r = self.enterContext(Relay(CONFIG, ":memory:"))
        self.port = _start_server(self, make_server(r, 0))

    def send(self, method, params=None, *, headers=None, token=A, raw=None, notification=False):
        req = {"jsonrpc": "2.0", "method": method, "params": params or {}}
        if not notification:
            req["id"] = 1
        auth = {"Authorization": "Bearer " + token, "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream", **(headers or {})}
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)
        try:
            conn.request("POST", "/mcp", json.dumps(req) if raw is None else raw, headers=auth)
            with conn.getresponse() as response:
                body = response.read()
                return response.status, json.loads(body) if body else None
        finally:
            conn.close()

    def test_legacy_handshake_initialize_list_send_receive(self):
        status, reply = self.send("initialize", {"protocolVersion": "2025-11-25"})
        self.assertEqual(status, 200)
        self.assertEqual(reply["result"]["protocolVersion"], "2025-11-25")
        headers = {"MCP-Protocol-Version": "2025-11-25"}
        self.assertEqual(self.send("notifications/initialized", headers=headers, notification=True),
                         (202, None))
        names = {t["name"] for t in self.send("tools/list", headers=headers)[1]["result"]["tools"]}
        self.assertEqual(names, {"list_agents", "send_message", "receive_message", "reply_message"})
        def tool(who, name, args):
            _, reply = self.send("tools/call", {"name": name, "arguments": args},
                                 headers=headers, token=who)
            r = reply["result"]
            self.assertFalse(r["isError"])
            self.assertEqual(r["structuredContent"], json.loads(r["content"][0]["text"]))
            self.assertNotIn(who, json.dumps(reply))
            return r["structuredContent"]

        tid = tool(A, "send_message", ARGS)["task_id"]
        self.assertEqual(tool(B, "receive_message", {})["tasks"][0]["task_id"], tid)
        tool(B, "reply_message", {"task_id": tid, "status": "failed", "text": "not available"})
        self.assertEqual(tool(A, "receive_message", {"task_id": tid})["status"], "failed")

    def test_2026_discovery_and_mirrored_request_headers(self):
        meta = {PREFIX + "protocolVersion": MODERN, PREFIX + "clientCapabilities": {},
                PREFIX + "clientInfo": {"name": "test", "version": "0"}}
        headers = {"MCP-Protocol-Version": MODERN, "Mcp-Method": "server/discover"}
        status, reply = self.send("server/discover", {"_meta": meta}, headers=headers)
        self.assertEqual(status, 200)
        self.assertIn(MODERN, reply["result"]["supportedVersions"])
        self.assertEqual(reply["result"]["resultType"], "complete")
        params = {"_meta": meta, "name": "list_agents", "arguments": {}}
        for name in ("list_agents", "=?base64?" + base64.b64encode(b"list_agents").decode() + "?="):
            call_headers = {**headers, "Mcp-Method": "tools/call", "Mcp-Name": name}
            status, reply = self.send("tools/call", params, headers=call_headers)
            self.assertEqual(status, 200)
            self.assertEqual(reply["result"]["structuredContent"]["agents"][0]["id"], "bob")
        for changed in ({"Mcp-Method": "ping"}, {"Mcp-Name": "reply_message"},
                        {"MCP-Protocol-Version": "2025-11-25"}):
            status, reply = self.send("tools/call", params, headers={**call_headers, **changed})
            self.assertEqual(status, 400)
            self.assertEqual(reply["error"]["code"], -32020)
        code, result = self.send("tools/list", headers={"MCP-Protocol-Version": "future"})
        self.assertEqual(code, 400)
        self.assertEqual(result["error"]["code"], -32022)

    def test_origin_identity_validation_and_nonexecuting_notifications(self):
        params = {"name": "send_message", "arguments": ARGS}
        for header, status in (({"Origin": "https://example.invalid"}, 403),
                               ({"Host": "untrusted.example.invalid"}, 403),
                               ({"Authorization": "Bearer invalid"}, 401),
                               ({"Content-Type": "text/plain"}, 415),
                               ({"Content-Length": str(MAX_BODY + 1)}, 413)):
            self.assertEqual(self.send("tools/call", params, headers=header)[0], status)
        self.assertEqual(self.send("tools/call", params, notification=True)[0], 400)
        self.assertEqual(self.send("tools/call", raw=b'{"id":1,"id":2}')[0], 400)
        _, reply = self.send("tools/call", {"name": "send_message", "arguments": {**ARGS, "from": "bob"}})
        self.assertTrue(reply["result"]["isError"])
        self.assertEqual(reply["result"]["structuredContent"]["error"], "invalid_argument")
        _, inbox = self.send("tools/call", {"name": "receive_message"}, token=B)
        self.assertFalse(inbox["result"]["structuredContent"]["tasks"])


class A2ATests(RelayCase):
    def host(self, respond):
        self.observed = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(handler):
                req = json.loads(handler.rfile.read(int(handler.headers["Content-Length"])))
                self.observed.append((req, handler.headers))
                status, response = respond(req)
                handler.send_response(status)
                handler.send_header("Content-Type", "application/json")
                if status == 307:
                    handler.send_header("Location", "/elsewhere")
                handler.end_headers()
                handler.wfile.write(json.dumps(response).encode())

            def log_message(handler, *_):
                pass

        port = _start_server(self, ThreadingHTTPServer(("127.0.0.1", 0), Handler))
        self.cfg["agents"]["bob"].update(a2a_url=f"http://127.0.0.1:{port}/rpc", a2a_token="x"*35)
        self.start(check_delays=(.01,))

    def test_delivery_response_and_read_only_reconciliation(self):
        def respond(req):
            task = {"id": "remote-1", "status": {"state": "TASK_STATE_WORKING"}}
            if req["method"] == "GetTask":
                task.update(status={"state": "TASK_STATE_COMPLETED",
                                    "message": {"parts": [{"text": "done"}]}},
                            artifacts=[{"parts": [{"text": "answer"}]}])
                result = task
            else:
                result = {"task": task}
            return 200, {"jsonrpc": "2.0", "id": req["id"], "result": result}

        self.host(respond)
        tid = self.send(session="sensitive", require_auto=True)["task_id"]
        eventually(lambda: len(self.observed) == 2)
        eventually(lambda: self.read(tid, session="sensitive")["status"] == "completed")
        task = self.read(tid, session="sensitive")
        self.assertEqual(task["result"], "answer")
        self.assertEqual(task["remote_task_id"], "remote-1")
        (first, headers), (second, _) = self.observed
        self.assertEqual(headers["A2A-Version"], "1.0")
        self.assertEqual(headers["Authorization"], "Bearer " + "x" * 35)
        self.assertEqual(first["method"], "SendMessage")
        self.assertEqual(first["params"], {"message": {"messageId": tid, "role": "ROLE_USER",
                                                      "parts": [{"text": ARGS["text"]}]}})
        self.assertEqual((second["method"], second["params"]["id"]), ("GetTask", "remote-1"))

    def test_redirect_wrong_id_or_status_without_artifact_never_claim_success(self):
        def respond(req):
            if len(self.observed) == 1:
                return 307, {}
            if len(self.observed) == 2:
                return 200, {"jsonrpc": "2.0", "id": "wrong", "result": {
                    "message": {"role": "ROLE_AGENT", "parts": [{"text": "wrong"}]}}}
            return 200, {"jsonrpc": "2.0", "id": req["id"], "result": {"task": {
                "id": "task", "status": {"state": "TASK_STATE_COMPLETED",
                                          "message": {"parts": [{"text": "not the answer"}]}}}}}

        self.host(respond)
        for i in range(3):
            tid = self.send(request_id=str(i))["task_id"]
            eventually(lambda: self.read(tid)["status"] == "unknown")
            self.assertIsNone(self.read(tid)["result"])
            self.assertTrue(self.send(request_id=str(i))["duplicate"])
        self.assertEqual(len(self.observed), 3)

    def test_direct_agent_message(self):
        def respond(req):
            return 200, {"jsonrpc": "2.0", "id": req["id"], "result": {
                "message": {"role": "ROLE_AGENT", "messageId": "answer-id", "parts": [{"text": "42"}]}}}
        self.host(respond)
        tid = self.send()["task_id"]
        eventually(lambda: self.read(tid)["status"] == "completed")
        self.assertEqual(self.read(tid)["result"], "42")
