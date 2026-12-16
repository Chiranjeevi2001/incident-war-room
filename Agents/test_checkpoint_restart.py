"""Optional disk-backed restart test; this does not replace Oracle acceptance."""
import importlib.util
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer

from Agents import models
from Agents.models import IncidentState, Window
from Agents.ports import AccessPolicy
from Agents.service import Investigator
from Agents.test_workflow import Agent, Evidence, Guard, Processing


@unittest.skipUnless(importlib.util.find_spec("langgraph.checkpoint.sqlite"), "install langgraph-checkpoint-sqlite for this test")
class RestartTest(unittest.IsolatedAsyncioTestCase):
    async def test_resume_from_checkpoint_in_another_process(self):
        # Each invocation is a separate Python interpreter and connection.
        script = '''
import asyncio, sys
import aiosqlite
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from Agents import models
from Agents.models import IncidentState, Window
from Agents.ports import AccessPolicy
from Agents.service import Investigator
from Agents.test_workflow import Agent, Evidence, Guard, Processing

async def main():
    db, mode, thread_file = sys.argv[1:]
    policy = AccessPolicy("user", frozenset({"data"}), frozenset({"fraud-svc"}), frozenset({"demo"}), Window(start="2026-12-14T20:00:00Z", end="2026-12-14T21:00:00Z"), True)
    names = [name for name, cls in vars(models).items() if isinstance(cls, type) and getattr(cls, "__module__", None) == models.__name__]
    serde = JsonPlusSerializer(allowed_msgpack_modules=[("Agents.models", name) for name in names])
    async with aiosqlite.connect(db) as conn:
        app = Investigator(agent=Agent(), guardrails=Guard(), evidence=Evidence(), processing=Processing(), policy=policy, checkpointer=AsyncSqliteSaver(conn, serde=serde))
        if mode == "start":
            thread, _ = await app.start(IncidentState(incident_id="INC-process", owner_id="user", dataset_id="data", question="Why?", environment="demo"))
            with open(thread_file, "w") as f:
                f.write(thread)
        else:
            with open(thread_file) as f:
                thread = f.read()
            await app.resume(thread, "Started on 2026-12-14 at 20:30 UTC.")
            snapshot = await app.graph.aget_state({"configurable": {"thread_id": thread}})
            assert snapshot.interrupts[0].value["type"] == "remediation_review"
            print("resumed")
asyncio.run(main())
'''
        with TemporaryDirectory() as directory:
            db = str(Path(directory) / "process.sqlite")
            thread_file = str(Path(directory) / "thread")
            for mode in ("start", "resume"):
                result = subprocess.run([sys.executable, "-c", script, db, mode, thread_file],
                                        text=True, capture_output=True, timeout=30)
                self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("resumed", result.stdout)

    async def test_restart_during_clarification_and_remediation_review(self):
        import aiosqlite
        from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

        policy = AccessPolicy("user", frozenset({"data"}), frozenset({"fraud-svc"}), frozenset({"demo"}),
                              Window(start="2026-12-14T20:00:00Z", end="2026-12-14T21:00:00Z"), True)
        names = [name for name, cls in vars(models).items() if isinstance(cls, type) and getattr(cls, "__module__", None) == models.__name__]
        serde = JsonPlusSerializer(allowed_msgpack_modules=[("Agents.models", name) for name in names])

        def app(conn):
            return Investigator(agent=Agent(), guardrails=Guard(), evidence=Evidence(), processing=Processing(),
                                policy=policy, checkpointer=AsyncSqliteSaver(conn, serde=serde))

        with TemporaryDirectory() as directory:
            db = str(Path(directory) / "checkpoints.sqlite")
            async with aiosqlite.connect(db) as conn:
                first = app(conn)
                thread, _ = await first.start(IncidentState(incident_id="INC-restart", owner_id="user", dataset_id="data", question="Why?", environment="demo"))
            async with aiosqlite.connect(db) as conn:
                second = app(conn)
                await second.resume(thread, "The incident started on 2026-12-14 at 20:30 UTC.")
                snapshot = await second.graph.aget_state({"configurable": {"thread_id": thread}})
                self.assertEqual(snapshot.interrupts[0].value["type"], "remediation_review")
                proposal = snapshot.values["proposal_id"]
            async with aiosqlite.connect(db) as conn:
                third = app(conn)
                await third.resume(thread, {"proposal_id": proposal, "decision": "approved"})
                snapshot = await third.graph.aget_state({"configurable": {"thread_id": thread}})
                self.assertEqual(snapshot.interrupts[0].value["type"], "report_review")
                result = await third.resume(thread, {"report_id": snapshot.values["report_id"], "decision": "approve"})
                self.assertEqual(result["status"], "completed")
