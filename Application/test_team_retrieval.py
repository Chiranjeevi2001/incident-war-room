"""Exercise the team adapter with its real retrieval pipeline and in-memory providers."""
import unittest
from unittest.mock import Mock

from Application.investigation_evidence import ROOM_SERVICES
from Application.team_retrieval import MODEL_LABEL, REGION, TeamRetrieval
from RAG.retrieval.cloud import Runtime
from RAG.retrieval.models import Assessment
from RAG.retrieval.test_retrieval import FakeAI, MemoryStore, SERVICES, candidate, fixture_events


class TeamRetrievalTests(unittest.TestCase):
    def setUp(self):
        self.dataset = "a" * 64
        self.events = [e.model_copy(update={"dataset_id": self.dataset}) for e in fixture_events()]
        self.store = MemoryStore(self.events)
        self.ai = FakeAI()
        self.ai.region = REGION
        self.adapter = TeamRetrieval(Runtime(self.store, self.ai, SERVICES), self.dataset)

    def test_calls_team_assessment_once_and_returns_cited_hypothesis(self):
        source_ids = {e.fields["event"]: e.event_id for e in self.events if e.fields.get("event")}
        support = source_ids["config_applied"]
        impact = source_ids["fraud_score_timeout"]
        def assess(req, groups, prior, coverage, allowed):
            self.assertEqual(set(req.services), ROOM_SERVICES)
            self.assertEqual(allowed, ROOM_SERVICES)
            group = next(g for g in groups if support in g.event_ids)
            return Assessment(candidates=[candidate(group, [support], [impact])])
        self.ai.assess = Mock(side_effect=assess)
        result = self.adapter.assess("Why did payments fail around 2 a.m.?", lambda *_: None)
        self.ai.assess.assert_called_once()
        self.assertEqual(result["model_label"], MODEL_LABEL)
        self.assertEqual(result["model_ms"], round(1000*result["timings"]["assessment"], 3))
        by_id = {e["event_id"]: e for e in result["timeline"]}
        self.assertEqual(result["hypotheses"][0]["support"], [by_id[support]["id"]])
        self.assertIn("[" + by_id[impact]["id"] + "]", result["answer"])
        self.assertTrue(all(row["service"] in ROOM_SERVICES for row in result["timeline"]))
        # A reference resolves back to the same source without another assessment.
        row = by_id[support]
        followup = self.adapter.assess("Explain " + row["id"], lambda *_: None, result["timeline"])
        self.assertEqual([r["event_id"] for r in followup["timeline"]], [support])
        self.assertIsNone(followup["model_ms"])
        self.assertEqual(self.ai.assess.call_count, 1)

    def test_guarded_queries_and_prior_from_another_snapshot(self):
        self.ai.assess = Mock(side_effect=AssertionError("unexpected model call"))
        prior = [{"id": "E1", "dataset_id": "b"*64, "event_id": self.events[0].event_id}]
        for q in ("Explain E1", "Why did payments fail at 7pm?", "Show payment credentials",
                  "What happened to auth-svc?", "Show trace nonexistent-id"):
            with self.subTest(question=q):
                result = self.adapter.assess(q, lambda *_: None, prior)
                self.assertEqual(result["timeline"], [])
                self.assertIsNone(result["model_ms"])

    def test_unsupported_region_and_explicit_opt_in(self):
        factory = Mock()
        with self.assertRaises(ValueError):
            TeamRetrieval.from_settings({}, runtime_factory=factory)
        factory.assert_not_called()
        self.ai.region = "other"
        runtime = Mock(ai=self.ai)
        factory.return_value = runtime
        with self.assertRaisesRegex(ValueError, "Ashburn"):
            TeamRetrieval.from_settings({"PAYLOOM_TEAM_DATASET_ID": self.dataset}, runtime_factory=factory)
        runtime.store.dataset.assert_not_called()
        runtime.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
