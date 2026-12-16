"""Opt-in P1 acceptance across separate processes and Oracle checkpoints.

The live test sends synthetic questions/evidence to OCI, can incur charges,
and runs checkpoint schema setup. It never executes remediation. Use a test
checkpoint schema; the evidence account is read-only. The offline driver test
uses local fixtures and does not establish live OCI or Oracle correctness.
"""
import asyncio
from datetime import datetime, timedelta
import importlib.util
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic
import unittest

from dotenv import load_dotenv
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer

from Agents import models
from Agents.models import IncidentState, Window
from Agents.oracle_evidence import OracleEvidence
from Agents.ports import AccessPolicy
from Agents.processing import SharedProcessing
from Agents.runtime import configured_investigator
from Agents.service import Investigator
from Agents.test_integration import IncidentAgent
from Agents.test_workflow import Guard
from RAG.retrieval.test_retrieval import FakeAI, MemoryStore, SERVICES, WINDOW, fixture_events


PILOT_TIME = datetime.fromisoformat("2026-12-15T02:00:00+05:30")
PILOT_SERVICES = frozenset({"api-gateway", "payments-svc", "fraud-svc", "ledger-svc", "deploy-svc", "db-proxy"})


async def acceptance_phase(phase, app, dataset_id, thread_file):
    """Run one pause/resume step; caller owns the runtime and checkpoint store."""
    if phase == "start":
        state = IncidentState(incident_id="INC-live-acceptance", owner_id=app.policy.principal_id,
                              dataset_id=dataset_id, question="Why did payments fail?", environment="demo")
        thread_id, _ = await app.start(state)
        snapshot = await app.graph.aget_state({"configurable": {"thread_id": thread_id}})
        if not snapshot.interrupts or snapshot.interrupts[0].value.get("type") != "clarification":
            raise AssertionError("An incident without time must pause for clarification")
        fd = os.open(thread_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(thread_id)
        return "clarification paused"

    thread_id = Path(thread_file).read_text(encoding="utf-8")
    config = {"configurable": {"thread_id": thread_id}}
    snapshot = await app.graph.aget_state(config)
    if not snapshot.values or not snapshot.interrupts:
        raise AssertionError("Expected an accessible paused checkpoint")
    kind = snapshot.interrupts[0].value.get("type")

    if phase == "investigate":
        if kind != "clarification":
            raise AssertionError("Expected a clarification checkpoint")
        await app.resume(thread_id, "The incident began on 15 December 2026 at 02:00 Asia/Kolkata.")
        snapshot = await app.graph.aget_state(config)
        if not snapshot.interrupts or snapshot.interrupts[0].value.get("type") not in {"remediation_review", "runbook_gap"}:
            raise AssertionError("Expected supported findings and a runbook review or gap")
        changes = [event for event in snapshot.values["timeline"] if event.fields.get("setting") == "db_pool_max"
                   and event.fields.get("previous") == 50 and event.fields.get("current") == 5]
        skeptic = snapshot.values["skeptic_review"]
        if not changes or skeptic.verdict != "supported" or skeptic.supported_hypothesis_index is None:
            raise AssertionError("Expected the supported fraud pool configuration change")
        hypothesis = snapshot.values["hypotheses"][skeptic.supported_hypothesis_index]
        if not set(hypothesis.supporting_event_ids) & {event.event_id for event in changes}:
            raise AssertionError("The supported hypothesis must cite the source configuration event")
        return "investigation paused for " + snapshot.interrupts[0].value["type"]

    if phase == "review":
        if kind == "remediation_review":
            await app.resume(thread_id, {"proposal_id": snapshot.values["proposal_id"], "decision": "approved"})
        elif kind == "runbook_gap":
            await app.resume(thread_id, {"action": "skip"})
        else:
            raise AssertionError("Expected a remediation review or runbook gap")
        snapshot = await app.graph.aget_state(config)
        if not snapshot.interrupts or snapshot.interrupts[0].value.get("type") != "report_review":
            raise AssertionError("Expected a report-review checkpoint")
        return "report review paused; prior path=" + kind

    if phase == "report":
        if kind != "report_review":
            raise AssertionError("Expected a report-review checkpoint")
        change_ids = {event.event_id for event in snapshot.values["timeline"]
                      if event.fields.get("setting") == "db_pool_max"
                      and event.fields.get("previous") == 50 and event.fields.get("current") == 5}
        if not change_ids.intersection(snapshot.values["report"].cited_event_ids):
            raise AssertionError("The report must cite the source configuration event")
        result = await app.resume(thread_id, {"report_id": snapshot.values["report_id"], "decision": "approve"})
        if result["status"] != "completed":
            raise AssertionError("Expected a completed reviewed report")
        return "report approved; no remediation executed"
    raise ValueError("Unknown acceptance phase")


class FixtureCommander(IncidentAgent):
    async def invoke(self, role, payload, model):
        if role == "commander" and payload["incident_time"] is None:
            if not payload["clarification"]:
                return model.model_validate({"clarification_question": "When did the incident start?"})
            return model.model_validate({"resolved_incident_time": PILOT_TIME, "plan": {
                "window": WINDOW.model_dump(), "services": ["fraud-svc", "deploy-svc"], "search_query": "fraud pool config"}})
        return await super().invoke(role, payload, model)


class FixtureRunbookCommander(FixtureCommander):
    async def invoke(self, role, payload, model):
        if role == "runbook":
            return model.model_validate({"runbook_id": "RB-07", "reason": "Fixture rollback"})
        return await super().invoke(role, payload, model)


class AcceptanceDriverFixtureTest(unittest.IsolatedAsyncioTestCase):
    async def test_all_acceptance_phases_with_local_fixtures(self):
        policy = AccessPolicy("engineer", frozenset({"D"}), frozenset(SERVICES), frozenset({"demo"}),
                              Window.model_validate(WINDOW.model_dump()), True)
        names = [n for n, cls in vars(models).items() if isinstance(cls, type) and getattr(cls, "__module__", None) == models.__name__]
        for agent_class, expected in ((FixtureCommander, "runbook_gap"), (FixtureRunbookCommander, "remediation_review")):
            with self.subTest(path=expected), TemporaryDirectory() as directory:
                evidence = OracleEvidence(None, None, None, store=MemoryStore(fixture_events()), models=FakeAI())
                saver = InMemorySaver(serde=JsonPlusSerializer(allowed_msgpack_modules=[("Agents.models", n) for n in names]))
                app = Investigator(agent=agent_class(), guardrails=Guard(), evidence=evidence,
                                   processing=SharedProcessing(evidence), policy=policy, checkpointer=saver)
                thread_file = str(Path(directory) / "thread")
                await acceptance_phase("start", app, "D", thread_file)
                await acceptance_phase("investigate", app, "D", thread_file)
                review_result = await acceptance_phase("review", app, "D", thread_file)
                self.assertIn(expected, review_result)
                await acceptance_phase("report", app, "D", thread_file)


@unittest.skipUnless(importlib.util.find_spec("langgraph.checkpoint.sqlite"), "install langgraph-checkpoint-sqlite for this test")
class AcceptanceDriverProcessTest(unittest.TestCase):
    def test_fixture_driver_across_four_processes(self):
        with TemporaryDirectory() as directory:
            thread_file = str(Path(directory) / "thread")
            checkpoint_file = str(Path(directory) / "checkpoints.sqlite")
            for phase in ("start", "investigate", "review", "report"):
                result = subprocess.run([sys.executable, "-m", "Agents.test_live_acceptance", "--fixture-worker",
                                         phase, thread_file, checkpoint_file], text=True, capture_output=True, timeout=30)
                self.assertEqual(result.returncode, 0, f"Fixture phase {phase} failed: {result.stderr}")


@unittest.skipUnless(os.environ.get("PAYLOOM_LIVE_ACCEPTANCE") == "1", "set PAYLOOM_LIVE_ACCEPTANCE=1 for billable OCI and checkpoint setup")
class LiveAcceptanceTest(unittest.TestCase):
    def test_pilot_across_four_processes(self):
        env_file = Path(os.environ.get("PAYLOOM_ENV_FILE", Path(__file__).with_name(".env"))).expanduser()
        load_dotenv(env_file, override=False, interpolate=False)
        self.assertTrue(os.environ.get("PAYLOOM_DATASET_ID"), "PAYLOOM_DATASET_ID must identify a READY pilot dataset")
        with TemporaryDirectory() as directory:
            thread_file = str(Path(directory) / "thread")
            for phase in ("start", "investigate", "review", "report"):
                started = monotonic()
                result = subprocess.run([sys.executable, "-m", "Agents.test_live_acceptance", "--worker", phase, thread_file],
                                        text=True, capture_output=True, timeout=600)
                error = next((line for line in result.stderr.splitlines()
                              if re.fullmatch(r"worker error: [A-Za-z0-9_]+(?: code=[A-Za-z0-9_-]{1,64})?(?: status=[0-9]{3})?", line)), "worker failed")
                self.assertEqual(result.returncode, 0, f"Live phase {phase} failed: {error}")
                valid_messages = {"clarification paused", "investigation paused for remediation_review",
                                  "investigation paused for runbook_gap", "report review paused; prior path=remediation_review",
                                  "report review paused; prior path=runbook_gap", "report approved; no remediation executed"}
                message = next((line for line in result.stdout.splitlines() if line in valid_messages), None)
                self.assertIsNotNone(message, f"Live phase {phase} did not report a recognized outcome")
                print(f"{message} (phase seconds={monotonic() - started:.1f})", flush=True)


async def live_worker(phase, thread_file):
    env_file = Path(os.environ.get("PAYLOOM_ENV_FILE", Path(__file__).with_name(".env"))).expanduser()
    load_dotenv(env_file, override=False, interpolate=False)
    dataset_id = os.environ.get("PAYLOOM_DATASET_ID")
    if not dataset_id:
        raise ValueError("PAYLOOM_DATASET_ID is required")
    policy = AccessPolicy("live-acceptance", frozenset({dataset_id}), PILOT_SERVICES, frozenset({"demo"}),
                          Window(start=PILOT_TIME - timedelta(minutes=15), end=PILOT_TIME + timedelta(minutes=15)), True)
    async with configured_investigator(policy=policy) as app:
        print(await acceptance_phase(phase, app, dataset_id, thread_file), flush=True)


async def fixture_worker(phase, thread_file, checkpoint_file):
    """Exercise the same phase driver across local processes; no OCI calls."""
    import aiosqlite
    from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

    policy = AccessPolicy("engineer", frozenset({"D"}), frozenset(SERVICES), frozenset({"demo"}),
                          Window.model_validate(WINDOW.model_dump()), True)
    names = [n for n, cls in vars(models).items() if isinstance(cls, type) and getattr(cls, "__module__", None) == models.__name__]
    serde = JsonPlusSerializer(allowed_msgpack_modules=[("Agents.models", n) for n in names])
    evidence = OracleEvidence(None, None, None, store=MemoryStore(fixture_events()), models=FakeAI())
    async with aiosqlite.connect(checkpoint_file) as conn:
        app = Investigator(agent=FixtureCommander(), guardrails=Guard(), evidence=evidence,
                           processing=SharedProcessing(evidence), policy=policy,
                           checkpointer=AsyncSqliteSaver(conn, serde=serde))
        print(await acceptance_phase(phase, app, "D", thread_file), flush=True)


if __name__ == "__main__":
    if len(sys.argv) == 5 and sys.argv[1] == "--fixture-worker":
        asyncio.run(fixture_worker(sys.argv[2], sys.argv[3], sys.argv[4]))
    elif len(sys.argv) == 4 and sys.argv[1] == "--worker":
        try:
            asyncio.run(live_worker(sys.argv[2], sys.argv[3]))
        except Exception as exc:
            code = getattr(exc, "code", None)
            status = getattr(exc, "status", None)
            safe_code = f" code={code}" if isinstance(code, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", code) else ""
            safe_status = f" status={status}" if type(status) is int and 100 <= status <= 599 else ""
            print(f"worker error: {type(exc).__name__}{safe_code}{safe_status}", file=sys.stderr, flush=True)
            raise SystemExit(1)
    else:
        unittest.main()
