"""Offline integration tests across the graph and shared retrieval components."""
from datetime import timedelta
import unittest
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer

from Agents.models import IncidentState, Plan, Window
from Agents.oracle_evidence import OracleEvidence
from Agents.ports import AccessPolicy
from Agents.processing import SharedProcessing
from Agents.service import Investigator
from Agents.test_workflow import Guard
from RAG.retrieval.test_retrieval import FakeAI, MemoryStore, SERVICES, WINDOW, fixture_events


class IncidentAgent:
    async def invoke(self, role, payload, model):
        if role == "commander":
            data = {"plan": {"window": WINDOW.model_dump(), "services": ["fraud-svc", "deploy-svc"], "search_query": "fraud pool config"}}
        elif role == "analyst":
            events = payload["timeline"]
            target = next((e for e in events if e["fields"].get("setting") == "db_pool_max"), events[0])
            data = {"hypotheses": [{"summary": "Investigate the observed configuration change", "supporting_event_ids": [target["event_id"]], "confidence": "medium", "confidence_reason": "Source event"}]}
        elif role == "skeptic":
            data = {"verdict": "supported", "reason": "Fixture evidence"}
        elif role == "runbook":
            data = {"runbook_id": None, "reason": "No matching fixture"}
        else:
            data = {"text": "Investigation report.", "cited_event_ids": [payload["hypotheses"][0]["supporting_event_ids"][0]]}
        return model.model_validate(data)


class IntegratedGraphTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.store = MemoryStore(fixture_events())
        self.ai = FakeAI()
        self.evidence = OracleEvidence(None, None, None, store=self.store, models=self.ai)
        self.policy = AccessPolicy("engineer", frozenset({"D"}), frozenset(SERVICES), frozenset({"demo"}),
                                   Window.model_validate(WINDOW.model_dump()), True)
        self.processing = SharedProcessing(self.evidence)
        self.plan = Plan(window=Window.model_validate(WINDOW.model_dump()), services=["fraud-svc", "deploy-svc"], search_query="fraud pool config")

    async def test_shared_retriever_and_timeline_preserve_source_fields(self):
        found = await self.evidence.search("D", self.plan, self.policy)
        chunks = found.chunks
        self.assertEqual(found.coverage, "complete")
        self.assertTrue(chunks)
        ranked = await self.processing.rank("fraud pool change", chunks, self.plan, self.policy)
        events = (await self.processing.timeline("D", ranked.chunks, ranked.groups, self.plan, self.policy)).events
        change = next(e for e in events if e.fields.get("setting") == "db_pool_max")
        self.assertEqual((change.fields["previous"], change.fields["current"]), (50, 5))
        self.assertTrue(change.original_timestamp)
        self.assertTrue(change.source_ref["object_key"])
        resolved = await self.evidence.resolve("D", [e.event_id for e in events], self.plan, self.policy)
        self.assertEqual({e.event_id for e in events}, {e.event_id for e in resolved})

    async def test_real_adapter_reports_search_and_group_selection_caps(self):
        template = self.store.all[0]
        events = [template.model_copy(update={"event_id": f"E{1000 + i}", "service": "fraud-svc",
                   "timestamp": (WINDOW.start + timedelta(minutes=2*i, seconds=1)).isoformat(),
                   "trace_id": f"trace-{i}", "level": "INFO", "fields": {},
                   "source_ref": template.source_ref.model_copy(update={"line_number": i + 1})}) for i in range(15)]
        evidence = OracleEvidence(None, None, None, store=MemoryStore(events), models=FakeAI())
        processing = SharedProcessing(evidence)
        plan = self.plan.model_copy(update={"services": ["fraud-svc"]})
        found = await evidence.search("D", plan, self.policy)
        self.assertTrue(found.truncated)
        self.assertEqual(len(found.chunks), 15)
        ranked = await processing.rank("fraud pool change", found.chunks, plan, self.policy)
        timeline = await processing.timeline("D", ranked.chunks, ranked.groups, plan, self.policy)
        self.assertFalse(ranked.truncated)
        self.assertTrue(ranked.selection_truncated)
        self.assertEqual(len(timeline.events), 12)

    async def test_group_reranking_is_not_lost_when_a_chunk_contains_many_traces(self):
        class PickLastGroup(FakeAI):
            def rerank(self, question, groups, top_n):
                winner = max(groups, key=lambda group: group.group_id)
                self.winning_event = winner.event_ids[0]
                return [(i, 1.0 if group.group_id == winner.group_id else .1)
                        for i, group in enumerate(groups)][:top_n]
        template = self.store.all[0]
        events = [template.model_copy(update={"event_id": f"E{2000 + i}", "service": "fraud-svc",
                   "timestamp": (WINDOW.start + timedelta(minutes=1)).isoformat(),
                   "trace_id": f"distinct-{i}", "level": "INFO", "fields": {},
                   "source_ref": template.source_ref.model_copy(update={"line_number": i + 1})}) for i in range(13)]
        ai = PickLastGroup()
        evidence = OracleEvidence(None, None, None, store=MemoryStore(events), models=ai)
        processing = SharedProcessing(evidence)
        plan = self.plan.model_copy(update={"services": ["fraud-svc"]})
        found = await evidence.search("D", plan, self.policy)
        self.assertEqual(len(found.chunks), 1)
        ranked = await processing.rank("relevant failure", found.chunks, plan, self.policy)
        timeline = await processing.timeline("D", ranked.chunks, ranked.groups, plan, self.policy)
        self.assertIn(ai.winning_event, {event.event_id for event in timeline.events})

        from Agents import models
        names = [name for name, cls in vars(models).items() if isinstance(cls, type) and getattr(cls, "__module__", None) == models.__name__]
        saver = InMemorySaver(serde=JsonPlusSerializer(allowed_msgpack_modules=[("Agents.models", name) for name in names]))
        app = Investigator(agent=IncidentAgent(), guardrails=Guard(), evidence=evidence,
                           processing=processing, policy=self.policy, checkpointer=saver)
        midpoint = WINDOW.start + (WINDOW.end - WINDOW.start) / 2
        thread, _ = await app.start(IncidentState(incident_id="INC-ranked", owner_id="engineer", dataset_id="D", question="Why?", environment="demo", incident_time=midpoint))
        snapshot = await app.graph.aget_state({"configurable": {"thread_id": thread}})
        self.assertIn(ai.winning_event, {event.event_id for event in snapshot.values["timeline"]})
        self.assertTrue(any("capped selection" in warning for warning in snapshot.values["retrieval_warnings"]))

    async def test_change_evidence_survives_when_error_groups_dominate_top_k(self):
        class ErrorFirstAI(FakeAI):
            def rerank(self, question, groups, top_n):
                order = sorted(range(len(groups)), key=lambda i: groups[i].kind == "change")
                return [(i, .9 - rank / 1000) for rank, i in enumerate(order[:top_n])]

        template = self.store.all[0]
        errors = [template.model_copy(update={"event_id": f"E{3000 + i}", "service": "fraud-svc",
                  "timestamp": (WINDOW.start + timedelta(minutes=5)).isoformat(), "trace_id": f"trace-{i}",
                  "level": "ERROR", "fields": {}, "source_ref": template.source_ref.model_copy(update={"line_number": i + 1})})
                  for i in range(40)]
        change = template.model_copy(update={"event_id": "E4000", "service": "deploy-svc",
                 "timestamp": (WINDOW.start + timedelta(minutes=4)).isoformat(), "trace_id": None,
                 "fields": {"event": "config_applied", "target": "fraud-svc", "setting": "db_pool_max", "previous": 50, "current": 5}})
        evidence = OracleEvidence(None, None, None, store=MemoryStore(errors + [change]), models=ErrorFirstAI())
        processing = SharedProcessing(evidence)
        found = await evidence.search("D", self.plan, self.policy)
        ranked = await processing.rank("fraud failures and configuration changes", found.chunks, self.plan, self.policy)
        self.assertEqual(len(ranked.groups), 12)
        self.assertTrue(any("E4000" in group["event_ids"] for group in ranked.groups))
        timeline = await processing.timeline("D", ranked.chunks, ranked.groups, self.plan, self.policy)
        self.assertIn("E4000", {event.event_id for event in timeline.events})

    async def test_graph_runs_real_retrieval_fixture_through_draft_and_report(self):
        from Agents import models
        names = [name for name, cls in vars(models).items() if isinstance(cls, type) and getattr(cls, "__module__", None) == models.__name__]
        saver = InMemorySaver(serde=JsonPlusSerializer(allowed_msgpack_modules=[("Agents.models", name) for name in names]))
        from Agents import graph
        with TemporaryDirectory() as directory:
            catalog_path = Path(directory) / "runbooks.json"
            catalog_path.write_text(json.dumps([]), encoding="utf-8")
            with patch.object(graph, "CATALOG", catalog_path):
                app = Investigator(agent=IncidentAgent(), guardrails=Guard(), evidence=self.evidence,
                                   processing=self.processing, policy=self.policy, checkpointer=saver)
                midpoint = WINDOW.start + (WINDOW.end - WINDOW.start) / 2
                thread, _ = await app.start(IncidentState(incident_id="INC-001", owner_id="engineer", dataset_id="D", question="Why did payments fail?", environment="demo", incident_time=midpoint))
                config = {"configurable": {"thread_id": thread}}
                snapshot = await app.graph.aget_state(config)
                self.assertEqual(snapshot.interrupts[0].value["type"], "runbook_gap")
                self.assertTrue(any(e.fields.get("current") == 5 for e in snapshot.values["timeline"]))
                await app.resume(thread, {"action": "provide", "text": "Restore the pool configuration after checking capacity."})
                snapshot = await app.graph.aget_state(config)
                publication = snapshot.interrupts[0].value
                self.assertEqual(publication["type"], "runbook_publication")
                self.assertEqual(publication["procedure"], "Restore the pool configuration after checking capacity.")
                await app.resume(thread, {"decision": "approve"})
                snapshot = await app.graph.aget_state(config)
                self.assertEqual(snapshot.values["runbook_draft"]["status"], "approved")
                self.assertEqual(snapshot.values["runbook_draft"]["approved_by"], "engineer")
                self.assertEqual(len(json.loads(catalog_path.read_text(encoding="utf-8"))), 1)
                self.assertEqual(snapshot.interrupts[0].value["type"], "report_review")
                result = await app.resume(thread, {"report_id": snapshot.values["report_id"], "decision": "approve"})
                self.assertEqual(result["status"], "completed")
