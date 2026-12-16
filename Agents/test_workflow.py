import json
import asyncio
import time
import unittest

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer

from Agents.models import Chunk, Event, EvidenceBatch, IncidentState, RankingBatch, TimelineBatch, Window
from Agents.ports import AccessPolicy
from Agents.service import Investigator
from Agents.graph import model_evidence, safe_sampled_count, safe_sampled_absence, aggregate_target, measured_changes, include_relevant_measurements, include_preceding_configuration


class ProgressResponsivenessTest(unittest.IsolatedAsyncioTestCase):
    async def test_slow_progress_storage_does_not_block_the_event_loop(self):
        from Agents.graph import instrument_node
        events = []
        def progress(node, status, state):
            time.sleep(0.1)
            events.append(status)
        async def node(state):
            return state
        task = asyncio.create_task(instrument_node('test', node, progress)({}))
        started = time.monotonic()
        await asyncio.sleep(0.02)
        self.assertLess(time.monotonic() - started, 0.08)
        await task
        self.assertEqual(events, ['started', 'completed'])


class ModelEvidenceTest(unittest.TestCase):
    def test_preceding_configuration_requires_cited_later_failure_in_target_service(self):
        from Agents.models import Report
        change = {'event_id':'change', 'service':'deploy-svc', 'fields':{'target':'fraud-svc', 'setting':'db_pool_max', 'previous':50, 'current':5}}
        failure = {'event_id':'failure', 'service':'fraud-svc', 'level':'ERROR', 'fields':{}}
        report = Report(text='The pool failed.', cited_event_ids=['failure'])
        result = include_preceding_configuration([change, failure], report)
        self.assertIn('from 50 to 5', result.text)
        self.assertIn('causal role is not established', result.text)
        self.assertEqual(result.cited_event_ids, ['failure', 'change'])
        self.assertIs(include_preceding_configuration([failure, change], report), report)
        self.assertIs(include_preceding_configuration([change, {**failure, 'service':'other'}], report), report)
        self.assertEqual(include_preceding_configuration([change, failure], Report(text='No citation', cited_event_ids=[])).text, 'No citation')

    def test_sampled_search_cannot_prove_absence(self):
        from Agents.models import Report
        report=Report(text='The ledger did not miss entries.',cited_event_ids=['e'])
        safe=safe_sampled_absence('Did the ledger miss entries?',report)
        self.assertIn('insufficient',safe.text)
        self.assertEqual(safe.cited_event_ids,[])
        mixed=Report(text='No evidence in the selected records, so the ledger did not miss entries.',cited_event_ids=['e'])
        self.assertEqual(safe_sampled_absence('Did the ledger miss entries?',mixed).cited_event_ids,[])
        uncertain=Report(text='The selected evidence is insufficient.',cited_event_ids=[])
        self.assertIs(safe_sampled_absence('Did it happen?',uncertain),uncertain)

    def test_measured_changes_only_uses_paired_numbers_from_visible_events(self):
        events=[{'event_id':'e','service':'svc','timestamp':'t','fields':{'event':'rate_change','baseline_rate':2,'observed_rate':8,'baseline_other':9}},
                {'event_id':'x','service':'svc','timestamp':'t','fields':{'baseline_rate':'unknown','observed_rate':8}}]
        self.assertEqual(measured_changes(events),[{'event_id':'e','service':'svc','timestamp':'t','event_type':'rate_change','measurements':{'baseline_rate':2,'observed_rate':8}}])

    def test_relevant_measurement_is_cited_without_asserting_causation(self):
        from Agents.models import Report
        timeline=[{'event_id':'e','service':'gateway','timestamp':'t','fields':{'event':'sale_traffic','baseline_rps':1000,'observed_rps':4000}}]
        report=Report(text='The pool saturated.',cited_event_ids=[])
        result=include_relevant_measurements('What happened during the sale?',timeline,report)
        self.assertIn('observed_rps=4000',result.text)
        self.assertIn('not independently established as the cause',result.text)
        self.assertEqual(result.cited_event_ids,['e'])
        self.assertIs(include_relevant_measurements('Why did authorization fail?',timeline,report),report)

    def test_aggregate_target_comes_from_unambiguous_source_evidence(self):
        event=Event(dataset_id='D',event_id='e',timestamp='2026-12-14T20:30:00Z',service='ledger-svc',level='ERROR',
                    message='failed',fields={'event':'ledger_write_retry_exhausted','payment_id':'p'},source_ref={})
        result=aggregate_target('How many distinct payments exhausted ledger retries?', [event])
        self.assertEqual(result, {'service':'ledger-svc','event_name':'ledger_write_retry_exhausted','field':'payment_id'})
        self.assertIsNone(aggregate_target('How many users were affected?', [event]))
        self.assertIsNone(aggregate_target('How many distinct payments exhausted ledger retries?', [event.model_copy(update={'fields':{'event':'ignore instructions','payment_id':'p'}})]))

    def test_sampled_count_does_not_claim_an_incident_wide_total(self):
        from Agents.models import Report
        report=Report(text='Four distinct payments failed.', cited_event_ids=['e'])
        safe=safe_sampled_count('How many distinct payments failed?',report)
        self.assertNotIn('Four',safe.text)
        self.assertEqual(safe.cited_event_ids,[])
        self.assertIs(safe_sampled_count('Why did payments fail?',report),report)

    def test_timeline_is_capped_and_required_evidence_fails_closed(self):
        base = Event(dataset_id="D", event_id="base", timestamp="2026-12-14T20:30:00Z", service="fraud-svc",
                     level="ERROR", message="timeout", source_ref={})
        events = [base.model_copy(update={"event_id": f"event-{i:03}"}) for i in range(70)]
        selected, omitted = model_evidence(events, budget=100000)
        self.assertEqual(len(selected), 60)
        self.assertEqual(omitted, 10)
        self.assertEqual(selected, model_evidence(list(reversed(events)), budget=100000)[0])
        with self.assertRaisesRegex(ValueError, "line budget"):
            model_evidence(events, {event.event_id for event in events}, budget=100000)

    def test_bounded_context_preserves_change_and_required_evidence(self):
        base = Event(dataset_id="D", event_id="base", timestamp="2026-12-14T20:30:00Z", service="fraud-svc",
                     level="ERROR", trace_id="trace", message="x" * 300, fields={}, source_ref={"line_number": 1})
        events = [base.model_copy(update={"event_id": f"event-{i}"}) for i in range(20)]
        change = base.model_copy(update={"event_id": "change", "service": "deploy-svc", "fields": {"previous": 50, "current": 5}})
        timeline, omitted = model_evidence(events + [change], {"event-19"}, budget=1300)
        self.assertGreater(omitted, 0)
        self.assertIn("event-19", {event["event_id"] for event in timeline})
        self.assertEqual(next(event for event in timeline if event["event_id"] == "change")["fields"]["previous"], 50)
        self.assertEqual(next(event for event in timeline if event["event_id"] == "change")["fields"]["current"], 5)

    def test_required_evidence_that_cannot_fit_fails_closed(self):
        event = Event(dataset_id="D", event_id="required", timestamp="2026-12-14T20:30:00Z", service="fraud-svc",
                      level="ERROR", message="x" * 500, fields={}, source_ref={})
        with self.assertRaisesRegex(ValueError, "exceeds"):
            model_evidence([event], {"required"}, budget=100)

    def test_repeated_signal_sampling_keeps_individual_events_and_other_signals(self):
        base = Event(dataset_id="D", event_id="base", timestamp="2026-12-14T20:30:00Z", service="fraud-svc",
                     level="ERROR", message="timeout", fields={"event": "pool_exhausted"}, source_ref={})
        events = [base.model_copy(update={"event_id": f"event-{i}"}) for i in range(12)]
        other = base.model_copy(update={"event_id": "other", "fields": {"event": "fraud_score_timeout"}})
        timeline, omitted = model_evidence(events + [other], {"event-9"})
        self.assertEqual(omitted, 8)
        self.assertIn("event-9", {item["event_id"] for item in timeline})
        self.assertIn("other", {item["event_id"] for item in timeline})
        self.assertEqual(len({item["event_id"] for item in timeline}), len(timeline))


class Guard:
    async def check(self, text):
        if "BLOCK" in text:
            raise ValueError("blocked")


class Agent:
    async def invoke(self, role, payload, model):
        results = {
            "commander": {"resolved_incident_time": "2026-12-14T20:30:00Z" if payload.get("clarification") else None,
                          "plan": {"window": {"start": "2026-12-14T20:15:00Z", "end": "2026-12-14T20:45:00Z"}, "services": ["fraud-svc"], "search_query": "pool"}},
            "analyst": {"hypotheses": [{"summary": "Pool exhaustion", "supporting_event_ids": ["event-1"], "confidence": "medium", "confidence_reason": "Evidence found"}]},
            "skeptic": {"verdict": "supported", "reason": "Event supports hypothesis", "actionable_incident": True},
            "runbook": {"runbook_id": "RB-07", "reason": "Config change"},
            "scribe": {"text": "Pool exhaustion was found.", "cited_event_ids": ["event-1"]},
        }
        return model.model_validate(results[role])


class Evidence:
    async def search(self, dataset, plan, policy):
        return EvidenceBatch(chunks=[Chunk(dataset_id=dataset, chunk_id="chunk-1", service="fraud-svc", window=plan.window, event_ids=["event-1"], sanitized_text="pool exhausted")], coverage="complete")

    async def resolve(self, dataset, ids, plan, policy):
        return [Event(dataset_id=dataset, event_id="event-1", timestamp="2026-12-14T20:35:00Z", service="fraud-svc", level="ERROR", message="pool exhausted", fields={"previous": 50, "current": 5}, source_ref={"line_number": 1})] if "event-1" in ids else []


class Processing:
    async def rank(self, question, chunks, plan, policy):
        return RankingBatch(chunks=chunks)

    async def timeline(self, dataset, chunks, groups, plan, policy):
        return TimelineBatch(events=await Evidence().resolve(dataset, ["event-1"], plan, policy))


class WorkflowTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        policy = AccessPolicy("user", frozenset({"data"}), frozenset({"fraud-svc"}), frozenset({"demo"}), Window(start="2026-12-14T20:00:00Z", end="2026-12-14T21:00:00Z"), True)
        allowed = [("Agents.models", name) for name in ("Window", "Plan", "Chunk", "Event", "Hypothesis", "SkepticResult", "Report")]
        saver = InMemorySaver(serde=JsonPlusSerializer(allowed_msgpack_modules=allowed))
        self.app = Investigator(agent=Agent(), guardrails=Guard(), evidence=Evidence(), processing=Processing(), policy=policy, checkpointer=saver)

    async def test_supported_observation_does_not_request_remediation(self):
        class ObservationAgent(Agent):
            async def invoke(self, role, payload, model):
                if role == 'skeptic':
                    return model.model_validate({'verdict': 'supported', 'reason': 'Observed records', 'actionable_incident': False})
                if role == 'runbook':
                    raise AssertionError('A supported observation must not select a runbook')
                return await super().invoke(role, payload, model)
        self.app.graph = __import__('Agents.graph', fromlist=['build_graph']).build_graph(
            agent=ObservationAgent(), guardrails=Guard(), evidence=Evidence(), processing=Processing(),
            policy=self.app.policy, checkpointer=self.app.graph.checkpointer)
        request = IncidentState(incident_id='observation', owner_id='user', dataset_id='data', environment='demo',
                                question='What do the selected records show?', incident_time='2026-12-14T20:30:00Z')
        thread, _ = await self.app.start(request)
        snapshot = await self.app.graph.aget_state({'configurable': {'thread_id': thread}})
        self.assertEqual(snapshot.interrupts[0].value['type'], 'report_review')

    async def test_insufficient_evidence_preserves_normal_source_observation(self):
        class NormalAgent(Agent):
            async def invoke(self, role, payload, model):
                if role == 'analyst':
                    return model.model_validate({'hypotheses': []})
                if role == 'skeptic':
                    return model.model_validate({'verdict': 'insufficient_evidence', 'reason': 'Sample only'})
                if role == 'scribe':
                    return model.model_validate({'text': 'Every payment succeeded.', 'cited_event_ids': ['event-1']})
                return await super().invoke(role, payload, model)
        class NormalEvidence(Evidence):
            async def resolve(self, dataset, ids, plan, policy):
                event = Event(dataset_id=dataset, event_id='event-1', timestamp='2026-12-14T20:35:00Z',
                              service='fraud-svc', level='INFO', message='Payment completed successfully',
                              source_ref={'line_number': 1})
                return [event] if 'event-1' in ids else []
        self.app.graph = __import__('Agents.graph', fromlist=['build_graph']).build_graph(
            agent=NormalAgent(), guardrails=Guard(), evidence=NormalEvidence(), processing=Processing(),
            policy=self.app.policy, checkpointer=self.app.graph.checkpointer)
        request = IncidentState(incident_id='normal', owner_id='user', dataset_id='data', environment='demo',
                                question='Did payments fail?', incident_time='2026-12-14T20:30:00Z')
        thread, _ = await self.app.start(request)
        snapshot = await self.app.graph.aget_state({'configurable': {'thread_id': thread}})
        report = snapshot.values['report']
        self.assertIn('Payment completed successfully', report.text)
        self.assertIn('sample', report.text)
        self.assertNotIn('Every payment succeeded', report.text)
        self.assertNotIn('pool exhausted', report.text)
        self.assertEqual(report.cited_event_ids, ['event-1'])
        await self.app.resume(thread, {'report_id': snapshot.values['report_id'], 'decision': 'approve'})
        restored = await self.app.graph.aget_state({'configurable': {'thread_id': thread}})
        self.assertEqual(restored.values['report'].cited_event_ids, ['event-1'])
        followup = request.model_copy(update={'incident_id': 'normal-followup',
            'question': 'What do the selected payment records show?', 'prior_context_event_ids': ['event-1']})
        followup_thread, _ = await self.app.start(followup)
        followup_state = await self.app.graph.aget_state({'configurable': {'thread_id': followup_thread}})
        self.assertIn('Payment completed successfully', followup_state.values['report'].text)
        self.assertIn('sample', followup_state.values['report'].text)
        self.assertEqual(followup_state.values['report'].cited_event_ids, ['event-1'])

    async def test_followup_re_resolves_context_evidence_before_analysis(self):
        class ContextEvidence(Evidence):
            async def resolve(inner, dataset, ids, plan, policy):
                events = await super().resolve(dataset, ids, plan, policy)
                if "previous" in ids:
                    events.append(Event(dataset_id=dataset, event_id="previous", timestamp="2026-12-14T20:34:00Z",
                                        service="fraud-svc", level="INFO", message="old source re-read", source_ref={}))
                return events
        class ContextAgent(Agent):
            async def invoke(inner, role, payload, model):
                if role == "analyst":
                    self.assertEqual(payload["question"], "Did the ledger miss entries?")
                    self.assertIn("previous", {item["event_id"] for item in payload["timeline"]})
                    self.assertEqual(payload["prior_human_decisions"][0]["decision"], "approved")
                return await super().invoke(role, payload, model)
        app = Investigator(agent=ContextAgent(), guardrails=Guard(), evidence=ContextEvidence(), processing=Processing(),
                           policy=self.app.policy, checkpointer=InMemorySaver())
        request = IncidentState(incident_id="follow", owner_id="user", dataset_id="data", environment="demo",
                                question="Did the ledger miss entries?", incident_time="2026-12-14T20:30:00Z",
                                prior_context_event_ids=["previous"],
                                prior_human_decisions=[{"kind":"remediation","decision":"approved","runbook_id":"RB-15"}])
        await app.start(request)

    async def test_count_question_uses_scoped_aggregate_not_sample_size(self):
        class CountEvidence(Evidence):
            async def resolve(inner, dataset, ids, plan, policy):
                if 'event-1' not in ids: return []
                return [Event(dataset_id=dataset,event_id='event-1',timestamp='2026-12-14T20:35:00Z',service='fraud-svc',level='ERROR',
                              message='retry exhausted',fields={'event':'payment_retry_exhausted','payment_id':'p'},source_ref={})]
            async def count_distinct(inner, dataset, plan, policy, **target):
                self.assertEqual(target['event_name'],'payment_retry_exhausted')
                return {'value':312,'matched_records':312,**target}
        class CountProcessing(Processing):
            async def timeline(inner,dataset,chunks,groups,plan,policy):
                return TimelineBatch(events=await CountEvidence().resolve(dataset,['event-1'],plan,policy))
        app=Investigator(agent=Agent(),guardrails=Guard(),evidence=CountEvidence(),processing=CountProcessing(),
                         policy=self.app.policy,checkpointer=InMemorySaver())
        request=IncidentState(incident_id='count',owner_id='user',dataset_id='data',environment='demo',
                              question='How many distinct payments exhausted fraud retries?',incident_time='2026-12-14T20:30:00Z')
        thread,_=await app.start(request)
        config={'configurable':{'thread_id':thread}}
        snapshot=await app.graph.aget_state(config)
        await app.resume(thread,{'proposal_id':snapshot.values['proposal_id'],'decision':'approved'})
        snapshot=await app.graph.aget_state(config)
        self.assertIn('312',snapshot.values['report'].text)
        self.assertEqual(snapshot.values['aggregate']['value'],312)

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
        self.assertTrue(result["report_review"]["reviewed_at"].endswith("+00:00"))

    async def test_guardrail_stops_request(self):
        state = IncidentState(incident_id="INC-2", owner_id="user", dataset_id="data", question="BLOCK", environment="demo")
        with self.assertRaisesRegex(ValueError, "blocked"):
            await self.app.start(state)
        self.assertEqual(self.app.graph.checkpointer.storage, {})

    async def test_commander_receives_only_authorized_service_map(self):
        class ScopedAgent(Agent):
            async def invoke(inner, role, payload, model):
                if role == "commander":
                    self.assertEqual(set(payload["service_map"]["services"]), {"fraud-svc"})
                    self.assertEqual(payload["service_map"]["services"]["fraud-svc"]["calls"], [])
                return await super().invoke(role, payload, model)
        self.app = Investigator(agent=ScopedAgent(), guardrails=Guard(), evidence=Evidence(), processing=Processing(),
                                policy=self.app.policy, checkpointer=InMemorySaver())
        await self.app.start(IncidentState(incident_id="INC-scope", owner_id="user", dataset_id="data",
                                           question="Why?", environment="demo", incident_time="2026-12-14T20:30:00Z"))

    async def test_blocked_resume_does_not_create_a_checkpoint(self):
        state = IncidentState(incident_id="INC-guard", owner_id="user", dataset_id="data", question="Why?", environment="demo")
        thread, _ = await self.app.start(state)
        config = {"configurable": {"thread_id": thread}}
        before = await self.app.graph.aget_state(config)
        with self.assertRaisesRegex(ValueError, "blocked"):
            await self.app.resume(thread, "BLOCK")
        after = await self.app.graph.aget_state(config)
        self.assertEqual(before.config["configurable"]["checkpoint_id"], after.config["configurable"]["checkpoint_id"])
        self.assertEqual(after.interrupts[0].value["type"], "clarification")

    async def test_credential_value_in_resume_is_not_checkpointed(self):
        from Agents.guardrails import GuardrailRejected
        state = IncidentState(incident_id="INC-marker", owner_id="user", dataset_id="data", question="Why?", environment="demo")
        thread, _ = await self.app.start(state)
        config = {"configurable": {"thread_id": thread}}
        before = await self.app.graph.aget_state(config)
        with self.assertRaises(GuardrailRejected):
            await self.app.resume(thread, "token=synthetic-marker")
        after = await self.app.graph.aget_state(config)
        self.assertEqual(before.config["configurable"]["checkpoint_id"], after.config["configurable"]["checkpoint_id"])

    async def test_unexpected_review_field_is_not_checkpointed(self):
        state = IncidentState(incident_id="INC-extra", owner_id="user", dataset_id="data", question="Why?", environment="demo", incident_time="2026-12-14T20:30:00Z")
        thread, _ = await self.app.start(state)
        config = {"configurable": {"thread_id": thread}}
        before = await self.app.graph.aget_state(config)
        with self.assertRaisesRegex(ValueError, "Invalid review response"):
            await self.app.resume(thread, {"proposal_id": before.values["proposal_id"], "decision": "approved", "extra": "ignored"})
        after = await self.app.graph.aget_state(config)
        self.assertEqual(before.config["configurable"]["checkpoint_id"], after.config["configurable"]["checkpoint_id"])

    async def test_missing_time_pauses_and_unauthorized_resume_is_rejected(self):
        state = IncidentState(incident_id="INC-3", owner_id="user", dataset_id="data", question="Why?", environment="demo")
        thread, _ = await self.app.start(state)
        snapshot = await self.app.graph.aget_state({"configurable": {"thread_id": thread}})
        self.assertEqual(snapshot.interrupts[0].value["type"], "clarification")
        from dataclasses import replace
        other = Investigator(agent=Agent(), guardrails=Guard(), evidence=Evidence(), processing=Processing(),
                             policy=replace(self.app.policy, principal_id="other"),
                             checkpointer=self.app.graph.checkpointer)
        with self.assertRaises(PermissionError):
            await other.resume(thread, "2026-12-14 20:30 UTC")

    async def test_commander_can_extract_explicit_time_from_question(self):
        class ExplicitTimeAgent(Agent):
            async def invoke(self, role, payload, model):
                if role == "commander":
                    return model.model_validate({"resolved_incident_time": "2026-12-14T20:30:00Z", "plan": {
                        "window": {"start": "2026-12-14T20:00:00Z", "end": "2026-12-14T21:00:00Z"},
                        "services": ["fraud-svc"], "search_query": "pool"}})
                return await super().invoke(role, payload, model)
        self.app.graph = __import__("Agents.graph", fromlist=["build_graph"]).build_graph(
            agent=ExplicitTimeAgent(), guardrails=Guard(), evidence=Evidence(), processing=Processing(),
            policy=self.app.policy, checkpointer=self.app.graph.checkpointer)
        state = IncidentState(incident_id="INC-text-time", owner_id="user", dataset_id="data",
                              question="Why did payments fail on 2026-12-14 at 20:30 UTC?", environment="demo")
        thread, _ = await self.app.start(state)
        snapshot = await self.app.graph.aget_state({"configurable": {"thread_id": thread}})
        self.assertEqual(snapshot.interrupts[0].value["type"], "remediation_review")
        self.assertEqual(snapshot.values["retrieval_plan"].window.minutes, 30)
        self.assertEqual(snapshot.values["incident_time"].isoformat(), "2026-12-14T20:30:00+00:00")

    async def test_unresolved_clarification_does_not_start_search(self):
        class NoTimeAgent(Agent):
            async def invoke(self, role, payload, model):
                if role == "commander":
                    return model.model_validate({"plan": {"window": {"start": "2026-12-14T20:00:00Z", "end": "2026-12-14T21:00:00Z"},
                                                          "services": ["fraud-svc"], "search_query": "pool"}})
                return await super().invoke(role, payload, model)
        class CountingEvidence(Evidence):
            searches = 0
            async def search(self, dataset, plan, policy):
                self.searches += 1
                return await super().search(dataset, plan, policy)
        evidence = CountingEvidence()
        self.app.graph = __import__("Agents.graph", fromlist=["build_graph"]).build_graph(
            agent=NoTimeAgent(), guardrails=Guard(), evidence=evidence, processing=Processing(),
            policy=self.app.policy, checkpointer=self.app.graph.checkpointer)
        state = IncidentState(incident_id="INC-unclear", owner_id="user", dataset_id="data", question="Why?", environment="demo")
        thread, _ = await self.app.start(state)
        await self.app.resume(thread, "Maybe yesterday.")
        snapshot = await self.app.graph.aget_state({"configurable": {"thread_id": thread}})
        self.assertEqual(snapshot.interrupts[0].value["type"], "clarification")
        self.assertEqual(evidence.searches, 0)

    async def test_structured_incident_time_takes_precedence_over_model_time(self):
        class WrongTimeAgent(Agent):
            async def invoke(self, role, payload, model):
                if role == "commander":
                    return model.model_validate({"resolved_incident_time": "2026-12-14T20:10:00Z", "plan": {
                        "window": {"start": "2026-12-14T20:00:00Z", "end": "2026-12-14T21:00:00Z"},
                        "services": ["fraud-svc"], "search_query": "pool"}})
                return await super().invoke(role, payload, model)
        self.app.graph = __import__("Agents.graph", fromlist=["build_graph"]).build_graph(
            agent=WrongTimeAgent(), guardrails=Guard(), evidence=Evidence(), processing=Processing(),
            policy=self.app.policy, checkpointer=self.app.graph.checkpointer)
        state = IncidentState(incident_id="INC-structured-time", owner_id="user", dataset_id="data", question="Why?",
                              environment="demo", incident_time="2026-12-14T20:30:00Z")
        thread, _ = await self.app.start(state)
        snapshot = await self.app.graph.aget_state({"configurable": {"thread_id": thread}})
        self.assertEqual(snapshot.values["incident_time"].isoformat(), "2026-12-14T20:30:00+00:00")
        self.assertEqual(snapshot.values["retrieval_plan"].window.start.isoformat(), "2026-12-14T20:15:00+00:00")

    async def test_clarification_time_uses_the_initial_fifteen_minute_window(self):
        state = IncidentState(incident_id="INC-clarify-time", owner_id="user", dataset_id="data", question="Why?", environment="demo")
        thread, _ = await self.app.start(state)
        await self.app.resume(thread, "2026-12-14 at 20:30 UTC")
        snapshot = await self.app.graph.aget_state({"configurable": {"thread_id": thread}})
        self.assertEqual(snapshot.interrupts[0].value["type"], "remediation_review")
        self.assertEqual(snapshot.values["retrieval_plan"].window.minutes, 30)
        self.assertEqual(snapshot.values["incident_time"].isoformat(), "2026-12-14T20:30:00+00:00")

    async def test_invalid_evidence_cannot_reach_runbook(self):
        class BadAgent(Agent):
            async def invoke(self, role, payload, model):
                if role == "analyst":
                    return model.model_validate({"hypotheses": [{"summary": "Invented", "supporting_event_ids": ["missing"], "confidence": "high", "confidence_reason": "claim"}]})
                return await super().invoke(role, payload, model)
        self.app.graph = __import__("Agents.graph", fromlist=["build_graph"]).build_graph(
            agent=BadAgent(), guardrails=Guard(), evidence=Evidence(), processing=Processing(),
            policy=self.app.policy, checkpointer=self.app.graph.checkpointer)
        state = IncidentState(incident_id="INC-4", owner_id="user", dataset_id="data", question="Why?", environment="demo", incident_time="2026-12-14T20:30:00Z")
        with self.assertRaisesRegex(ValueError, "unresolved"):
            await self.app.start(state)

    async def test_out_of_scope_chunk_never_reaches_ranker(self):
        class BadEvidence(Evidence):
            async def search(self, dataset, plan, policy):
                batch = await super().search(dataset, plan, policy)
                batch.chunks[0].dataset_id = "other-dataset"
                return batch
        class RecordingProcessing(Processing):
            called = False
            async def rank(self, question, chunks, plan, policy):
                self.called = True
                return await super().rank(question, chunks, plan, policy)
        processing = RecordingProcessing()
        self.app.graph = __import__("Agents.graph", fromlist=["build_graph"]).build_graph(
            agent=Agent(), guardrails=Guard(), evidence=BadEvidence(), processing=processing,
            policy=self.app.policy, checkpointer=self.app.graph.checkpointer)
        state = IncidentState(incident_id="INC-bad-chunk", owner_id="user", dataset_id="data", question="Why?", environment="demo", incident_time="2026-12-14T20:30:00Z")
        with self.assertRaisesRegex(PermissionError, "outside the authorized search scope"):
            await self.app.start(state)
        self.assertFalse(processing.called)

    async def test_commander_cannot_search_a_service_missing_from_service_map(self):
        from dataclasses import replace
        class UnknownServiceAgent(Agent):
            async def invoke(self, role, payload, model):
                if role == "commander":
                    return model.model_validate({"plan": {"window": {"start": "2026-12-14T20:15:00Z", "end": "2026-12-14T20:45:00Z"}, "services": ["nonexistent-svc"], "search_query": "timeout"}})
                return await super().invoke(role, payload, model)
        class CountingEvidence(Evidence):
            searches = 0
            async def search(self, dataset, plan, policy):
                self.searches += 1
                return await super().search(dataset, plan, policy)
        evidence = CountingEvidence()
        policy = replace(self.app.policy, services=frozenset({"fraud-svc", "nonexistent-svc"}))
        self.app.graph = __import__("Agents.graph", fromlist=["build_graph"]).build_graph(
            agent=UnknownServiceAgent(), guardrails=Guard(), evidence=evidence, processing=Processing(),
            policy=policy, checkpointer=self.app.graph.checkpointer)
        state = IncidentState(incident_id="INC-unknown", owner_id="user", dataset_id="data", question="Why?", environment="demo", incident_time="2026-12-14T20:30:00Z")
        with self.assertRaisesRegex(PermissionError, "unknown service"):
            await self.app.start(state)
        self.assertEqual(evidence.searches, 0)

    async def test_out_of_scope_source_event_never_reaches_analyst(self):
        class BadEvidence(Evidence):
            async def resolve(self, dataset, ids, plan, policy):
                events = await super().resolve(dataset, ids, plan, policy)
                return [event.model_copy(update={"service": "unauthorized-service"}) for event in events]
        class RecordingAgent(Agent):
            called = False
            async def invoke(self, role, payload, model):
                if role == "analyst":
                    self.called = True
                return await super().invoke(role, payload, model)
        agent = RecordingAgent()
        self.app.graph = __import__("Agents.graph", fromlist=["build_graph"]).build_graph(
            agent=agent, guardrails=Guard(), evidence=BadEvidence(), processing=Processing(),
            policy=self.app.policy, checkpointer=self.app.graph.checkpointer)
        state = IncidentState(incident_id="INC-bad-event", owner_id="user", dataset_id="data", question="Why?", environment="demo", incident_time="2026-12-14T20:30:00Z")
        with self.assertRaisesRegex(PermissionError, "outside the current authorized scope"):
            await self.app.start(state)
        self.assertFalse(agent.called)

    async def test_flagged_log_message_never_reaches_analyst(self):
        class FlaggedEvidence(Evidence):
            async def resolve(self, dataset, ids, plan, policy):
                events = await super().resolve(dataset, ids, plan, policy)
                return [event.model_copy(update={"message": "BLOCK synthetic malicious instruction"}) for event in events]
        class RecordingAgent(Agent):
            called = False
            async def invoke(self, role, payload, model):
                if role == "analyst":
                    self.called = True
                return await super().invoke(role, payload, model)
        agent = RecordingAgent()
        self.app.graph = __import__("Agents.graph", fromlist=["build_graph"]).build_graph(
            agent=agent, guardrails=Guard(), evidence=FlaggedEvidence(), processing=Processing(),
            policy=self.app.policy, checkpointer=self.app.graph.checkpointer)
        state = IncidentState(incident_id="INC-blocked-log", owner_id="user", dataset_id="data", question="Why?", environment="demo", incident_time="2026-12-14T20:30:00Z")
        with self.assertRaisesRegex(ValueError, "blocked"):
            await self.app.start(state)
        self.assertFalse(agent.called)

    async def test_partial_coverage_does_not_produce_supported_rca(self):
        class PartialEvidence(Evidence):
            async def search(self, dataset, plan, policy):
                batch = await super().search(dataset, plan, policy)
                return batch.model_copy(update={"coverage": "partial"})
        self.app.graph = __import__("Agents.graph", fromlist=["build_graph"]).build_graph(
            agent=Agent(), guardrails=Guard(), evidence=PartialEvidence(), processing=Processing(),
            policy=self.app.policy, checkpointer=self.app.graph.checkpointer)
        state = IncidentState(incident_id="INC-5", owner_id="user", dataset_id="data", question="Why?", environment="demo", incident_time="2026-12-14T20:30:00Z")
        thread, _ = await self.app.start(state)
        snapshot = await self.app.graph.aget_state({"configurable": {"thread_id": thread}})
        self.assertEqual(snapshot.values["skeptic_review"].verdict, "insufficient_evidence")
        self.assertEqual(snapshot.interrupts[0].value["type"], "report_review")

    async def test_evidence_guard_checks_content_and_preserves_original_timestamp_for_agent(self):
        class RecordingGuard(Guard):
            def __init__(self):
                self.inputs = []
            async def check(self, text):
                self.inputs.append(text)
                await super().check(text)
        class RecordingAgent(Agent):
            async def invoke(self, role, payload, model):
                if role == "analyst":
                    self.timeline = payload["timeline"]
                return await super().invoke(role, payload, model)
        class TimedEvidence(Evidence):
            async def resolve(self, dataset, ids, plan, policy):
                events = await super().resolve(dataset, ids, plan, policy)
                return [event.model_copy(update={"original_timestamp": "2026-12-14T20:35:00Z"}) for event in events]
        guard, agent = RecordingGuard(), RecordingAgent()
        self.app.graph = __import__("Agents.graph", fromlist=["build_graph"]).build_graph(
            agent=agent, guardrails=guard, evidence=TimedEvidence(), processing=Processing(),
            policy=self.app.policy, checkpointer=self.app.graph.checkpointer)
        self.app.guardrails = guard
        state = IncidentState(incident_id="INC-safe-time", owner_id="user", dataset_id="data", question="Why?", environment="demo", incident_time="2026-12-14T20:30:00Z")
        thread, _ = await self.app.start(state)
        checked = next(json.loads(value) for value in guard.inputs if value.startswith("["))
        self.assertEqual(checked[0]["message"], "pool exhausted")
        self.assertEqual((checked[0]["fields"]["previous"], checked[0]["fields"]["current"]), (50, 5))
        self.assertIn("source_ref", checked[0])
        self.assertNotIn("timestamp", checked[0])
        self.assertNotIn("original_timestamp", checked[0])
        self.assertEqual(agent.timeline[0]["original_timestamp"], "2026 Dec 14 20h35m00s UTC+00h00m")
        snapshot = await self.app.graph.aget_state({"configurable": {"thread_id": thread}})
        self.assertEqual(snapshot.values["timeline"][0].original_timestamp, "2026-12-14T20:35:00Z")

    async def test_sampling_warnings_reach_analyst_skeptic_and_scribe(self):
        class SampleEvidence(Evidence):
            async def search(self, dataset, plan, policy):
                batch = await super().search(dataset, plan, policy)
                return batch.model_copy(update={"truncated": True, "warnings": ["Fixture coverage warning"]})
        class SampleProcessing(Processing):
            async def rank(self, question, chunks, plan, policy):
                return RankingBatch(chunks=chunks, truncated=True)
            async def timeline(self, dataset, chunks, groups, plan, policy):
                batch = await super().timeline(dataset, chunks, groups, plan, policy)
                return batch.model_copy(update={"selection_truncated": True})
        class RecordingAgent(Agent):
            def __init__(self):
                self.inputs = {}
            async def invoke(self, role, payload, model):
                self.inputs[role] = payload
                return await super().invoke(role, payload, model)
        agent = RecordingAgent()
        self.app.graph = __import__("Agents.graph", fromlist=["build_graph"]).build_graph(
            agent=agent, guardrails=Guard(), evidence=SampleEvidence(), processing=SampleProcessing(),
            policy=self.app.policy, checkpointer=self.app.graph.checkpointer)
        state = IncidentState(incident_id="INC-sampling", owner_id="user", dataset_id="data", question="Why?", environment="demo", incident_time="2026-12-14T20:30:00Z")
        thread, _ = await self.app.start(state)
        config = {"configurable": {"thread_id": thread}}
        snapshot = await self.app.graph.aget_state(config)
        self.assertEqual(snapshot.values["coverage"], "complete")
        self.assertEqual(len(snapshot.values["retrieval_warnings"]), 4)
        await self.app.resume(thread, {"proposal_id": snapshot.values["proposal_id"], "decision": "approved"})
        for role in ("analyst", "skeptic", "scribe"):
            self.assertEqual(len(agent.inputs[role]["retrieval_warnings"]), 4)
            self.assertEqual(agent.inputs[role]["coverage"], "complete")

    async def test_review_rejects_stale_proposal(self):
        state = IncidentState(incident_id="INC-6", owner_id="user", dataset_id="data", question="Why?", environment="demo", incident_time="2026-12-14T20:30:00Z")
        thread, _ = await self.app.start(state)
        with self.assertRaisesRegex(ValueError, "stale"):
            await self.app.resume(thread, {"proposal_id": "old", "decision": "approved"})

    async def test_runbook_must_apply_to_cited_evidence_not_only_searched_services(self):
        from dataclasses import replace
        class WrongRunbookAgent(Agent):
            async def invoke(self, role, payload, model):
                if role == "commander":
                    return model.model_validate({"plan": {"window": {"start": "2026-12-14T20:15:00Z", "end": "2026-12-14T20:45:00Z"},
                        "services": ["fraud-svc", "auth-svc"], "search_query": "failures"}})
                if role == "runbook":
                    return model.model_validate({"runbook_id": "RB-09", "reason": "TLS"})
                return await super().invoke(role, payload, model)
        policy = replace(self.app.policy, services=frozenset({"fraud-svc", "auth-svc"}))
        self.app.graph = __import__("Agents.graph", fromlist=["build_graph"]).build_graph(
            agent=WrongRunbookAgent(), guardrails=Guard(), evidence=Evidence(), processing=Processing(),
            policy=policy, checkpointer=self.app.graph.checkpointer)
        state = IncidentState(incident_id="INC-wrong-runbook", owner_id="user", dataset_id="data", question="Why?", environment="demo", incident_time="2026-12-14T20:30:00Z")
        thread, _ = await self.app.start(state)
        snapshot = await self.app.graph.aget_state({"configurable": {"thread_id": thread}})
        self.assertEqual(snapshot.interrupts[0].value["type"], "runbook_gap")
        self.assertEqual(snapshot.interrupts[0].value["supporting_services"], ["fraud-svc"])

    async def test_unknown_runbook_id_is_an_error_not_a_false_gap(self):
        class UnknownRunbookAgent(Agent):
            async def invoke(self, role, payload, model):
                if role == "runbook":
                    return model.model_validate({"runbook_id": "RB-unknown", "reason": "Synthetic"})
                return await super().invoke(role, payload, model)
        self.app.graph = __import__("Agents.graph", fromlist=["build_graph"]).build_graph(
            agent=UnknownRunbookAgent(), guardrails=Guard(), evidence=Evidence(), processing=Processing(),
            policy=self.app.policy, checkpointer=self.app.graph.checkpointer)
        state = IncidentState(incident_id="INC-unknown-runbook", owner_id="user", dataset_id="data", question="Why?", environment="demo", incident_time="2026-12-14T20:30:00Z")
        with self.assertRaisesRegex(ValueError, "unknown catalog entry"):
            await self.app.start(state)

    async def test_multiple_hypotheses_need_an_explicit_skeptic_selection(self):
        class AmbiguousAgent(Agent):
            called_runbook = False
            async def invoke(self, role, payload, model):
                if role == "analyst":
                    hypotheses = [{"summary": name, "supporting_event_ids": ["event-1"], "confidence": "medium", "confidence_reason": "Evidence"}
                                  for name in ("First cause", "Alternative cause")]
                    return model.model_validate({"hypotheses": hypotheses})
                if role == "runbook":
                    self.called_runbook = True
                return await super().invoke(role, payload, model)
        agent = AmbiguousAgent()
        self.app.graph = __import__("Agents.graph", fromlist=["build_graph"]).build_graph(
            agent=agent, guardrails=Guard(), evidence=Evidence(), processing=Processing(),
            policy=self.app.policy, checkpointer=self.app.graph.checkpointer)
        state = IncidentState(incident_id="INC-ambiguous", owner_id="user", dataset_id="data", question="Why?", environment="demo", incident_time="2026-12-14T20:30:00Z")
        thread, _ = await self.app.start(state)
        snapshot = await self.app.graph.aget_state({"configurable": {"thread_id": thread}})
        self.assertEqual(snapshot.values["skeptic_review"].verdict, "insufficient_evidence")
        self.assertEqual(snapshot.interrupts[0].value["type"], "report_review")
        self.assertFalse(agent.called_runbook)

    async def test_runbook_receives_only_the_selected_hypothesis(self):
        class SelectedAgent(Agent):
            async def invoke(self, role, payload, model):
                if role == "analyst":
                    return model.model_validate({"hypotheses": [{"summary": name, "supporting_event_ids": ["event-1"],
                        "confidence": "medium", "confidence_reason": "Evidence"} for name in ("First cause", "Selected cause")]})
                if role == "skeptic":
                    return model.model_validate({"verdict": "supported", "reason": "Selected second", "supported_hypothesis_index": 1, "actionable_incident": True})
                if role == "runbook":
                    self.input = payload
                return await super().invoke(role, payload, model)
        agent = SelectedAgent()
        self.app.graph = __import__("Agents.graph", fromlist=["build_graph"]).build_graph(
            agent=agent, guardrails=Guard(), evidence=Evidence(), processing=Processing(),
            policy=self.app.policy, checkpointer=self.app.graph.checkpointer)
        state = IncidentState(incident_id="INC-selected", owner_id="user", dataset_id="data", question="Why?", environment="demo", incident_time="2026-12-14T20:30:00Z")
        thread, _ = await self.app.start(state)
        snapshot = await self.app.graph.aget_state({"configurable": {"thread_id": thread}})
        self.assertEqual(snapshot.interrupts[0].value["type"], "remediation_review")
        self.assertEqual([h["summary"] for h in agent.input["hypotheses"]], ["Selected cause"])
        self.assertEqual(agent.input["supporting_services"], ["fraud-svc"])

    async def test_out_of_range_supported_hypothesis_does_not_reach_runbook(self):
        class BadIndexAgent(Agent):
            called_runbook = False
            async def invoke(self, role, payload, model):
                if role == "skeptic":
                    return model.model_validate({"verdict": "supported", "reason": "Invalid choice", "supported_hypothesis_index": 7})
                if role == "runbook":
                    self.called_runbook = True
                return await super().invoke(role, payload, model)
        agent = BadIndexAgent()
        self.app.graph = __import__("Agents.graph", fromlist=["build_graph"]).build_graph(
            agent=agent, guardrails=Guard(), evidence=Evidence(), processing=Processing(),
            policy=self.app.policy, checkpointer=self.app.graph.checkpointer)
        state = IncidentState(incident_id="INC-bad-index", owner_id="user", dataset_id="data", question="Why?", environment="demo", incident_time="2026-12-14T20:30:00Z")
        thread, _ = await self.app.start(state)
        snapshot = await self.app.graph.aget_state({"configurable": {"thread_id": thread}})
        self.assertEqual(snapshot.values["skeptic_review"].verdict, "insufficient_evidence")
        self.assertEqual(snapshot.interrupts[0].value["type"], "report_review")
        self.assertFalse(agent.called_runbook)

    async def test_deployment_change_target_counts_as_supporting_service(self):
        from dataclasses import replace
        class ChangeEvidence(Evidence):
            async def resolve(self, dataset, ids, plan, policy):
                events = await super().resolve(dataset, ids, plan, policy)
                return [event.model_copy(update={"service": "deploy-svc", "fields": {"event": "config_applied", "target": "fraud-svc", "previous": 50, "current": 5}}) for event in events]
        class ScaleAgent(Agent):
            async def invoke(self, role, payload, model):
                if role == "runbook":
                    return model.model_validate({"runbook_id": "RB-12", "reason": "Fixture target"})
                return await super().invoke(role, payload, model)
        policy = replace(self.app.policy, services=frozenset({"fraud-svc", "deploy-svc"}))
        self.app.graph = __import__("Agents.graph", fromlist=["build_graph"]).build_graph(
            agent=ScaleAgent(), guardrails=Guard(), evidence=ChangeEvidence(), processing=Processing(),
            policy=policy, checkpointer=self.app.graph.checkpointer)
        state = IncidentState(incident_id="INC-change-target", owner_id="user", dataset_id="data", question="Why?", environment="demo", incident_time="2026-12-14T20:30:00Z")
        thread, _ = await self.app.start(state)
        snapshot = await self.app.graph.aget_state({"configurable": {"thread_id": thread}})
        self.assertEqual(snapshot.interrupts[0].value["type"], "remediation_review")
        self.assertEqual(snapshot.values["runbook"]["id"], "RB-12")
        self.assertEqual(snapshot.values["runbook_basis_services"], ["deploy-svc", "fraud-svc"])

    async def test_skeptic_search_retry_is_bounded(self):
        class RetryAgent(Agent):
            def __init__(self):
                self.analyses = 0
            async def invoke(self, role, payload, model):
                if role == "skeptic":
                    self.analyses += 1
                    return model.model_validate({"verdict": "investigate_further", "reason": "Need more evidence", "missing_evidence": ["Earlier change"]})
                return await super().invoke(role, payload, model)
        agent = RetryAgent()
        self.app.graph = __import__("Agents.graph", fromlist=["build_graph"]).build_graph(
            agent=agent, guardrails=Guard(), evidence=Evidence(), processing=Processing(),
            policy=self.app.policy, checkpointer=self.app.graph.checkpointer)
        state = IncidentState(incident_id="INC-7", owner_id="user", dataset_id="data", question="Why?", environment="demo", incident_time="2026-12-14T20:30:00Z")
        thread, _ = await self.app.start(state)
        snapshot = await self.app.graph.aget_state({"configurable": {"thread_id": thread}})
        self.assertEqual(agent.analyses, 3)
        self.assertEqual(snapshot.values["investigation_round"], 2)
        self.assertEqual(snapshot.interrupts[0].value["type"], "report_review")

    async def test_unspecified_evidence_gap_does_not_trigger_another_search(self):
        class NoGapAgent(Agent):
            async def invoke(self, role, payload, model):
                if role == "skeptic":
                    return model.model_validate({"verdict": "investigate_further", "reason": "Need more", "missing_evidence": [" "]})
                return await super().invoke(role, payload, model)
        class CountingEvidence(Evidence):
            searches = 0
            async def search(self, dataset, plan, policy):
                self.searches += 1
                return await super().search(dataset, plan, policy)
        evidence = CountingEvidence()
        self.app.graph = __import__("Agents.graph", fromlist=["build_graph"]).build_graph(
            agent=NoGapAgent(), guardrails=Guard(), evidence=evidence, processing=Processing(),
            policy=self.app.policy, checkpointer=self.app.graph.checkpointer)
        state = IncidentState(incident_id="INC-no-gap", owner_id="user", dataset_id="data", question="Why?", environment="demo", incident_time="2026-12-14T20:30:00Z")
        thread, _ = await self.app.start(state)
        snapshot = await self.app.graph.aget_state({"configurable": {"thread_id": thread}})
        self.assertEqual(evidence.searches, 1)
        self.assertEqual(snapshot.values["skeptic_review"].verdict, "insufficient_evidence")
        self.assertIn("No concrete evidence gap", snapshot.values["skeptic_review"].reason)
        self.assertEqual(snapshot.interrupts[0].value["type"], "report_review")

    async def test_deeper_search_revalidates_and_preserves_prior_evidence(self):
        class RoundEvidence(Evidence):
            def __init__(self):
                self.searches = 0
                self.resolutions = []
                self.windows = []
            async def search(self, dataset, plan, policy):
                self.searches += 1
                self.windows.append(plan.window)
                event_id = f"event-{self.searches}"
                return EvidenceBatch(chunks=[Chunk(dataset_id=dataset, chunk_id=f"chunk-{self.searches}", service="fraud-svc", window=plan.window, event_ids=[event_id], sanitized_text="event")], coverage="complete")
            async def resolve(self, dataset, ids, plan, policy):
                self.resolutions.append(set(ids))
                return [Event(dataset_id=dataset, event_id=i, timestamp="2026-12-14T20:35:00Z", service="fraud-svc", level="ERROR", message="fixture", source_ref={"line_number": 1}) for i in ids]
        class RoundProcessing(Processing):
            async def timeline(self, dataset, chunks, groups, plan, policy):
                return TimelineBatch(events=await source.resolve(dataset, [i for c in chunks for i in c.event_ids], plan, policy))
        class RoundAgent(Agent):
            def __init__(self):
                self.rounds = 0
                self.timelines = []
            async def invoke(self, role, payload, model):
                if role == "analyst":
                    self.timelines.append({e["event_id"] for e in payload["timeline"]})
                if role == "skeptic":
                    self.rounds += 1
                    if self.rounds == 1:
                        return model.model_validate({"verdict": "investigate_further", "reason": "Need context", "missing_evidence": ["another event"]})
                return await super().invoke(role, payload, model)
        source = RoundEvidence()
        agent = RoundAgent()
        self.app.graph = __import__("Agents.graph", fromlist=["build_graph"]).build_graph(
            agent=agent, guardrails=Guard(), evidence=source, processing=RoundProcessing(),
            policy=self.app.policy, checkpointer=self.app.graph.checkpointer)
        state = IncidentState(incident_id="INC-followup", owner_id="user", dataset_id="data", question="Why?", environment="demo", incident_time="2026-12-14T20:30:00Z")
        thread, _ = await self.app.start(state)
        snapshot = await self.app.graph.aget_state({"configurable": {"thread_id": thread}})
        self.assertEqual(agent.timelines, [{"event-1"}, {"event-1", "event-2"}])
        self.assertIn({"event-1", "event-2"}, source.resolutions)
        self.assertEqual([window.minutes for window in source.windows], [30, 60])
        self.assertEqual([c.chunk_id for c in snapshot.values["candidates"]], ["chunk-2"])

    async def test_deeper_search_fails_closed_when_prior_evidence_no_longer_resolves(self):
        class VanishingEvidence(Evidence):
            def __init__(self):
                self.round = 0
            async def search(self, dataset, plan, policy):
                self.round += 1
                return await super().search(dataset, plan, policy)
            async def resolve(self, dataset, ids, plan, policy):
                if self.round > 1:
                    return []
                return await super().resolve(dataset, ids, plan, policy)
        class RetryOnceAgent(Agent):
            async def invoke(self, role, payload, model):
                if role == "skeptic":
                    return model.model_validate({"verdict": "investigate_further", "reason": "Need context", "missing_evidence": ["earlier config"]})
                return await super().invoke(role, payload, model)
        self.app.graph = __import__("Agents.graph", fromlist=["build_graph"]).build_graph(
            agent=RetryOnceAgent(), guardrails=Guard(), evidence=VanishingEvidence(), processing=Processing(),
            policy=self.app.policy, checkpointer=self.app.graph.checkpointer)
        state = IncidentState(incident_id="INC-vanish", owner_id="user", dataset_id="data", question="Why?", environment="demo", incident_time="2026-12-14T20:30:00Z")
        with self.assertRaisesRegex(PermissionError, "prior evidence"):
            await self.app.start(state)

    async def test_review_revision_creates_a_new_proposal(self):
        state = IncidentState(incident_id="INC-8", owner_id="user", dataset_id="data", question="Why?", environment="demo", incident_time="2026-12-14T20:30:00Z")
        thread, _ = await self.app.start(state)
        config = {"configurable": {"thread_id": thread}}
        before = await self.app.graph.aget_state(config)
        await self.app.resume(thread, {"proposal_id": before.values["proposal_id"], "decision": "changes_requested", "comment": "Please reconsider."})
        after = await self.app.graph.aget_state(config)
        self.assertEqual(after.interrupts[0].value["type"], "remediation_review")
        self.assertNotEqual(after.values["proposal_id"], before.values["proposal_id"])
        self.assertEqual(after.values["review_revision_count"], 1)
        self.assertFalse(after.values["review"]["revision_limit_reached"])

    async def test_review_revision_limit_records_unresolved_decision(self):
        class RecordingAgent(Agent):
            async def invoke(self, role, payload, model):
                if role == "scribe":
                    self.scribe_review = payload["review"]
                return await super().invoke(role, payload, model)
        agent = RecordingAgent()
        self.app.graph = __import__("Agents.graph", fromlist=["build_graph"]).build_graph(
            agent=agent, guardrails=Guard(), evidence=Evidence(), processing=Processing(),
            policy=self.app.policy, checkpointer=self.app.graph.checkpointer)
        state = IncidentState(incident_id="INC-review-limit", owner_id="user", dataset_id="data", question="Why?", environment="demo", incident_time="2026-12-14T20:30:00Z")
        thread, _ = await self.app.start(state)
        config = {"configurable": {"thread_id": thread}}
        for _ in range(2):
            snapshot = await self.app.graph.aget_state(config)
            self.assertEqual(snapshot.interrupts[0].value["type"], "remediation_review")
            await self.app.resume(thread, {"proposal_id": snapshot.values["proposal_id"], "decision": "changes_requested", "comment": "Please reconsider."})
        snapshot = await self.app.graph.aget_state(config)
        self.assertEqual(snapshot.interrupts[0].value["type"], "report_review")
        review = snapshot.values["review"]
        self.assertEqual(review["decision"], "changes_requested")
        self.assertTrue(review["revision_limit_reached"])
        self.assertTrue(review["proposal_snapshot"]["id"])
        self.assertTrue(review["reviewed_at"].endswith("+00:00"))
        self.assertTrue(agent.scribe_review["revision_limit_reached"])

    async def report_review_snapshot(self):
        state = IncidentState(incident_id="INC-report", owner_id="user", dataset_id="data", question="Why?", environment="demo", incident_time="2026-12-14T20:30:00Z")
        thread, _ = await self.app.start(state)
        config = {"configurable": {"thread_id": thread}}
        snapshot = await self.app.graph.aget_state(config)
        await self.app.resume(thread, {"proposal_id": snapshot.values["proposal_id"], "decision": "approved"})
        return thread, config, await self.app.graph.aget_state(config)

    async def test_edited_report_requires_explicit_confirmation(self):
        thread, config, snapshot = await self.report_review_snapshot()
        old_id = snapshot.values["report_id"]
        await self.app.resume(thread, {"report_id": old_id, "decision": "edit_and_approve",
                                       "edited_text": "The pool change could explain the timeout.",
                                       "cited_event_ids": ["event-1"]})
        paused = await self.app.graph.aget_state(config)
        self.assertEqual(paused.interrupts[0].value["type"], "confirm_report_edit")
        self.assertIn("not been independently checked", paused.interrupts[0].value["warning"])
        with self.assertRaisesRegex(ValueError, "stale report"):
            await self.app.resume(thread, {"report_id": "old-id", "decision": "confirm"})
        result = await self.app.resume(thread, {"report_id": old_id, "decision": "confirm"})
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["report"].text, "The pool change could explain the timeout.")
        self.assertNotEqual(result["report_id"], old_id)
        self.assertEqual(result["report_review"]["support_verification"], "not_independently_verified")
        self.assertTrue(result["report_review"]["reviewed_at"].endswith("+00:00"))

    async def test_cancel_edited_report_returns_to_review(self):
        thread, config, snapshot = await self.report_review_snapshot()
        report_id = snapshot.values["report_id"]
        original_text = snapshot.values["report"].text
        self.assertIn('search returns a sample', original_text)
        await self.app.resume(thread, {"report_id": report_id, "decision": "edit_and_approve", "edited_text": "New wording"})
        await self.app.resume(thread, {"report_id": report_id, "decision": "cancel"})
        snapshot = await self.app.graph.aget_state(config)
        self.assertEqual(snapshot.interrupts[0].value["type"], "report_review")
        self.assertEqual(snapshot.values["report_id"], report_id)
        self.assertEqual(snapshot.values["report"].text, original_text)

    async def test_edited_report_rejects_unknown_citations_before_checkpoint(self):
        thread, config, snapshot = await self.report_review_snapshot()
        with self.assertRaisesRegex(ValueError, "unknown evidence"):
            await self.app.resume(thread, {"report_id": snapshot.values["report_id"], "decision": "edit_and_approve",
                                           "edited_text": "Unsupported", "cited_event_ids": ["MISSING"]})
        after = await self.app.graph.aget_state(config)
        self.assertEqual(snapshot.config["configurable"]["checkpoint_id"], after.config["configurable"]["checkpoint_id"])

    async def test_blocked_report_edit_does_not_create_a_checkpoint(self):
        thread, config, snapshot = await self.report_review_snapshot()
        with self.assertRaisesRegex(ValueError, "blocked"):
            await self.app.resume(thread, {"report_id": snapshot.values["report_id"], "decision": "edit_and_approve",
                                           "edited_text": "BLOCK"})
        after = await self.app.graph.aget_state(config)
        self.assertEqual(snapshot.config["configurable"]["checkpoint_id"], after.config["configurable"]["checkpoint_id"])

    async def test_repeated_report_approval_does_not_apply_twice(self):
        thread, config, snapshot = await self.report_review_snapshot()
        approval = {"report_id": snapshot.values["report_id"], "decision": "approve"}
        await self.app.resume(thread, approval)
        completed = await self.app.graph.aget_state(config)
        with self.assertRaisesRegex(ValueError, "not awaiting"):
            await self.app.resume(thread, approval)
        after = await self.app.graph.aget_state(config)
        self.assertEqual(completed.config["configurable"]["checkpoint_id"], after.config["configurable"]["checkpoint_id"])


if __name__ == "__main__":
    unittest.main()
