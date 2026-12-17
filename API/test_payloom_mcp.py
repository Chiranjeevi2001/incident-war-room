"""Exercise MCP over stdio against a local V1 API fixture."""

import asyncio
import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from uuid import uuid4

import pytest

pytest.importorskip("mcp")
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


def test_investigation_continues_using_the_same_api_revision():
    investigation_id = str(uuid4())
    issue_path = f"/api/v1/investigations/{investigation_id}"
    calls = []
    state = {"status": "awaiting_clarification", "revision": 1,
             "current_action": {"type": "clarification", "question": "Which date?", "checkpoint_id": "internal"}}

    class Handler(BaseHTTPRequestHandler):
        def send_json(self, status, data):
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(data).encode())

        def log_message(self, format, *args):
            pass

        def do_GET(self):
            if self.path == "/api/v1/investigation-config":
                self.send_json(200, {"dataset_id": "fixture"})
            elif self.path == issue_path:
                self.send_json(200, {"investigation_id": investigation_id, **state})
            else:
                self.send_json(404, {})

        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append((self.path, payload, self.headers.get("Idempotency-Key")))
            if self.path == "/api/v1/investigations":
                self.send_json(202, {"investigation_id": investigation_id, "status": "queued"})
            elif self.path == f"{issue_path}/clarifications" and payload["expected_revision"] == state["revision"]:
                state.update(status="awaiting_report_review", revision=2,
                             current_action={"type": "report_review", "report_id": "r1"})
                self.send_json(202, {"investigation_id": investigation_id, "status": "queued", "revision": 2})
            elif self.path == f"{issue_path}/report-reviews" and payload["expected_revision"] == state["revision"]:
                state.update(status="completed", revision=3, current_action=None)
                self.send_json(202, {"investigation_id": investigation_id, "status": "queued", "revision": 3})
            elif self.path == f"{issue_path}/turns":
                self.send_json(202, {"investigation_id": investigation_id, "status": "queued", "revision": 4})
            else:
                self.send_json(409, {"error": {"message": "Investigation has changed; refresh before submitting"}})

    try:
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    except PermissionError:
        pytest.skip("Loopback listeners are disabled in this environment")
    worker = Thread(target=server.serve_forever, daemon=True)
    worker.start()
    origin = f"http://127.0.0.1:{server.server_port}"

    async def run():
        params = StdioServerParameters(
            command=sys.executable,
            args=[str(Path(__file__).with_name("payloom_mcp.py"))],
            env={"PAYLOOM_URL": origin},
        )
        async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
            await session.initialize()
            listed = await session.list_tools()
            assert {tool.name for tool in listed.tools} == {
                "investigate_issue", "get_investigation", "ask_followup", "respond_to_investigation",
            }

            async def call(name, args):
                result = await session.call_tool(name, args)
                assert not result.isError, result.content
                return result.structuredContent

            request_id = str(uuid4())
            started = await call("investigate_issue", {"issue": {"question": "Why did payments fail?"}, "request_id": request_id})
            assert started["payloom_url"] == f"{origin}/v1.html?investigation={investigation_id}"
            assert calls[0] == ("/api/v1/investigations", {"dataset_id": "fixture", "question": "Why did payments fail?"}, request_id)

            current = await call("get_investigation", {"investigation_id": investigation_id, "wait_seconds": 5})
            assert current["current_action"] == {"type": "clarification", "question": "Which date?"}
            reply = {"investigation_id": investigation_id, "expected_revision": current["revision"],
                     "reply": {"type": "clarification", "response": "December 15"}}
            answered = await call("respond_to_investigation", reply)
            assert answered["revision"] == 2
            assert calls[1][:2] == (f"{issue_path}/clarifications", {"expected_revision": 1, "response": "December 15"})
            assert calls[1][2]
            stale = await session.call_tool("respond_to_investigation", reply)
            assert stale.isError
            assert "refresh before submitting" in stale.content[0].text
            pending = await call("get_investigation", {"investigation_id": investigation_id})
            assert pending["status"] == "awaiting_report_review"
            await call("respond_to_investigation", {
                "investigation_id": investigation_id, "expected_revision": pending["revision"],
                "reply": {**pending["current_action"], "decision": "approve"},
            })
            assert calls[-1][:2] == (f"{issue_path}/report-reviews", {
                "report_id": "r1", "decision": "approve", "expected_revision": 2,
            })
            finished = await call("get_investigation", {"investigation_id": investigation_id})
            assert finished["status"] == "completed"
            assert finished["payloom_url"] == started["payloom_url"]
            followup = await call("ask_followup", {
                "investigation_id": investigation_id, "issue": {"question": "How many payments were affected?"},
            })
            assert calls[-1][:2] == (f"{issue_path}/turns", {"question": "How many payments were affected?"})
            assert followup["payloom_url"] == started["payloom_url"]

    try:
        asyncio.run(asyncio.wait_for(run(), timeout=20))
    finally:
        server.shutdown()
        server.server_close()
        worker.join()
