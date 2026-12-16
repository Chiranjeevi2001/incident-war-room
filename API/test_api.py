import json
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

from Agents.models import Window
from RAG.retrieval.models import DatasetInfo, TimeWindow

from .app import graph_status, make_policy, public_record, safe_state, run_record
from .app import app as api_app
from fastapi.testclient import TestClient


class ApiProjectionTests(unittest.TestCase):
    def test_progress_and_private_model_content_are_not_returned(self):
        state = {"status":"investigating", "timeline":[{"event_id":"E1", "message":"safe"}],
                 "internal_prompt":"must not be returned", "hypotheses":[]}
        visible = safe_state(state)
        self.assertEqual(visible["timeline_event_ids"], ["E1"])
        self.assertNotIn("internal_prompt", json.dumps(visible))

    def test_graph_interrupts_map_to_ui_lifecycle_statuses(self):
        interrupt = SimpleNamespace(value={"type":"remediation_review"})
        self.assertEqual(graph_status(SimpleNamespace(interrupts=[interrupt], values={})), "awaiting_remediation_review")
        self.assertEqual(graph_status(SimpleNamespace(interrupts=[], values={"status":"completed"})), "completed")

    def test_policy_is_limited_to_dataset_services_and_coverage_window(self):
        info = DatasetInfo(dataset_id="D", model="m", dimensions=1, region="r", services=["payments-svc", "fraud-svc"],
            window=TimeWindow(start="2026-12-15T01:45:00+05:30", end="2026-12-15T02:15:00+05:30"), coverage_verified=True)
        policy = make_policy(info)
        self.assertEqual(policy.dataset_ids, frozenset({"D"}))
        self.assertEqual(policy.services, frozenset({"payments-svc", "fraud-svc"}))
        self.assertEqual(policy.permitted_window.minutes, 30)

    def test_public_record_contains_progress_without_thread_id(self):
        row = {"id":"inv", "dataset_id":"D", "status":"investigating", "revision":2,
               "created_at":datetime.now(timezone.utc), "updated_at":datetime.now(timezone.utc),
               "request":json.dumps({"question":"why", "incident_time":None}), "state":"{}",
               "progress":json.dumps({"stage":"retrieve", "message":"Searching authorized evidence"}),
               "error_code":None, "thread_id":"private-thread"}
        result = public_record(row)
        self.assertEqual(result["stage"], "retrieve")
        self.assertNotIn("thread_id", result)


class ApiRouteTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(api_app)
        api_app.state.store = FakeStore()
        api_app.state.policy = SimpleNamespace(dataset_ids=frozenset({"D"}), environments=frozenset({"demo"}),
            services=frozenset({"payments-svc"}), principal_id="local-demo",
            permitted_window=Window(start="2026-12-15T01:45:00+05:30", end="2026-12-15T02:15:00+05:30"))
        api_app.state.tasks = {"inv-1": object()}

    def tearDown(self):
        for name in ("store", "policy", "tasks"):
            if hasattr(api_app.state, name):
                delattr(api_app.state, name)

    def test_health_and_thread_private_status_route(self):
        self.assertEqual(self.client.get("/health").status_code, 200)
        response = self.client.get("/api/v1/investigations/inv-1")
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("thread_id", response.json())

    def test_create_rejects_out_of_policy_dataset_and_service(self):
        headers = {"Idempotency-Key":"create-1"}
        wrong_data = self.client.post("/api/v1/investigations", headers=headers,
            json={"dataset_id":"OTHER", "question":"Why?"})
        self.assertEqual(wrong_data.status_code, 404)
        wrong_service = self.client.post("/api/v1/investigations", headers=headers,
            json={"dataset_id":"D", "question":"Why?", "service_hint":"ledger-svc"})
        self.assertEqual(wrong_service.status_code, 422)

    def test_create_persists_before_returning_accepted(self):
        response = self.client.post("/api/v1/investigations", headers={"Idempotency-Key":"create-2"},
            json={"dataset_id":"D", "question":"Why?"})
        self.assertEqual(response.status_code, 202)
        self.assertTrue(api_app.state.store.created)

    def test_sse_replays_named_safe_events_and_event_ids(self):
        with self.client.stream("GET", "/api/v1/investigations/inv-1/events") as response:
            self.assertEqual(response.status_code, 200)
            lines = response.iter_lines()
            self.assertEqual(next(lines), "id: 1")
            self.assertEqual(next(lines), "event: stage")
            data = next(lines)
            self.assertIn('"message":"Searching authorized evidence"', data)

    def test_runbook_approval_is_a_revision_checked_publication_action(self):
        api_app.state.store.row["status"] = "awaiting_runbook_approval"
        api_app.state.store.row["revision"] = 4
        response = self.client.post("/api/v1/investigations/inv-1/runbook-publications",
            headers={"Idempotency-Key":"publish-1"},
            json={"expected_revision":4, "decision":"approve"})
        self.assertEqual(response.status_code, 202)
        self.assertEqual(api_app.state.store.queued["route"], "runbook_publication")
        self.assertEqual(api_app.state.store.queued["answer"], {"decision":"approve"})

    def test_runbook_publication_rejects_unknown_decision(self):
        api_app.state.store.row["status"] = "awaiting_runbook_approval"
        response = self.client.post("/api/v1/investigations/inv-1/runbook-publications",
            headers={"Idempotency-Key":"publish-bad"},
            json={"expected_revision":1, "decision":"publish_anyway"})
        self.assertEqual(response.status_code, 422)
        self.assertIsNone(api_app.state.store.queued)

class RecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_inflight_decision_is_not_resubmitted_after_restart(self):
        class Store:
            def __init__(self):
                self.status = None
                self.events = []
            def get(self, _):
                return {"status": "investigating", "thread_id": "thread", "pending": {"route": "report_review", "answer": {"decision": "approve"}}}
            def set_status(self, _, status, **kwargs):
                self.status = status
                self.error = kwargs.get("error_code")
            def append_event(self, *args):
                self.events.append(args)
        store = Store()
        investigator = SimpleNamespace(resume=AsyncMock())
        app = SimpleNamespace(state=SimpleNamespace(store=store, investigator=investigator, tasks={}))
        await run_record(app, "inv-1", recovering=True)
        investigator.resume.assert_not_awaited()
        self.assertEqual(store.status, "recovery_required")
        self.assertEqual(store.error, "ACTION_OUTCOME_UNKNOWN")

    async def test_queued_decision_resumes_and_commits_state_together(self):
        class Store:
            def get(self, _):
                return {"status": "queued", "thread_id": "thread", "pending": {"route": "report_review", "answer": {"decision": "approve"}}}
            def set_status(self, *args, **kwargs):
                pass
            def append_event(self, *args):
                pass
            def finish_action(self, investigation_id, status, state):
                self.finished = (investigation_id, status, state)
        store = Store()
        snapshot = SimpleNamespace(interrupts=[], values={"status": "completed"})
        investigator = SimpleNamespace(resume=AsyncMock(), graph=SimpleNamespace(aget_state=AsyncMock(return_value=snapshot)))
        app = SimpleNamespace(state=SimpleNamespace(store=store, investigator=investigator, tasks={}))
        await run_record(app, "inv-1", recovering=True)
        investigator.resume.assert_awaited_once()
        self.assertEqual(store.finished, ("inv-1", "completed", {"status": "completed"}))


class FakeStore:
    def __init__(self):
        now = datetime.now(timezone.utc)
        self.row = {"id":"inv-1", "dataset_id":"D", "thread_id":"private", "status":"investigating",
            "revision":1, "request":json.dumps({"question":"why", "incident_time":None}), "state":"{}",
            "pending":None, "progress":None, "error_code":None, "created_at":now, "updated_at":now}
        self.created = False
        self.queued = None

    def get(self, investigation_id):
        return self.row if investigation_id == "inv-1" else None

    def list(self, limit):
        return [self.row]

    def events_after(self, investigation_id, event_id):
        if event_id == 0:
            return [{"id":1, "type":"stage", "data":{"stage":"retrieve", "status":"started", "message":"Searching authorized evidence"}, "created_at":datetime.now(timezone.utc).isoformat()}]
        return []

    def create(self, **kwargs):
        self.created = True
        return {"investigation_id":"inv-1", "dataset_id":"D", "status":"queued", "revision":1,
            "created_at":datetime.now(timezone.utc).isoformat()}

    def queue_action(self, **kwargs):
        self.queued = kwargs
        return {"investigation_id":kwargs["investigation_id"], "status":"queued",
                "revision":kwargs["expected_revision"] + 1}


if __name__ == "__main__":
    unittest.main()
