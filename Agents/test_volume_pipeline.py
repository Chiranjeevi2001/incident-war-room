"""Opt-in full-volume JSONL-to-graph test; does not claim model accuracy.

Run with PAYLOOM_VOLUME_TEST=1. The store, embedding, reranker and reasoning
agents are deterministic local substitutes; source files are generated normally.
"""
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from hashlib import sha256
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer

from Agents import models
from Agents.models import IncidentState, Window
from Agents.oracle_evidence import OracleEvidence
from Agents.ports import AccessPolicy
from Agents.processing import SharedProcessing
from Agents.service import Investigator
from Agents.test_workflow import Guard
from RAG.ingestion.pilot.pilot_db import digest
from RAG.retrieval.models import DatasetInfo, EventEvidence, TimeWindow
from RAG.retrieval.test_retrieval import FakeAI, MemoryStore, SERVICES
from syntheticDataGenerator.payloom.generator import iter_events
from syntheticDataGenerator.payloom.service_files import write_service_files


START = datetime.fromisoformat("2026-10-13T00:00:00+05:30")
INCIDENT = START + timedelta(days=1, hours=2)
WINDOW = TimeWindow(start=INCIDENT - timedelta(minutes=15), end=INCIDENT + timedelta(minutes=15))


class VolumeStore(MemoryStore):
    def dataset(self, dataset):
        return DatasetInfo(dataset_id=dataset, model="cohere.embed-v4.0", dimensions=1536,
                           region="us-ashburn-1", services=list(SERVICES),
                           window=TimeWindow(start=START, end=START + timedelta(days=2)), coverage_verified=True)


class FixtureRanking(FakeAI):
    def rerank(self, question, groups, top_n):
        # Deliberately select planted fixture signals to test data handoff,
        # not the relevance or accuracy of a real reranking model.
        def score(group):
            if group.kind == "change" and "db_pool_max" in group.text:
                return 1.0
            if "pool_exhausted" in group.text:
                return 0.9
            return 0.1
        ordered = sorted(enumerate(groups), key=lambda pair: (-score(pair[1]), pair[1].group_id))
        return [(index, score(group)) for index, group in ordered[:top_n]]


class FixtureAgent:
    async def invoke(self, role, payload, model):
        if role == "commander":
            result = {"plan": {"window": WINDOW.model_dump(), "services": ["fraud-svc", "deploy-svc"], "search_query": "fraud pool configuration and timeouts"}}
        elif role == "analyst":
            change = next(event for event in payload["timeline"] if event["fields"].get("setting") == "db_pool_max")
            result = {"hypotheses": [{"summary": "Inspect the fraud database pool configuration", "supporting_event_ids": [change["event_id"]], "confidence": "medium", "confidence_reason": "Fixture source event"}]}
        elif role == "skeptic":
            result = {"verdict": "supported", "reason": "Fixture decision", "actionable_incident": True}
        elif role == "runbook":
            result = {"runbook_id": None, "reason": "Fixture gap"}
        else:
            result = {"text": "Fixture report: inspect the fraud database pool.", "cited_event_ids": payload["hypotheses"][0]["supporting_event_ids"]}
        return model.model_validate(result)


@unittest.skipUnless(os.environ.get("PAYLOOM_VOLUME_TEST") == "1", "set PAYLOOM_VOLUME_TEST=1 for the 300,000-line test")
class GeneratedVolumePipelineTest(unittest.IsolatedAsyncioTestCase):
    async def test_full_volume_files_to_reviewed_graph_report(self):
        with TemporaryDirectory() as directory:
            root = Path(directory) / "logs"
            write_service_files(root, [iter_events(start=START, count=300_000, seed=42)])
            levels = Counter()
            observed_services = set()
            selected = []
            total = 0
            allowed = {"api-gateway", "payments-svc", "fraud-svc", "ledger-svc", "deploy-svc", "db-proxy"}
            for path in sorted(root.glob("*/*_log.jsonl")):
                relative = path.relative_to(root)
                service, filename = relative.parts
                self.assertIn(service, SERVICES)
                self.assertRegex(filename, r"^\d{4}-\d{2}-\d{2}_log\.jsonl$")
                checksum = sha256(path.read_bytes()).hexdigest()
                key = "synthetic/payloom/" + relative.as_posix()
                source_id = digest(["local-synthetic", "fixture", key, None, checksum, checksum])
                with path.open(encoding="utf-8") as stream:
                    for line_number, line in enumerate(stream, 1):
                        record = json.loads(line)
                        total += 1
                        observed_services.add(record["service"])
                        self.assertEqual(record["service"], service)
                        self.assertEqual(record["timestamp"][:10], filename[:10])
                        self.assertTrue(record["trace_id"])
                        levels[record["level"]] += 1
                        stamp = datetime.fromisoformat(record["timestamp"])
                        self.assertIsNotNone(stamp.utcoffset())
                        if service in allowed and WINDOW.contains(stamp):
                            selected.append(EventEvidence(dataset_id="D", event_id=digest([source_id, line_number]),
                                timestamp=record["timestamp"], service=service, level=record["level"], trace_id=record["trace_id"],
                                message=record["message"], fields=record["fields"], source_ref={"source_id": source_id,
                                "object_key": key, "line_number": line_number, "etag": checksum, "sha256": checksum}))
            self.assertEqual(total, 300_000)
            self.assertEqual(observed_services, set(SERVICES))
            for level, ratio in {"INFO": .90, "WARN": .08, "ERROR": .02}.items():
                self.assertAlmostEqual(levels[level] / total, ratio, delta=.01)
            self.assertTrue(selected)

            evidence = OracleEvidence(None, None, None, store=VolumeStore(selected), models=FixtureRanking())
            policy = AccessPolicy("engineer", frozenset({"D"}), frozenset(allowed), frozenset({"demo"}),
                                  Window.model_validate(WINDOW.model_dump()), True)
            names = [name for name, cls in vars(models).items() if isinstance(cls, type) and getattr(cls, "__module__", None) == models.__name__]
            saver = InMemorySaver(serde=JsonPlusSerializer(allowed_msgpack_modules=[("Agents.models", name) for name in names]))
            app = Investigator(agent=FixtureAgent(), guardrails=Guard(), evidence=evidence,
                               processing=SharedProcessing(evidence), policy=policy, checkpointer=saver)
            thread, _ = await app.start(IncidentState(incident_id="INC-volume", owner_id="engineer", dataset_id="D",
                question="Why were payments timing out?", environment="demo", incident_time=INCIDENT))
            config = {"configurable": {"thread_id": thread}}
            snapshot = await app.graph.aget_state(config)
            self.assertEqual(snapshot.interrupts[0].value["type"], "runbook_gap")
            change = next(event for event in snapshot.values["timeline"] if event.fields.get("setting") == "db_pool_max")
            self.assertEqual((change.fields["previous"], change.fields["current"]), (50, 5))
            traces = defaultdict(set)
            for event in snapshot.values["timeline"]:
                traces[event.trace_id].add(event.service)
            self.assertTrue(any({"fraud-svc", "payments-svc"} <= services for services in traces.values()))
            source_path = root / Path(change.source_ref["object_key"]).relative_to("synthetic/payloom")
            with source_path.open(encoding="utf-8") as stream:
                original = next(line for n, line in enumerate(stream, 1) if n == change.source_ref["line_number"])
            self.assertEqual(json.loads(original)["fields"], change.fields)
            await app.resume(thread, {"action": "skip"})
            snapshot = await app.graph.aget_state(config)
            result = await app.resume(thread, {"report_id": snapshot.values["report_id"], "decision": "approve"})
            self.assertEqual(result["status"], "completed")
