from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from API.local_chat import create_app


class LocalChatTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.client = self.open_app()

    def open_app(self):
        client = TestClient(create_app(data_dir=self.tmp.name, ui_dir=Path(self.tmp.name)/"assets"),
                            base_url="http://127.0.0.1")
        client.__enter__()
        self.addCleanup(client.__exit__, None, None, None)
        return client

    def test_cited_turn_and_session_ownership(self):
        client = self.client
        self.assertEqual(client.get("/api/v1/rooms").json()["rooms"][0]["id"],"INC-001")
        sid = client.post("/api/v1/rooms/INC-001/sessions").json()["id"]
        url = f"/api/v1/sessions/{sid}"
        payload = {"question":"Why did payments fail around 2 a.m.?","model":"evidence-only"}
        headers = {"Idempotency-Key":"request-1"}
        with patch("Integrations.chat_models._local_tags", return_value=set()):
            sent = client.post(url+"/turns", json=payload, headers=headers)
            self.assertEqual(sent.status_code, 202, sent.text)
            again = client.post(url+"/turns", json=payload, headers=headers)
            self.assertEqual(sent.json()["id"],again.json()["id"])
            self.assertEqual(client.post(url+"/turns", json=dict(payload, question="different"),
                                         headers=headers).status_code,409)
            self.assertEqual(client.post(url+"/turns", json=dict(payload, model="unknown"),
                                         headers={"Idempotency-Key":"other"}).status_code,422)
        until = monotonic()+5
        while monotonic()<until:
            turn = client.get(url).json()["turns"][0]
            if turn["status"] == "completed":
                break
            sleep(.02)
        self.assertEqual(turn["status"],"completed")
        self.assertEqual(len(turn["timeline"]),8)
        self.assertIn("[E",turn["answer"])
        self.assertIsNone(turn["model_ms"])
        self.assertTrue(any(step["name"]=="Timeline Builder" for step in turn["activity"]))
        other = TestClient(client.app,base_url="http://127.0.0.1")
        self.assertEqual(other.get(url).status_code,404)
        self.assertEqual(client.post("/api/v1/rooms/INC-001/sessions",
                                     headers={"Origin":"https://another.example"}).status_code,403)
        other.close()

    def test_busy_session_and_unavailable_model(self):
        entered, finish = Event(), Event()
        def fake_model(*_):
            entered.set()
            finish.wait(3)
            return "A cited observation [E1].","test model",12.5
        with patch("Integrations.chat_models._local_tags",return_value={"qwen2.5:1.5b"}), \
             patch("Integrations.chat_models.generate",side_effect=fake_model):
            sid = self.client.post("/api/v1/rooms/INC-001/sessions").json()["id"]
            path = f"/api/v1/sessions/{sid}"
            body = {"model":"auto","question":"Why did payments fail around 2am?"}
            self.assertEqual(self.client.post(path+"/turns",json=body,headers={"Idempotency-Key":"first"}).status_code,202)
            self.assertTrue(entered.wait(2))
            try:
                self.assertEqual(self.client.post(path+"/turns",json=body,headers={"Idempotency-Key":"second"}).status_code,409)
            finally:
                finish.set()
            for _ in range(100):
                turn=self.client.get(path).json()["turns"][0]
                if turn["status"]=="completed":
                    break
                sleep(.02)
            self.assertEqual(turn["model_ms"],12.5)
            self.assertEqual(turn["model_label"],"test model")

    def test_reload_isolation_and_scope_gap(self):
        client = self.client
        with patch("Integrations.chat_models._local_tags", return_value=set()):
            sid = client.post("/api/v1/rooms/INC-001/sessions").json()["id"]
            url = f"/api/v1/sessions/{sid}"
            result = client.post(url+"/turns",json={"model":"evidence-only","question":"What happened at 5am?"},
                                 headers={"Idempotency-Key":"outside"})
            self.assertEqual(result.status_code,202)
            for _ in range(100):
                turn=client.get(url).json()["turns"][0]
                if turn["status"]=="completed":
                    break
                sleep(.02)
            self.assertEqual(turn["timeline"],[])
            self.assertIsNone(turn["model_ms"])
            self.assertIn("outside",turn["answer"])
            new = client.post("/api/v1/rooms/INC-001/sessions").json()["id"]
            self.assertEqual(client.get(f"/api/v1/sessions/{new}").json()["turns"],[])
            self.assertEqual(client.get(url).json()["turns"][0]["id"],turn["id"])

    def test_sensitive_input_is_withheld_before_persistence(self):
        sid = self.client.post("/api/v1/rooms/INC-001/sessions").json()["id"]
        url = f"/api/v1/sessions/{sid}"
        value = "unlogged-test-marker"
        with patch("Integrations.chat_models._local_tags", return_value=set()), \
             patch("Integrations.chat_models.generate") as model:
            first = self.client.post(url+"/turns", json={"model":"evidence-only", "question":"my password is "+value},
                                     headers={"Idempotency-Key":"withheld"})
            self.assertEqual(first.status_code,202)
            for _ in range(100):
                turn = self.client.get(url).json()["turns"][0]
                if turn["status"] == "completed":
                    break
                sleep(.02)
            self.assertEqual(turn["status"], "completed")
            self.assertIn("refused",turn["answer"])
            model.assert_not_called()
            self.assertNotIn(value, str(turn))
            for dbfile in Path(self.tmp.name).glob("sessions.sqlite3*"):
                self.assertNotIn(value.encode(),dbfile.read_bytes())

    def test_citation_is_remembered_only_inside_its_session(self):
        def launch():
            sid = self.client.post("/api/v1/rooms/INC-001/sessions").json()["id"]
            return f"/api/v1/sessions/{sid}"

        def ask(url, key, question):
            response = self.client.post(url+"/turns", headers={"Idempotency-Key": key},
                                        json={"model":"evidence-only", "question":question})
            self.assertEqual(response.status_code, 202)
            for _ in range(100):
                turn = self.client.get(url).json()["turns"][-1]
                if turn["status"] == "completed":
                    return turn
                sleep(.02)
            self.fail("Local turn did not complete")

        with patch("Integrations.chat_models._local_tags", return_value=set()):
            first_room, other_room = launch(), launch()
            first = ask(first_room, "q1", "Why did payments fail around 2am?")
            followup = ask(first_room, "q2", "Show E4")
            self.assertEqual([r["event_id"] for r in followup["timeline"]],
                             [first["timeline"][3]["event_id"]])
            path = f"/turns/{followup['id']}/trace"
            seed = followup["timeline"][0]
            params = {"event_id": seed["event_id"]}
            trace = self.client.get(first_room + path, params=params).json()["events"]
            self.assertGreater(len(trace), 1)
            self.assertEqual({e["trace_id"] for e in trace}, {seed["trace_id"]})
            self.assertEqual([e["id"] for e in trace if e["id"]], [seed["id"]])
            self.assertEqual(self.client.get(first_room).json()["turns"][-1], followup)
            self.assertEqual(self.client.get(other_room + path, params=params).status_code, 404)
            self.assertEqual(self.client.get(first_room + path, params={"event_id": "missing"}).status_code, 404)
            other = TestClient(self.client.app, base_url="http://127.0.0.1")
            self.addCleanup(other.close)
            self.assertEqual(other.get(first_room + path, params=params).status_code, 404)
            self.assertEqual(ask(other_room, "q1", "Show E4")["timeline"], [])

    def test_team_profile_uses_existing_assessment_without_second_chat(self):
        from unittest.mock import Mock

        team = Mock(dataset_id="approved", label="Oracle READY dataset", services=["payments-svc"])
        team.assess.return_value = {
            "timeline":[{"id":"E1","service":"payments-svc"}], "answer":"Observed a timeout [E1].",
            "model_label":"OCI · Gemini 2.5 Flash","model_ms":15.1,
        }
        with TemporaryDirectory() as folder, \
             TestClient(create_app(data_dir=folder, team=team), base_url="http://127.0.0.1") as client, \
             patch("Integrations.chat_models.generate") as local_model:
            profiles = client.get("/api/v1/model-profiles").json()["profiles"]
            self.assertEqual({p["id"] for p in profiles if p["available"]}, {"auto", "team-gemini", "team-flash-lite", "team-grok"})
            sid = client.post("/api/v1/rooms/INC-001/sessions").json()["id"]
            url = f"/api/v1/sessions/{sid}"
            sent = client.post(url+"/turns", headers={"Idempotency-Key":"team"},
                               json={"model":"team-gemini","question":"Why did payments fail around 2am?"})
            self.assertEqual(sent.status_code,202)
            for _ in range(100):
                turn = client.get(url).json()["turns"][0]
                if turn["status"] == "completed":
                    break
                sleep(.02)
            self.assertEqual(turn["answer"],team.assess.return_value["answer"])
            self.assertEqual(turn["model_ms"],15.1)
            local_model.assert_not_called()
            team.assess.assert_called_once()
            self.assertEqual(team.assess.call_args.kwargs["model"], "team-gemini")
        team.close.assert_called_once()
