"""Immutable, owner-scoped review decisions in the session API."""
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
import unittest
from unittest.mock import Mock

from fastapi.testclient import TestClient
from API.local_chat import create_app
from Application.incident_signals import propose


class ReviewTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.team = Mock(dataset_id="D", label="test", services=["ledger-svc"], continuous=False)
        self.team.assess.return_value = dict(
            answer="Evidence [E1]", timeline=[dict(id="E1", dataset_id="D", event_id="id")],
            model_label=None, model_ms=None, hypotheses=[dict(summary="failure")],
            proposal=propose("RB-15", "ledger-svc", "Reconcile first."))
        app = create_app(data_dir=folder.name, team=self.team, ui_dir=Path(folder.name)/"assets")
        self.client = self.enterContext(TestClient(app, base_url="http://127.0.0.1"))
        sid = self.client.post("/api/v1/rooms/INC-001/sessions").json()["id"]
        self.path = f"/api/v1/sessions/{sid}"
        self.url = self.submit("one")

    def submit(self, key):
        turn = self.client.post(self.path+"/turns", headers={"Idempotency-Key": key},
                                json=dict(question="Did any writes fail?", model="auto")).json()
        until = monotonic() + 3
        while monotonic() < until:
            if self.client.get(self.path).json()["turns"][-1]["status"] == "completed":
                return self.path + "/turns/" + turn["id"] + "/decision"
            sleep(.02)
        self.fail("Test investigation did not finish")

    def test_confirmation_isolation_replay_and_report_versions(self):
        body = dict(action="approve", runbook_id="RB-15")
        other = TestClient(self.client.app, base_url="http://127.0.0.1")
        self.assertEqual(other.post(self.url, json=body).status_code, 404)
        self.assertEqual(self.client.post(self.url, json=body).status_code, 422)
        self.assertEqual(self.client.post(self.url, json=dict(body, confirmation="RB-12")).status_code, 422)
        self.assertEqual(self.client.post(self.url, json=dict(action="swap",runbook_id="RB-09")).status_code, 422)
        first = self.client.get(self.path+"/reports/1").json()
        body["confirmation"] = "RB-15"
        saved = self.client.post(self.url, json=body)
        self.assertEqual(saved.status_code, 200)
        self.assertEqual(self.client.post(self.url, json=body).json(), saved.json())
        self.assertEqual(self.client.post(self.url, json=dict(body, action="reject")).status_code, 409)
        self.assertEqual(self.client.get(self.path+"/reports/1").json(), first)
        second = self.client.get(self.path+"/reports/2").json()
        self.assertIn("Approved RB-15", second["decision"])
        self.assertIn("No action was executed", second["decision"])
        self.assertEqual(len(second["turns"]), 2)

    def test_superseded_proposals_rejection_and_alternative(self):
        newer = self.submit("two")
        body = dict(action="reject", runbook_id="RB-15")
        self.assertEqual(self.client.post(self.url, json=body).status_code, 409)
        self.assertIn("Rejected", self.client.post(newer, json=body).json()["answer"])
        replacement = self.client.post(self.submit("three"), json=dict(action="swap",runbook_id="RB-03"))
        self.assertIn("Replaces RB-15", replacement.json()["answer"])
