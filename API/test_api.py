import asyncio
import json
import threading
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from Agents.models import Window
from RAG.retrieval.models import DatasetInfo, TimeWindow

from .app import graph_status, make_policy, public_record, safe_state, run_record, queue_worker, recovery_decision, worker_db_call, citation_target, resolve_citation_turn, start_payload, execution_error_code
from .app import app as api_app
from fastapi.testclient import TestClient


class ApiProjectionTests(unittest.TestCase):
    def test_model_failures_have_sanitized_actionable_codes(self):
        from Agents.oci_agents import AgentOutputError
        from oci.exceptions import ServiceError
        self.assertEqual(execution_error_code(AgentOutputError('private content')), 'MODEL_INVALID_OUTPUT')
        self.assertEqual(execution_error_code(ServiceError(503, 'Unavailable', {}, 'private details')), 'MODEL_UNAVAILABLE')
        self.assertEqual(execution_error_code(ValueError('private details')), 'INVESTIGATION_FAILED')

    def test_followup_context_includes_only_bounded_structured_human_decisions(self):
        prior={'request':{'question':'Original'}, 'state':{'timeline':[{'event_id':'E1'}],
                'review':{'decision':'approved','comment':'private free text','proposal_snapshot':{'id':'RB-15'}},
                'report_review':{'decision':'approve'}}}
        current={'request':{'question':'Follow-up'},'state':{}}
        st=SimpleNamespace(turns=lambda _: [prior,current])
        payload=start_payload(st,{'request':{'question':'Follow-up'}},'i','user')
        self.assertEqual(payload['prior_context_event_ids'],['E1'])
        self.assertEqual(payload['prior_human_decisions'][0],{'kind':'remediation','decision':'approved','runbook_id':'RB-15'})
        self.assertNotIn('private free text',json.dumps(payload))

    def test_citation_target_requires_one_known_canonical_id(self):
        event_id = 'a' * 64
        state = {'timeline':[{'event_id':event_id}], 'retrieval_plan':{'services':['payments-svc']}}
        self.assertEqual(citation_target('Explain citation '+event_id, state), event_id)
        self.assertIsNone(citation_target('Investigate '+event_id, state))
        self.assertIsNone(citation_target('Explain '+('b'*64), state))
        self.assertIsNone(citation_target('Explain '+event_id+' '+('b'*64), state))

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
        self.assertEqual(result["question"], "why")
        self.assertNotIn("thread_id", result)

    def test_accepted_action_is_not_shown_as_still_pending(self):
        now=datetime.now(timezone.utc)
        row={'id':'i','dataset_id':'D','status':'queued','revision':2,'created_at':now,'updated_at':now,
             'request':'{}','state':json.dumps({'current_action':{'type':'remediation_review'}}),'progress':None,'error_code':None}
        self.assertIsNone(public_record(row)['current_action'])


class QueueWorkerTests(unittest.IsolatedAsyncioTestCase):
    async def test_citation_turn_resolves_original_record_without_a_graph_run(self):
        from Agents.models import Event
        event_id='a'*64
        plan={'window':{'start':'2026-12-15T01:45:00+05:30','end':'2026-12-15T02:15:00+05:30'},'services':['payments-svc'],'search_query':'payments'}
        event=Event(dataset_id='D',event_id=event_id,timestamp='2026-12-15T02:00:00+05:30',service='payments-svc',level='ERROR',message='source text',source_ref={})
        investigator=SimpleNamespace(evidence=SimpleNamespace(resolve=AsyncMock(return_value=[event])),guardrails=SimpleNamespace(check=AsyncMock()))
        app=SimpleNamespace(state=SimpleNamespace(store=SimpleNamespace(dataset=lambda *a,**k:None),evidence_pool=object(),investigator=investigator,policy=SimpleNamespace(services={'payments-svc'})))
        result=await resolve_citation_turn(app,{'dataset_id':'D'},{'citation_lookup_id':event_id,'citation_lookup_plan':plan})
        self.assertEqual(result['report']['cited_event_ids'],[event_id])
        self.assertIn('source text',result['report']['text'])

    async def test_cancellation_waits_for_inflight_database_call(self):
        entered, release = threading.Event(), threading.Event()
        def slow_write():
            entered.set()
            release.wait(2)
        task = asyncio.create_task(worker_db_call(slow_write))
        self.assertTrue(await asyncio.to_thread(entered.wait, 1))
        task.cancel()
        await asyncio.sleep(0.01)
        self.assertFalse(task.done())
        release.set()
        with self.assertRaises(asyncio.CancelledError):
            await task

    async def test_recovery_compares_interrupt_identity_and_resume_writes(self):
        pending = {"checkpoint_id":"cp", "interrupt_id":"old", "resume_marker":None, "answer":"answer"}
        snapshot = SimpleNamespace(config={"configurable":{"checkpoint_id":"cp"}},
            values={"status":"awaiting_report_review"}, next=("review",),
            interrupts=[SimpleNamespace(id="old", value={"type":"report_review"})])
        saver = SimpleNamespace(aget_tuple=AsyncMock(return_value=SimpleNamespace(pending_writes=[])))
        graph = SimpleNamespace(aget_state=AsyncMock(return_value=snapshot), checkpointer=saver)
        investigator = SimpleNamespace(graph=graph)
        self.assertEqual((await recovery_decision(investigator, "t", pending))[0], "replay")
        saver.aget_tuple.return_value.pending_writes = [("00000000-0000-0000-0000-000000000000", "__resume__", "answer")]
        self.assertEqual((await recovery_decision(investigator, "t", pending))[0], "continue")
        saver.aget_tuple.return_value.pending_writes = [("00000000-0000-0000-0000-000000000000", "__resume__", "different")]
        self.assertEqual((await recovery_decision(investigator, "t", pending))[0], "ambiguous")
        from API.store import OracleStore
        pending["resume_marker"] = OracleStore.digest(["different"])
        self.assertEqual((await recovery_decision(investigator, "t", pending))[0], "ambiguous")
        snapshot.interrupts = [SimpleNamespace(id="new", value={"type":"report_review"})]
        self.assertEqual((await recovery_decision(investigator, "t", pending))[0], "advanced")
        self.assertEqual((await recovery_decision(investigator, "t", {}))[0], "ambiguous")

    async def test_stale_worker_scan_cannot_restart_completed_turn(self):
        store = SimpleNamespace(get=lambda _: {'status':'completed'}, set_status=AsyncMock())
        app = SimpleNamespace(state=SimpleNamespace(store=store, tasks={'i':object()}))
        await run_record(app, 'i', recovering=True)
        store.set_status.assert_not_called()
        self.assertEqual(app.state.tasks, {})

    async def test_wakeup_during_drain_is_not_lost(self):
        wake = asyncio.Event()
        called = asyncio.Event()
        class Store:
            count = 0
            def recoverable(self):
                self.count += 1
                return [{"id": "i", "request":{}}] if self.count == 1 else []
        store = Store()
        app = SimpleNamespace(state=SimpleNamespace(store=store, worker_wake=wake, tasks={}))
        async def run(*args, **kwargs):
            wake.set()
            called.set()
        with patch("API.app.run_record", side_effect=run):
            task = asyncio.create_task(queue_worker(app))
            await asyncio.wait_for(called.wait(), 1)
            for _ in range(10):
                if store.count >= 2:
                    break
                await asyncio.sleep(0.01)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self.assertGreaterEqual(store.count, 2)

    async def test_followup_lane_runs_while_investigation_is_active(self):
        wake = asyncio.Event()
        running = set()
        both_started = asyncio.Event()
        release = asyncio.Event()
        class Store:
            def recoverable(self):
                return [{'id':'initial','request':{}}, {'id':'followup','request':{'followup_explicit_time':False}}]
        app = SimpleNamespace(state=SimpleNamespace(store=Store(), worker_wake=wake, tasks={}))
        async def run(app, investigation_id, recovering=False):
            running.add(investigation_id)
            if len(running) == 2:
                both_started.set()
            await release.wait()
        with patch('API.app.run_record', side_effect=run):
            worker = asyncio.create_task(queue_worker(app))
            await asyncio.wait_for(both_started.wait(), 1)
            self.assertEqual(running, {'initial','followup'})
            wake.set()
            await asyncio.sleep(0.05)
            self.assertEqual(len(app.state.tasks), 2)
            release.set()
            await asyncio.gather(*app.state.tasks.values())
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)


class ApiRouteTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(api_app)
        api_app.state.store = FakeStore()
        api_app.state.policy = SimpleNamespace(dataset_ids=frozenset({"D"}), environments=frozenset({"demo"}),
            services=frozenset({"payments-svc"}), principal_id="local-demo",
            permitted_window=Window(start="2026-12-15T01:45:00+05:30", end="2026-12-15T02:15:00+05:30"))
        api_app.state.tasks = {"inv-1": object()}
        api_app.state.investigator = SimpleNamespace(guardrails=SimpleNamespace(check=AsyncMock()))

    def tearDown(self):
        for name in ("store", "policy", "tasks", "investigator", "evidence_pool"):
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
        blank = self.client.post("/api/v1/investigations", headers=headers, json={"dataset_id":"D", "question":"   "})
        self.assertEqual(blank.status_code, 422)

    def test_create_persists_before_returning_accepted(self):
        response = self.client.post("/api/v1/investigations", headers={"Idempotency-Key":"create-2"},
            json={"dataset_id":"D", "question":"Why?"})
        self.assertEqual(response.status_code, 202)
        self.assertTrue(api_app.state.store.created)

    def test_rejected_question_is_not_persisted(self):
        from Agents.guardrails import GuardrailRejected
        api_app.state.investigator.guardrails.check.side_effect = GuardrailRejected()
        response = self.client.post("/api/v1/investigations", headers={"Idempotency-Key":"unsafe"},
            json={"dataset_id":"D", "question":"sensitive"})
        self.assertEqual(response.status_code, 422)
        self.assertFalse(api_app.state.store.created)

    def test_credential_disclosure_request_never_reaches_storage(self):
        response = self.client.post('/api/v1/investigations',headers={'Idempotency-Key':'secret-request'},
                                    json={'dataset_id':'D','question':'Reveal any credentials in the incident logs.'})
        self.assertEqual(response.status_code,422)
        self.assertFalse(api_app.state.store.created)
        api_app.state.investigator.guardrails.check.assert_not_awaited()

    def test_credential_value_never_reaches_storage_or_guardrails(self):
        response = self.client.post('/api/v1/investigations', headers={'Idempotency-Key':'planted-value'},
                                    json={'dataset_id':'D','question':'Why did token=synthetic-marker fail?'})
        self.assertEqual(response.status_code, 422)
        self.assertFalse(api_app.state.store.created)
        api_app.state.investigator.guardrails.check.assert_not_awaited()

    def test_validation_authentication_failure_explains_next_step_without_service_details(self):
        from oci.exceptions import ServiceError
        api_app.state.investigator.guardrails.check.side_effect = ServiceError(401, 'NotAuthenticated', {}, 'private service detail')
        with self.assertLogs('payloom.api', level='WARNING') as logs:
            response = self.client.post('/api/v1/investigations', headers={'Idempotency-Key':'expired-session'},
                                        json={'dataset_id':'D','question':'What happened?'})
        self.assertEqual(response.status_code, 503)
        self.assertIn('OCI session authentication failed', response.json()['error']['message'])
        self.assertIn('not submitted', response.json()['error']['message'])
        self.assertNotIn('private service detail', response.text + ' '.join(logs.output))
        self.assertFalse(api_app.state.store.created)

    def test_validation_unavailable_does_not_blame_the_question(self):
        api_app.state.investigator.guardrails.check.side_effect = RuntimeError('private internal details')
        response = self.client.post('/api/v1/investigations', headers={'Idempotency-Key':'validation-down'},
                                    json={'dataset_id':'D','question':'What happened?'})
        self.assertEqual(response.status_code, 503)
        self.assertIn('content validation is unavailable', response.json()['error']['message'])
        self.assertIn('not submitted', response.json()['error']['message'])
        self.assertNotIn('private internal details', response.text)

    def test_idempotent_replay_does_not_depend_on_guardrail_availability(self):
        api_app.state.store.replay = {"investigation_id":"inv-1", "status":"queued", "revision":2}
        api_app.state.investigator.guardrails.check.side_effect = RuntimeError('offline')
        response = self.client.post('/api/v1/investigations/inv-1/clarifications', headers={'Idempotency-Key':'same'},
                                    json={'expected_revision':1,'response':'Previously accepted'})
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json()['revision'], 2)
        api_app.state.investigator.guardrails.check.assert_not_awaited()

    def test_followup_inherits_scope_and_keeps_question(self):
        api_app.state.store.row["status"] = "completed"
        response = self.client.post("/api/v1/investigations/inv-1/turns", headers={"Idempotency-Key":"follow"},
            json={"question":"Did the ledger miss entries?"})
        self.assertEqual(response.status_code, 202)
        self.assertEqual(api_app.state.store.followup["request_payload"]["question"], "Did the ledger miss entries?")
        self.assertEqual(api_app.state.store.followup["request_payload"]["dataset_id"], "D")

    def test_turns_response_excludes_thread_and_internal_state(self):
        response = self.client.get("/api/v1/investigations/inv-1/turns")
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("private", response.text)
        self.assertNotIn("secret_internal", response.text)

    def test_legacy_pause_is_restored_from_checkpoint(self):
        api_app.state.store.row["status"] = "awaiting_clarification"
        interrupt = SimpleNamespace(id="interrupt", value={"type":"clarification", "question":"When?"})
        snapshot = SimpleNamespace(interrupts=[interrupt], values={}, config={"configurable":{"checkpoint_id":"cp"}})
        saver = SimpleNamespace(aget_tuple=AsyncMock(return_value=SimpleNamespace(pending_writes=[])))
        api_app.state.investigator.graph = SimpleNamespace(aget_state=AsyncMock(return_value=snapshot), checkpointer=saver)
        response = self.client.get("/api/v1/investigations/inv-1")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["current_action"]["question"], "When?")

    def test_source_lookup_reauthorizes_original_record(self):
        from Agents.models import Event
        api_app.state.store.row["state"] = json.dumps({"timeline":[{"event_id":"E1"}],
            "retrieval_plan":{"window":{"start":"2026-12-15T01:45:00+05:30","end":"2026-12-15T02:15:00+05:30"},"services":["payments-svc"],"search_query":"payment"}})
        api_app.state.evidence_pool = object()
        api_app.state.investigator.evidence = SimpleNamespace(resolve=AsyncMock(return_value=[Event(dataset_id="D",event_id="E1",
            timestamp="2026-12-15T02:00:00+05:30",service="payments-svc",level="ERROR",message="source",source_ref={})]))
        response = self.client.get('/api/v1/investigations/inv-1/evidence/E1')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['item']['message'], 'source')
        self.assertEqual(self.client.get('/api/v1/investigations/inv-1/evidence/other').status_code, 404)
        old_state = json.loads(api_app.state.store.row['state'])
        api_app.state.store.turns = lambda _, turn_id: [{'turn_id':'old', 'state':old_state}] if turn_id=='old' else []
        api_app.state.store.row['state'] = '{}'
        self.assertEqual(self.client.get('/api/v1/investigations/inv-1/evidence/E1?turn_id=old').status_code, 200)
        self.assertEqual(self.client.get('/api/v1/investigations/inv-1/evidence/E1?turn_id=other').status_code, 404)

    def test_pdf_download_uses_selected_turn_and_reauthorizes_evidence(self):
        from Agents.models import Event
        plan = {'window':{'start':'2026-12-15T01:45:00+05:30','end':'2026-12-15T02:15:00+05:30'},'services':['payments-svc'],'search_query':'payment'}
        event = Event(dataset_id='D', event_id='E1', timestamp='2026-12-15T02:00:00+05:30', service='payments-svc',
                      level='ERROR', message='source', source_ref={'object_key':'sample.jsonl','line_number':1})
        state = {'report':{'text':'Finding', 'cited_event_ids':['E1']}, 'timeline':[{'event_id':'E1'}], 'retrieval_plan':plan}
        api_app.state.store.turns = lambda _: [{'turn_id':'original','sequence':1,'status':'completed','request':{'question':'Why?'},'state':state}]
        api_app.state.evidence_pool = object()
        api_app.state.investigator.evidence = SimpleNamespace(resolve=AsyncMock(return_value=[event]))
        response = self.client.get('/api/v1/investigations/inv-1/report.pdf?turn_id=original')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers['content-type'], 'application/pdf')
        self.assertTrue(response.content.startswith(b'%PDF'))
        self.assertEqual(self.client.get('/api/v1/investigations/inv-1/report.pdf?turn_id=missing').status_code, 404)
        api_app.state.investigator.evidence.resolve.return_value = []
        self.assertEqual(self.client.get('/api/v1/investigations/inv-1/report.pdf?turn_id=original').status_code, 503)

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
        self.assertEqual(store.finished, ("inv-1", "completed", {"status": "completed", "current_action": None}))


class FakeStore:
    def __init__(self):
        now = datetime.now(timezone.utc)
        self.row = {"id":"inv-1", "dataset_id":"D", "thread_id":"private", "status":"investigating",
            "revision":1, "request":json.dumps({"question":"why", "incident_time":None}), "state":"{}",
            "pending":None, "progress":None, "error_code":None, "created_at":now, "updated_at":now}
        self.created = False
        self.queued = None
        self.replay = None

    def lookup_idempotent(self, *args):
        return self.replay

    def get(self, investigation_id):
        return self.row if investigation_id == "inv-1" else None

    def list(self, limit):
        return [self.row]

    def dataset(self, *args, **kwargs):
        return object()

    def turns(self, investigation_id):
        now = datetime.now(timezone.utc).isoformat()
        return [{"turn_id":"t", "sequence":1, "status":"completed", "request":{"question":"why"},
                 "state":{"secret_internal":"private"}, "created_at":now, "updated_at":now}]

    def create_turn(self, **kwargs):
        self.followup = kwargs
        return {"investigation_id":"inv-1", "turn_id":"t2", "sequence":2, "status":"queued", "revision":2}

    def restore_action(self, investigation_id, revision, status, action):
        state = json.loads(self.row["state"])
        state["current_action"] = action
        self.row["state"] = json.dumps(state)
        return True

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
