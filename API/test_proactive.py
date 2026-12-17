"""Local dispatcher tests with durable case and graph stores; no Oracle or OCI calls."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from fastapi import HTTPException
from starlette.datastructures import State

from API.app import StartRequest, create_investigation, enqueue_start, list_investigations, visible_case_runtime
from API.proactive import dispatch_one, runtime_for, score_pending
from API.proactive_store import Inbox
from Application.proactive_rules import build_windows
from Application.proactive_svm import OracleShadowScorer
from Application.test_proactive_rules import BASE, gateway, item
from RAG.ingestion.proactive_feed import Feed, stage_receipt
from evaluation.replay_sqlite import SQLiteStore


def receipt(dataset, *events):
    return {"dataset_id": dataset, "ready_at": BASE.isoformat(),
            "ingested_at": BASE.isoformat(), "windows": build_windows(events)}


def page(inbox):
    return inbox.page(None, None, None, None, None, 100, 0)


class ProactiveDispatcherTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.inbox = Inbox(self.root, "feed", "replay")
        store = SQLiteStore(self.root / "graph.sqlite")
        store.initialize()
        policy = SimpleNamespace(dataset_ids={"first"}, principal_id="test-operator",
                                 environments={"demo"}, services={"api-gateway"},
                                 permitted_window=SimpleNamespace(start=BASE, end=BASE + timedelta(days=1)))
        self.app = SimpleNamespace(state=SimpleNamespace(store=store, policy=policy, proactive=self.inbox,
            investigator=SimpleNamespace(guardrails=SimpleNamespace(check=AsyncMock()))))

    async def test_svm_only_never_opens_an_investigation(self):
        traffic = item(1, 15, "api-gateway", "sale_traffic", observed_rps=4000, baseline_rps=1000)
        self.inbox.project(receipt("first", traffic))
        self.assertEqual(score_pending(self.inbox, lambda ws: [
            {"verdict": "flagged", "score": 0.99, "model": "PLSVM_UNIT", "reason": None} for _ in ws]), 1)
        self.assertEqual(page(self.inbox)["shadow_flagged"], 1)
        self.assertFalse(await dispatch_one(self.app, self.inbox))
        self.assertEqual(page(self.inbox)["cases"], [])
        self.assertEqual(self.app.state.store.list(10), [])
        self.app.state.investigator.guardrails.check.assert_not_awaited()

    async def test_oracle_scoring_outage_does_not_block_rule_start(self):
        self.inbox.project(receipt("first", gateway(1, 5)))
        connection = Mock()
        connection.cursor.side_effect = RuntimeError("private connection failure")
        score_pending(self.inbox, OracleShadowScorer(connection, "PLSVM_UNIT").score_windows)
        self.assertTrue(await dispatch_one(self.app, self.inbox))
        snapshot = page(self.inbox)
        case, = snapshot["cases"]
        self.assertEqual(case["status"], "linked")
        self.assertTrue(case["investigation_id"])
        self.assertEqual(snapshot["windows"][0]["shadow"]["verdict"], "unavailable")
        self.assertNotIn("private connection failure", json.dumps(snapshot))

    async def test_same_receipt_and_lost_response_stay_pinned_after_restart(self):
        first = receipt("first", gateway(1, 5))
        self.inbox.project(first)
        self.inbox.project(first)
        sent = []

        async def accept_then_lose_once(app, body, key, **kwargs):
            sent.append((body.model_dump(mode="json"), key))
            result = await enqueue_start(app, body, key, **kwargs)
            if len(sent) == 1:
                raise TimeoutError("lost response after durable graph create")
            return result

        with patch("API.app.enqueue_start", side_effect=accept_then_lose_once):
            with patch("API.proactive_store.time.time", return_value=1000):
                self.assertTrue(await dispatch_one(self.app, self.inbox))
            restarted = Inbox(self.root, "feed", "replay")
            # An overlapping snapshot may add evidence, but cannot replace the initial request.
            restarted.project(receipt("second", gateway(1, 5), gateway(2, 125)))
            with patch("API.proactive_store.time.time", return_value=1010):
                self.assertTrue(await dispatch_one(self.app, restarted))
                self.assertFalse(await dispatch_one(self.app, restarted))
        self.assertEqual(sent[0], sent[1])
        self.assertEqual(sent[0][0]["dataset_id"], "first")
        case, = page(restarted)["cases"]
        graph, = self.app.state.store.list(10)
        self.assertEqual((case["investigation_id"], case["dataset_id"]), (graph["id"], "first"))
        self.assertEqual({ev["event_id"] for ev in case["evidence"]}, {"id-1", "id-2"})
        self.assertEqual(page(restarted)["window_total"], 3)

    async def test_expired_final_lease_and_explicit_retry_reuse_the_same_case(self):
        self.inbox.project(receipt("first", gateway(1, 5)))
        claim = self.inbox.next_start()
        with self.inbox.db(write=True) as db:
            db.execute("UPDATE cases SET attempts=8,retry_at=0 WHERE id=?", (claim["id"],))
        self.assertEqual(self.inbox.next_start()["id"], claim["id"])
        self.inbox.start_result(claim["id"])
        self.assertIsNone(self.inbox.next_start())
        self.assertTrue(self.inbox.retry_failed(claim["id"]))
        self.assertTrue(await dispatch_one(self.app, self.inbox))
        self.assertFalse(self.inbox.retry_failed(claim["id"]))
        self.assertEqual(len(self.app.state.store.list(10)), 1)

    def test_two_dispatchers_cannot_claim_the_same_live_lease(self):
        self.inbox.project(receipt("first", gateway(1, 5)))
        start = Barrier(2)
        def claim():
            start.wait(timeout=5)
            return self.inbox.next_start()
        with ThreadPoolExecutor(max_workers=2) as workers:
            results = [workers.submit(claim) for _ in range(2)]
            self.assertEqual(sum(f.result(timeout=10) is not None for f in results), 1)

    def test_recovery_before_a_fresh_breach_across_receipts(self):
        self.inbox.project(receipt("first", gateway(1, 5)))
        recovery = item(2, 60, "api-gateway", "gateway_rate_normal", observed_pct=0.2, status=504)
        self.inbox.project(receipt("second", recovery, gateway(3, 125)))
        cases = sorted(page(self.inbox)["cases"], key=lambda c: c["start"])
        self.assertEqual([c["dataset_id"] for c in cases], ["first", "second"])
        self.assertEqual(cases[0]["recoveries"][0]["event_id"], "id-2")
        self.assertIsNone(cases[1]["recovered"])

    def test_ten_minute_gap_between_service_windows_matches_across_receipts(self):
        self.inbox.project(receipt("first", gateway(1, 5)))
        self.inbox.project(receipt("second", gateway(2, 720)))
        case, = page(self.inbox)["cases"]
        self.assertEqual([t["event_id"] for t in case["evidence"]], ["id-1", "id-2"])

    def test_distinct_replay_and_live_feeds_use_distinct_graph_idempotency_keys(self):
        keys = []
        for stream, mode in (("feed", "replay"), ("feed", "ingestion"), ("another-feed", "ingestion")):
            inbox = Inbox(self.root, stream, mode)
            inbox.project(receipt("first", gateway(1, 5)))
            keys.append(inbox.next_start()["id"])
        self.assertEqual(len(set(keys)), 3)

    def test_unknown_dataset_cannot_build_a_proactive_runtime(self):
        self.app.state.proactive_feed = Feed("demo", "test", "ns", "bucket", "synthetic/payloom", ["api-gateway"])
        with self.assertRaises(LookupError):
            runtime_for(self.app, "never-published")
        self.assertFalse(self.inbox.contains("never-published"))

    async def test_public_create_cannot_claim_dispatcher_identity(self):
        body = StartRequest(question="Investigate checkout", dataset_id="first")
        with self.assertRaises(HTTPException) as denied:
            await create_investigation(body, SimpleNamespace(app=self.app), "auto:spoof")
        self.assertEqual(denied.exception.status_code, 422)
        self.assertEqual(self.app.state.store.list(10), [])

    async def test_list_rechecks_feed_membership_and_current_policy_on_every_request(self):
        state = self.app.state = State(vars(self.app.state))
        state.proactive_feed = Feed("demo", "test", "ns", "bucket", "synthetic/payloom", ["api-gateway"])
        state.evidence_pool = object()
        state.investigator.for_policy = Mock(return_value=state.investigator)
        state.store.dataset = Mock(return_value=SimpleNamespace(
            dataset_id="second", services=["api-gateway"], window=state.policy.permitted_window))
        self.inbox.project(receipt("second", gateway(1, 5)))
        for dataset in ("first", "second", "unregistered"):
            state.store.create(investigation_id=dataset, dataset_id=dataset, thread_id=dataset,
                request_payload={"environment": "demo", "service_hint": "api-gateway", "question": dataset},
                principal="test-operator", idem_key=dataset, body_hash=dataset)
        request = SimpleNamespace(app=self.app)
        async def visible_ids():
            return {r["investigation_id"] for r in (await list_investigations(request))["items"]}
        with patch.dict(os.environ, {"PAYLOOM_DEMO_PRINCIPAL": "test-operator", "PAYLOOM_ALLOWED_SERVICES": "api-gateway"}):
            self.assertEqual(await visible_ids(), {"first", "second"})
            state.store.dataset.assert_called_once()
            state.proactive = Inbox(self.root, "new-feed", "ingestion")
            self.assertEqual(await visible_ids(), {"first"})
            state.proactive = self.inbox
            state.store.dataset.return_value.services = ["payments-svc"]
            self.assertEqual(await visible_ids(), {"first"})
            state.proactive = None
            self.assertEqual(await visible_ids(), {"first"})
            state.policy = SimpleNamespace(**(vars(state.policy) | {"services": {"payments-svc"}}))
            self.assertEqual(await visible_ids(), set())

    def test_followup_cannot_expose_a_previous_turn_after_policy_narrows(self):
        scoped = self.app.state.policy
        state = self.app.state
        state.store.turns = Mock(return_value=[{"request": {}, "state": {"retrieval_plan": {
            "services": ["payments-svc"], "window": {"start": BASE.isoformat(),
                "end": (BASE + timedelta(minutes=2)).isoformat()}}}}])
        current = {"id": "i", "dataset_id": "first", "request": {"followup_explicit_time": False,
                   "service_hint": "api-gateway", "environment": "demo"}, "state": {"owner_id": scoped.principal_id}}
        self.assertIsNone(visible_case_runtime(self.app, current, {}))
        state.store.turns.return_value[0]["state"]["retrieval_plan"]["services"] = ["api-gateway"]
        self.assertIsNotNone(visible_case_runtime(self.app, current, {}))
        current["state"]["owner_id"] = "other-operator"
        self.assertIsNone(visible_case_runtime(self.app, current, {}))

    def test_foreign_bucket_does_not_stage_work(self):
        feed = Feed("demo", "test", "ns", "bucket", "synthetic/payloom", ["api-gateway"])
        source = ("id", "ns", "other-bucket", "synthetic/payloom/api-gateway/2026-12-01_log.jsonl")
        connection = Mock()
        self.assertFalse(stage_receipt(connection, feed, "d", "m", {"services": ["api-gateway"]}, [source], [], None))
        connection.cursor.assert_not_called()
