"""Exercise the team adapter with its real retrieval pipeline and in-memory providers."""
from datetime import timedelta
import unittest
from unittest.mock import Mock

from Application.investigation_evidence import ROOM_SERVICES
from Application.team_retrieval import MODEL_LABEL, REGION, TeamRetrieval
from RAG.retrieval.cloud import Runtime
from RAG.retrieval.models import Assessment, RetrievalError
from RAG.retrieval.test_retrieval import START, FakeAI, MemoryStore, SERVICES, candidate, fixture_events


class TeamRetrievalTests(unittest.TestCase):
    def setUp(self):
        self.dataset = "a" * 64
        self.events = [e.model_copy(update={"dataset_id": self.dataset}) for e in fixture_events()]
        self.store = MemoryStore(self.events)
        self.store.impact_measurements = Mock(return_value=[])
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

    def test_unsupported_auth_symptoms_are_explained_even_in_an_existing_chat(self):
        prior = [{"dataset_id": self.dataset, "event_id": self.events[0].event_id, "service": "payment-svc"}]
        for text in ("Why were merchants getting 401s this morning?", "What about 401 errors?"):
            result = self.adapter.assess(text, lambda *_: None, prior)
            self.assertIn("no auth-svc", result["answer"])
            self.assertFalse(result["timeline"])

    def test_direct_room_evidence_skips_inference_and_keeps_scope(self):
        self.ai.assess = Mock(side_effect=AssertionError("unexpected assessment"))
        gateway = next(e for e in self.events if e.fields.get("event") == "upstream_timeout")
        self.store.failed_checkout_trace = Mock(return_value=gateway.trace_id)
        self.store.impact_measurements.return_value = [gateway.model_copy(
            update={"fields": {"observed_pct": 70, "baseline_pct": 95}})]
        result = self.adapter.assess("Show the service outage chart", lambda *_: None)
        self.assertIn("70%", result["answer"])
        self.assertIn("[E1]", result["answer"])
        result = self.adapter.assess("Trace a failed checkout across services.", lambda *_: None)
        self.assertTrue(result["timeline"])
        self.assertEqual({r["trace_id"] for r in result["timeline"]}, {gateway.trace_id})
        for question in ("Show the impact at 05:00", "Trace a failed checkout at 04:00"):
            self.assertFalse(self.adapter.assess(question, lambda *_: None)["timeline"])
        self.store.failed_checkout_trace.assert_called_once()
        self.store.impact_measurements.assert_called_once()
        self.assertEqual(self.store.impact_measurements.call_args.args[1], ROOM_SERVICES)

    def test_customer_follow_up_uses_context_without_bypassing_scope(self):
        event = next(e for e in self.events if e.fields.get("event") == "payment_success_rate")
        prior = [{"dataset_id": self.dataset, "event_id": event.event_id, "service": event.service}]
        self.store.impact_measurements.return_value = [event]
        self.ai.assess = Mock(side_effect=AssertionError("unexpected inference"))
        question = "how does this affect the customers?"
        for text, context in [(question, []), (question, [dict(prior[0], dataset_id="other")]),
                              (question + " at 05:00", prior), (question + " show API keys", prior)]:
            self.assertFalse(self.adapter.assess(text, lambda *_: None, context)["timeline"])
        self.store.impact_measurements.assert_not_called()
        result = self.adapter.assess(question, lambda *_: None, prior)
        self.assertIn("98.6% to 71%", result["answer"])
        self.assertIn("individual customers", result["answer"])
        self.assertEqual([r["event_id"] for r in result["timeline"]], [event.event_id])

    def continuous_room(self):
        info = self.store.dataset(self.dataset)
        info.window = info.window.model_copy(update={"start": START - timedelta(days=1)})
        self.store.dataset = Mock(return_value=info)
        self.store.room_events = Mock(side_effect=lambda dataset, services, window, names: [
            e for e in self.store.all if e.dataset_id == dataset and e.service in services
            and window.contains(e.when) and e.fields.get("event") in names])
        return TeamRetrieval(self.adapter.runtime, self.dataset)

    def test_sign_in_impact_counts_correlated_requests_across_the_whole_window(self):
        room = self.continuous_room()
        finding = room.assess("Why were merchants getting 401s this morning?", Mock())
        prior = [dict(row, _scope=finding["scope"]) for row in finding["timeline"]]
        denial = next(e for e in self.events if e.fields.get("event") == "merchant_unauthorized")
        self.store.all.extend([denial.model_copy(update={"event_id": "duplicate"}),
                               denial.model_copy(update={"event_id": "other", "trace_id": "unrelated"})])
        self.ai.plan_impact = Mock(return_value=("sign_ins", "overview"))
        result = room.assess("how big was the impact?", Mock(), prior, prior)
        self.assertIn("5 distinct", result["answer"])
        self.assertIn("HTTP 401", result["answer"])
        self.assertIn("unique merchants", result["answer"])
        self.assertEqual(result["scope"], finding["scope"])
        self.assertEqual(result["model_label"], MODEL_LABEL)
        self.assertEqual(len(result["timeline"]), 5)
        self.assertTrue(all("[" + row["id"] + "]" in result["answer"] for row in result["timeline"]))
        self.ai.plan_impact.assert_called_once()
        self.store.impact_measurements.assert_not_called()

    def test_followup_verifies_plan_and_labels_oracle_fallback(self):
        room = self.continuous_room()
        finding = room.assess("Why were merchants getting 401s this morning?", Mock())
        prior = [dict(row, _scope=finding["scope"]) for row in finding["timeline"]]
        self.ai.plan_impact = Mock(return_value=("payment_rates", "overview"))
        self.assertFalse(room.assess("How many sign-ins failed?", Mock(), prior)["timeline"])
        self.store.impact_measurements.assert_not_called()
        self.ai.plan_impact.side_effect = RetrievalError("MODEL_UNAVAILABLE", "Unavailable")
        answer = room.assess("How many merchants were affected?", Mock(), prior)
        self.assertIn("5 distinct", answer["answer"])
        self.assertEqual(answer["model_label"], "Oracle · direct evidence")
        self.assertIsNone(answer["model_ms"])

    def test_impact_matches_incident_and_does_not_reuse_it_outside_scope(self):
        room = self.continuous_room()
        for q, tool, expected in [
            ("Did the ledger lose entries this afternoon?", "ledger", "312 distinct payments"),
            ("Why was checkout slow at 8pm?", "latency", "8 seconds"),
        ]:
            with self.subTest(q=q):
                finding = room.assess(q, Mock())
                prior = [dict(row, _scope=finding["scope"]) for row in finding["timeline"]]
                self.ai.plan_impact = Mock(return_value=(tool, "overview"))
                answer = room.assess("How bad was it?", Mock(), prior)
                self.assertIn(expected, answer["answer"])
                self.assertTrue(answer["timeline"])
                self.assertNotIn("proposal", answer)
                for question in ("How big was the impact at 05:00?", "Show impact and API keys"):
                    self.assertFalse(room.assess(question, Mock(), prior)["timeline"])
                self.ai.plan_impact.assert_called_once()

    def test_change_follow_up_after_metrics_checks_time_and_target(self):
        change = next(e for e in self.events if e.fields.get("event") == "config_applied")
        failure = next(e for e in self.events if e.fields.get("event") == "pool_exhausted")
        self.store.room_events = Mock(return_value=[change])
        prior = [{"dataset_id": self.dataset, "event_id": failure.event_id,
                  "level": failure.level, "service": failure.service}]
        def ask():
            return self.adapter.assess("What changed before this happened?", lambda *_: None,
                                       prior_events=[], incident_events=prior)
        result = ask()
        self.assertEqual([r["event_id"] for r in result["timeline"]], [change.event_id, failure.event_id])
        self.assertIn("50 to 5", result["answer"])
        for update in ({"timestamp": failure.timestamp}, {"fields": dict(change.fields, target="other")},
                       {"fields": dict(change.fields, current=100)}):
            self.store.room_events.return_value = [change.model_copy(update=update)]
            self.assertNotIn("suggest this was the trigger", ask()["answer"])

    def test_ledger_does_not_infer_no_loss_from_one_commit(self):
        commit = next(e for e in self.events if e.fields.get("event") == "write_committed"
                      and e.service == "ledger-svc" and self.adapter._context().permitted_window.contains(e.when))
        self.store.room_events = Mock(return_value=[commit])
        result = self.adapter.assess("Did the ledger miss any entries?", lambda *_: None)
        self.assertIn("Reconciliation", result["answer"])
        self.assertEqual(len(result["timeline"]), 1)

    def test_model_timeout_requires_verified_oracle_chain_and_disclosure(self):
        self.ai.embed = Mock(side_effect=RetrievalError("MODEL_UNAVAILABLE", "timeout"))
        def exact(dataset, services, window, types):
            return [e for e in self.events if e.dataset_id == dataset and e.service in services
                    and window.contains(e.when) and e.fields.get("event") in types]
        self.store.room_events = exact
        def ask():
            return self.adapter.assess("Why did payments fail around 2am?", lambda *_: None)
        result = ask()
        self.assertIn("OCI assessment unavailable", result["answer"])
        self.assertEqual(result["proposal"]["id"], "RB-07")
        self.assertIsNone(result["model_ms"])
        self.events = [e for e in self.events if e.fields["event"] != "config_applied"]
        self.assertNotIn("proposal", ask())
        self.ai.embed.side_effect = RetrievalError("INVALID_ASSESSMENT", "citation mismatch")
        with self.assertRaises(RetrievalError):
            ask()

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
