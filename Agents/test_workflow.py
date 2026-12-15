import unittest

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer

from Agents.models import Chunk, Event, IncidentState, Window
from Agents.ports import AccessPolicy
from Agents.service import Investigator


class Guard:
    async def check(self, text):
        if "BLOCK" in text:
            raise ValueError("blocked")


class Agent:
    async def invoke(self, role, payload, model):
        results = {
            "commander": {"plan": {"window": {"start": "2026-12-14T20:15:00Z", "end": "2026-12-14T20:45:00Z"}, "services": ["fraud-svc"], "search_query": "pool"}},
            "analyst": {"hypotheses": [{"summary": "Pool exhaustion", "supporting_event_ids": ["event-1"], "confidence": "medium", "confidence_reason": "Evidence found"}]},
            "skeptic": {"verdict": "supported", "reason": "Event supports hypothesis"},
            "runbook": {"runbook_id": "RB-07", "reason": "Config change"},
            "scribe": {"text": "Pool exhaustion was found.", "cited_event_ids": ["event-1"]},
        }
        return model.model_validate(results[role])


class Evidence:
    async def search(self, dataset, plan, policy):
        return [Chunk(dataset_id=dataset, chunk_id="chunk-1", service="fraud-svc", window=plan.window, event_ids=["event-1"], sanitized_text="pool exhausted")], "complete"

    async def resolve(self, dataset, ids, plan, policy):
        return [Event(dataset_id=dataset, event_id="event-1", timestamp="2026-12-14T20:35:00Z", service="fraud-svc", level="ERROR", message="pool exhausted", fields={"previous": 50, "current": 5}, source_ref={"line_number": 1})] if "event-1" in ids else []


class Processing:
    async def rank(self, question, chunks):
        return chunks

    async def timeline(self, dataset, chunks, plan, policy):
        return await Evidence().resolve(dataset, ["event-1"], plan, policy)


class WorkflowTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        policy = AccessPolicy("user", frozenset({"data"}), frozenset({"fraud-svc"}), frozenset({"demo"}), Window(start="2026-12-14T20:00:00Z", end="2026-12-14T21:00:00Z"), True)
        allowed = [("Agents.models", name) for name in ("Window", "Plan", "Chunk", "Event", "Hypothesis", "SkepticResult", "Report")]
        saver = InMemorySaver(serde=JsonPlusSerializer(allowed_msgpack_modules=allowed))
        self.app = Investigator(agent=Agent(), guardrails=Guard(), evidence=Evidence(), processing=Processing(), policy=policy, checkpointer=saver)

    async def test_investigation_pauses_for_review_and_report(self):
        state = IncidentState(incident_id="INC-1", owner_id="user", dataset_id="data", question="Why?", environment="demo", incident_time="2026-12-14T20:30:00Z")
        thread, _ = await self.app.start(state)
        config = {"configurable": {"thread_id": thread}}
        snapshot = await self.app.graph.aget_state(config)
        self.assertEqual(snapshot.interrupts[0].value["type"], "remediation_review")
        self.assertEqual(snapshot.values["timeline"][0].fields["previous"], 50)
        await self.app.resume(thread, {"proposal_id": snapshot.values["proposal_id"], "decision": "approved"})
        snapshot = await self.app.graph.aget_state(config)
        self.assertEqual(snapshot.interrupts[0].value["type"], "report_review")
        result = await self.app.resume(thread, {"report_id": snapshot.values["report_id"], "decision": "approve"})
        self.assertEqual(result["status"], "completed")

    async def test_guardrail_stops_request(self):
        state = IncidentState(incident_id="INC-2", owner_id="user", dataset_id="data", question="BLOCK", environment="demo")
        with self.assertRaisesRegex(ValueError, "blocked"):
            await self.app.start(state)


if __name__ == "__main__":
    unittest.main()
