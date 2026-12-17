"""Offline integration of READY receipts, graph interrupts, MCP stdio, and monitoring."""
import asyncio
from datetime import datetime
from importlib.util import find_spec
import json
from pathlib import Path
import socket
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import UUID, uuid4

import httpx
from fastapi.testclient import TestClient
import uvicorn

from API.monitoring import Monitoring, RUN_NAME, STAGE_LABELS
from evaluation.proactive_evidence import CASES, capture, get
from evaluation.proactive_replay import create_app, overlapping_checkout_snapshot, read_snapshots, score_reader
from evaluation.proactive_sample import START
from syntheticDataGenerator.payloom.incidents import incident_events
from syntheticDataGenerator.payloom.json_logs import event_record


async def mcp_reads(app, graph_ids):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    # TestClient already owns the lifespan. Serve the same application on its own loop.
    with socket.socket() as listener:
        try:
            listener.bind(("127.0.0.1", 0))
        except PermissionError as exc:
            raise unittest.SkipTest("Loopback listeners are disabled in this environment") from exc
        origin = f"http://127.0.0.1:{listener.getsockname()[1]}"
        config = uvicorn.Config(app, lifespan="off", ws="none", log_config=None, access_log=False)
        server = uvicorn.Server(config)
        serving = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            while not server.started:
                if serving.done():
                    await serving
                    raise RuntimeError("Local API stopped before MCP connected")
                await asyncio.sleep(0.01)
            script = Path(__file__).resolve().parents[1] / "API" / "payloom_mcp.py"
            params = StdioServerParameters(command=sys.executable, args=[str(script)], env={"PAYLOOM_URL": origin})
            async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
                hello = await session.initialize()
                tools = await session.list_tools()
                details = {}
                for graph_id in graph_ids:
                    result = await session.call_tool("get_investigation", {"investigation_id": graph_id})
                    if result.isError:
                        raise AssertionError(result.content)
                    details[graph_id] = result.structuredContent
                return hello.serverInfo.name, {tool.name for tool in tools.tools}, details, origin
        finally:
            server.should_exit = True
            await serving


async def drain_worker(app):
    # A persisted interrupt can become visible just before run_record enqueues its trace.
    await asyncio.gather(*list(app.state.tasks.values()))
    await app.state.monitoring.queue.join()


@unittest.skipUnless(find_spec("mcp"), "Install API/requirements-mcp.txt for the stdio integration")
class ProactiveMcpMonitoringTests(unittest.TestCase):
    def test_spikes_quiet_and_overlap(self):
        project = str(uuid4())
        uploads = []

        def langsmith(request):
            self.assertEqual(request.url.host, "capture.invalid")
            if (request.method, request.url.path) == ("GET", "/api/v1/agents/payloom"):
                return httpx.Response(200, json={"environments": [{"environment": "LOCAL", "tracer_session_id": project}]})
            if (request.method, request.url.path) == ("POST", "/runs"):
                uploads.append(json.loads(request.content))
                return httpx.Response(202)
            self.assertEqual((request.method, request.url.path), ("POST", "/api/v2/runs/query"))
            query = json.loads(request.content)
            self.assertEqual(query["project_ids"], [project])
            self.assertEqual(query["selects"], ["ID", "START_TIME", "END_TIME", "EXTRA"])
            self.assertTrue(query["is_root"])
            return httpx.Response(200, json={"items": uploads})

        def monitor():
            client = httpx.AsyncClient(base_url="https://capture.invalid", transport=httpx.MockTransport(langsmith))
            return Monitoring(client, "payloom", "local")

        with TemporaryDirectory() as temp, patch.object(Monitoring, "from_env", side_effect=monitor):
            private = Path(temp)
            source = private / "events.jsonl"
            with source.open("w") as stream:
                for line, event in enumerate(incident_events(START, 0), 1):
                    key = f"synthetic/payloom/{event.service}/{event.timestamp.date()}_log.jsonl"
                    record = dict(event_id=f"E{line}", source_id=event.service, object_key=key,
                                  line=line, record=event_record(event))
                    stream.write(json.dumps(record) + "\n")
            snapshots = read_snapshots(source)
            scorer = score_reader(None, snapshots)
            snapshots.append(overlapping_checkout_snapshot(snapshots[0]))
            app = create_app(source, private, wait_for_ready=True, with_overlap=True, langsmith_monitoring=True)
            cases = {}
            with TestClient(app, base_url="http://localhost") as api:
                for expected, snapshot in zip(CASES, snapshots, strict=True):
                    with self.subTest(receipt=expected[0]):
                        before = len(uploads)
                        receipt = capture(api, app, snapshot, expected, scorer, timeout=15, gemini=False)
                        api.portal.call(asyncio.wait_for, drain_worker(app), 10)
                        self.assertFalse(receipt["wait_timed_out"])
                        self.assertTrue(receipt["trigger_decision_pass"])
                        self.assertTrue(receipt["trigger_measurements_pass"])
                        new_case = expected[2] == "new_case"
                        self.assertEqual(receipt["new_graphs"], int(new_case))
                        self.assertEqual(len(uploads) - before, int(new_case))
                        if new_case:
                            graph_id = receipt["links"][0]["investigation_id"]
                            evidence, = receipt["investigations"]
                            self.assertTrue(evidence["cited_chain_pass"])
                            self.assertEqual(evidence["facts_covered"], evidence["facts_expected"])
                            cases[graph_id] = (receipt["dataset_id"], evidence)
                        else:
                            self.assertEqual(receipt["observed_role_invocations"], {})
                            if receipt["links"]:
                                self.assertIn(receipt["links"][0]["investigation_id"], cases)

                self.assertEqual(len(cases), 2)
                name, tools, details, origin = api.portal.call(asyncio.wait_for, mcp_reads(app, cases), 30)
                self.assertEqual(name, "PayLoom")
                self.assertEqual(tools, {"get_investigation", "investigate_issue", "ask_followup", "respond_to_investigation"})
                for graph_id, (dataset, evidence) in cases.items():
                    record = details[graph_id]
                    self.assertEqual(record["investigation_id"], graph_id)
                    self.assertEqual(record["dataset_id"], dataset)
                    self.assertEqual(record["payloom_url"], f"{origin}/v1.html?investigation={graph_id}")
                    self.assertEqual(record["status"], "awaiting_remediation_review")
                    self.assertEqual(record["current_action"]["type"], "remediation_review")
                    self.assertFalse({"checkpoint_id", "interrupt_id", "resume_marker"} & record["current_action"].keys())
                    self.assertEqual(record["hypotheses"][0]["summary"], evidence["top_hypothesis"])
                    other_graph, = cases.keys() - {graph_id}
                    event_id = evidence["cited_source_lines"][0]["event_id"]
                    self.assertEqual(api.get(f"/api/v1/investigations/{other_graph}/evidence/{event_id}").status_code, 404)
                    self.assertEqual(record["hypotheses"][0]["supporting_event_ids"],
                                     [row["event_id"] for row in evidence["cited_source_lines"]])
                api.portal.call(asyncio.wait_for, drain_worker(app), 10)
                self.assertEqual(len(uploads), 2)
                for run in uploads:
                    self.assert_timing_trace(run, project, cases)
                dashboard = get(api, "/api/v1/monitoring/recent", params={"hours": "24"})
                self.assertTrue(dashboard["configured"])
                self.assertEqual([row["id"] for row in dashboard["runs"]], [run["id"] for run in reversed(uploads)])
                for row, run in zip(dashboard["runs"], reversed(uploads), strict=True):
                    self.assertEqual((row["kind"], row["status"]), ("investigation", "paused"))
                    self.assertEqual(row["stages"], [s | {"label": STAGE_LABELS[s["name"]]}
                                                     for s in run["extra"]["metadata"]["stages"]])

    def assert_timing_trace(self, run, project, cases):
        self.assertEqual(set(run), {"id", "trace_id", "name", "run_type", "start_time", "end_time",
                                    "dotted_order", "inputs", "outputs", "error", "extra", "session_id"})
        self.assertEqual(str(UUID(run["id"])), run["trace_id"])
        self.assertNotIn(run["id"], cases)
        started = datetime.fromisoformat(run["start_time"])
        self.assertLessEqual(started, datetime.fromisoformat(run["end_time"]))
        self.assertEqual(run["dotted_order"], started.strftime("%Y%m%dT%H%M%S%fZ") + run["id"])
        self.assertEqual((run["name"], run["run_type"], run["session_id"]), (RUN_NAME, "chain", project))
        self.assertEqual((run["inputs"], run["outputs"], run["error"]), ({}, {}, None))
        self.assertEqual(set(run["extra"]), {"metadata"})
        meta = run["extra"]["metadata"]
        self.assertEqual(set(meta), {"kind", "outcome", "stages"})
        self.assertEqual((meta["kind"], meta["outcome"]), ("investigation", "paused"))
        stages = {stage["name"]: stage["status"] for stage in meta["stages"]}
        self.assertEqual(stages["analyst"], "completed")
        self.assertEqual(stages["review"], "paused")
        for stage in meta["stages"]:
            self.assertEqual(set(stage), {"name", "status", "duration_ms"})
            self.assertIn(stage["name"], STAGE_LABELS)
            self.assertIn(stage["status"], {"completed", "paused"})
            self.assertIs(type(stage["duration_ms"]), int)
            self.assertGreaterEqual(stage["duration_ms"], 0)
