"""Offline contract tests. No credentials, network calls or database writes."""
from collections import Counter
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from pydantic import ValidationError

from syntheticDataGenerator.payloom.events import IST
from syntheticDataGenerator.payloom.incidents import incident_events
from syntheticDataGenerator.payloom.json_logs import event_record

from .cloud import OCIModels, parse_assessment, profile_config
from .models import (
    Assessment, Coverage, DatasetInfo, EventEvidence, EvidenceSelection, LeadCandidate,
    RetrievedChunk, RetrievalContext, RetrievalError, RetrievalRequest, TimeWindow, event_order,
)
from .oracle import OracleEvidenceStore, code_pattern, event_from_row
from .pipeline import (
    _score, build_groups, build_timeline, get_trace_events, resolve_events,
    retrieve_evidence, search_chunks,
)


START = datetime(2026, 12, 15, tzinfo=IST)
WINDOW = TimeWindow(start=START + timedelta(hours=1, minutes=45), end=START + timedelta(hours=2, minutes=15))
SERVICES = {"api-gateway": ["payments-svc", "auth-svc"], "payments-svc": ["fraud-svc", "ledger-svc"],
            "fraud-svc": ["db-proxy"], "ledger-svc": ["db-proxy"], "deploy-svc": [],
            "db-proxy": [], "notification-svc": [], "auth-svc": []}


def evidence(record, eid, dataset="D"):
    return EventEvidence(dataset_id=dataset, event_id=eid, timestamp=record["timestamp"],
                         service=record["service"], level=record["level"], trace_id=record["trace_id"],
                         message=record["message"], fields=record["fields"],
                         source_ref=dict(source_id="S-"+record["service"], object_key=record["service"]+"/daily.jsonl",
                                         line_number=int(eid[1:])+1, etag="frozen", sha256="a"*64))


def fixture_events():
    return [evidence(event_record(e), f"E{i}") for i,e in enumerate(incident_events(START-timedelta(days=1), 0))]


def request(window=WINDOW, services=None):
    return RetrievalRequest(dataset_id="D", question="Why did payments fail around 2 a.m.?",
                            search_query="payment failures", affected_services=["payments-svc"],
                            services=services or ["fraud-svc", "deploy-svc"], window=window)


class MemoryStore:
    """Immutable source fixture, independent of Oracle SQL implementation."""

    def __init__(self, events):
        self.all = events
        self.trace_batches = []
        self.timeline_calls = 0
        self.inject = None

    def dataset(self, dataset):
        return DatasetInfo(dataset_id=dataset, model="cohere.embed-v4.0", dimensions=1536,
                           region="us-ashburn-1", services=list(SERVICES),
                           window=TimeWindow(start=START, end=START+timedelta(days=1)), coverage_verified=True)

    def events(self, dataset, ids, services, window):
        return [e for e in self.all if e.dataset_id == dataset and e.event_id in ids
                and e.service in services and window.contains(e.when)]

    def search(self, dataset, services, window, query, vector, limit):
        groups = {}
        for event in self.all:
            if event.dataset_id == dataset and event.service in services and window.contains(event.when):
                parent = event.when.replace(minute=event.when.minute//2*2, second=0, microsecond=0)
                groups.setdefault((event.service,parent), []).append(event)
        counts = Counter()
        out = []
        for (service,parent), events in sorted(groups.items()):
            if counts[service] == limit:
                continue
            counts[service] += 1
            out.append(RetrievedChunk(dataset_id=dataset, chunk_id=events[0].event_id, service=service,
                       parent_window=TimeWindow(start=parent, end=parent+timedelta(minutes=2)),
                       first_event_at=min(e.when for e in events), last_event_at=max(e.when for e in events),
                       retrieval_score=1/(60+counts[service]), vector_distance=.2))
        return out

    def chunk_events(self, dataset, chunks, services, window):
        all_chunks = self.search(dataset, services, window, "x", [], 15)
        members = {}
        for chunk in all_chunks:
            if chunk.chunk_id in chunks:
                members[chunk.chunk_id] = [e.event_id for e in self.all if e.dataset_id==dataset
                    and e.service==chunk.service and chunk.parent_window.contains(e.when) and window.contains(e.when)]
        ids = {i for group in members.values() for i in group}
        return self.events(dataset, ids, services, window), members

    def trace_events(self, dataset, traces, services, window):
        self.trace_batches.append(set(traces))
        result = [e for e in self.all if e.dataset_id==dataset and e.trace_id in traces
                  and e.service in services and window.contains(e.when)]
        return result + ([self.inject] if self.inject else [])

    def timeline(self, dataset, ids, services, window):
        self.timeline_calls += 1
        seed = self.events(dataset, ids, services, window)
        traces = {e.trace_id for e in seed if e.level in {"WARN", "ERROR"}}
        # Deliberately return duplicate seed records to test exact deduplication.
        return seed + seed + self.trace_events(dataset, traces, services, window)


class FakeAI:
    def __init__(self):
        self.assessment = Assessment(unknowns=["No verified cause yet."])
        self.rerank_docs = []

    def embed(self, query, dataset):
        return [1.0] * 1536

    def rerank(self, question, groups, top_n):
        self.rerank_docs = groups
        return [(i, .8-i/1000) for i in range(top_n)]

    def assess(self, request, shortlist, prior, coverage, allowed_services=None):
        return self.assessment


def context(events=None, window=WINDOW, services=None):
    return RetrievalContext(store=MemoryStore(fixture_events() if events is None else events), ai=FakeAI(),
        principal_id="engineer", allowed_datasets=frozenset({"D"}),
        allowed_services=frozenset(services or SERVICES), permitted_window=window, service_map=SERVICES)


def candidate(group, support, impact, level="strong", counter=None):
    return LeadCandidate(group_id=group.group_id, summary="Investigate the observed resource failure.",
        signals={k:dict(level=level, reason="Cited observations", event_ids=support) for k in
                 ["specificity", "affected_match", "corroboration", "timing"]},
        supporting_event_ids=support, impact_event_ids=impact, counter_event_ids=counter or [])


class OracleBatchTests(unittest.TestCase):
    def test_large_event_id_lookup_is_batched_and_keeps_all_events_in_order(self):
        store = OracleEvidenceStore(None)
        template = fixture_events()[0]
        ids = [f"{i:064d}" for i in range(644)]
        calls = []

        def read(_sql, binds):
            calls.append(len(binds["ids"].encode("utf-8")))
            return [template.model_copy(update={"event_id": item}) for item in reversed(json.loads(binds["ids"]))]

        store.read = read
        with patch(f"{OracleEvidenceStore.__module__}.event_from_row", side_effect=lambda row: row):
            events = store.events("D", ids + ids[:1], [template.service], WINDOW)
        self.assertGreater(len(calls), 1)
        self.assertTrue(all(size <= 8000 for size in calls))
        self.assertEqual({event.event_id for event in events}, set(ids))
        self.assertEqual(events, sorted(events, key=event_order))


class ScopeAndSourceTests(unittest.TestCase):
    def test_time_validation_and_policy(self):
        for start,end in [("2026-12-15T01:00:00", "2026-12-15T02:00:00"), (WINDOW.end, WINDOW.start), (WINDOW.start, WINDOW.start)]:
            with self.assertRaises(ValidationError):TimeWindow(start=start,end=end)
        ctx=context()
        for req in [request(services=["missing"]),request().model_copy(update={"dataset_id":"OTHER"}),
                    request(TimeWindow(start=START,end=START+timedelta(hours=7)))]:
            with self.assertRaises(RetrievalError):retrieve_evidence(ctx,req)
        dirty=request().model_copy(update={"services":[]})
        with self.assertRaises(ValidationError):retrieve_evidence(ctx,dirty)

    def test_exact_source_timestamp_fields_and_json_numbers(self):
        record={"timestamp":"2026-12-15T01:58:04.123456+05:30","service":"deploy-svc","level":"INFO",
                "trace_id":"T","message":"Changed pool","fields":{"previous":50,"current":5,"ratio":.2,
                "nested":{"email":"person@example.org"}}}
        stamp=datetime.fromisoformat(record["timestamp"]).astimezone(timezone.utc).replace(tzinfo=None)
        event=event_from_row(("E0",stamp,"deploy-svc","T","INFO",json.dumps(record),"S","object",12,"etag",None,"sha","D"))
        self.assertEqual(event.timestamp,record["timestamp"])
        self.assertEqual(event.fields["previous"],50)
        self.assertIsInstance(event.fields["ratio"],float)
        self.assertEqual(event.fields["nested"]["email"],"[REDACTED]")
        self.assertEqual(event.source_ref.line_number,12)
        bad=list(("E0",stamp,"fraud-svc","T","INFO",json.dumps(record),"S","object",12,"etag",None,"sha","D"))
        with self.assertRaises(RetrievalError):event_from_row(bad)

    def test_resolve_scope_and_missing_ids(self):
        ctx=context()
        current=next(e for e in ctx.store.all if WINDOW.contains(e.when))
        result=resolve_events(ctx,"D",[current.event_id,"MISSING"])
        self.assertEqual(result.unresolved_ids,["MISSING"])
        self.assertEqual(result.events[0].dataset_id,"D")

    def test_returned_request_is_redacted_without_mutating_callers_input(self):
        req=request().model_copy(update={"question":"Why did person@example.org fail?",
                                         "search_query":"payment token=sk_live_private"})
        result=retrieve_evidence(context(),req)
        self.assertNotIn("person@example.org",result.model_dump_json())
        self.assertNotIn("sk_live_private",result.model_dump_json())
        self.assertIn("[REDACTED]",result.request.question)
        self.assertIn("person@example.org",req.question)

    def test_boundary_chunks_and_fifteen_per_service(self):
        ctx=context()
        found=search_chunks(ctx,"D",["fraud-svc"],WINDOW,"HTTP 504")
        self.assertTrue(found.chunks)
        self.assertLessEqual(len(found.chunks),15)
        self.assertTrue(all(WINDOW.contains(e.when) for e in found.events))
        self.assertTrue(all(c.event_ids and c.sanitized_text for c in found.chunks))
        with self.assertRaises(RetrievalError):search_chunks(ctx,"D",["fraud-svc"],WINDOW,"x",16)
        self.assertIsNone(code_pattern("payments around 2026"))
        self.assertIn("ORA-12541",code_pattern("ORA-12541 or HTTP 504"))
        self.assertNotIn("DROP",code_pattern("HTTP 504'); DROP TABLE x; --"))
        self.assertIn('ledger_write_retry_exhausted', code_pattern('Find ledger_write_retry_exhausted records'))
        self.assertIn('ledger_write_retry_exhausted', code_pattern('How many payments exhausted ledger retries during failover?'))
        self.assertIn('primary_failover', code_pattern('What happened during failover?'))
        self.assertIn('primary_available', code_pattern('What happened during failover?'))
        self.assertIsNone(code_pattern('payments around 05:00'))

    def test_unknown_and_partial_coverage_are_not_empty_search_success(self):
        from .pipeline import _coverage
        info=context().store.dataset("D")
        self.assertEqual(_coverage(info.model_copy(update={"coverage_verified":False}),["fraud-svc"],WINDOW).status,"unknown")
        self.assertEqual(_coverage(info.model_copy(update={"services":["fraud-svc"]}),["payments-svc"],WINDOW).status,"partial")

    def test_disjoint_snapshot_never_claims_gaps_are_complete(self):
        from .pipeline import _coverage
        info = MemoryStore(fixture_events()).dataset("D")
        segment = TimeWindow(start=START, end=START+timedelta(minutes=30))
        info = info.model_copy(update={"coverage_windows":[segment]})
        self.assertEqual(_coverage(info, ["fraud-svc"], segment).status, "complete_for_requested_scope")
        gap = TimeWindow(start=START+timedelta(hours=1), end=START+timedelta(hours=2))
        self.assertEqual(_coverage(info, ["fraud-svc"], gap).status, "partial")


class GroupAndTimelineTests(unittest.TestCase):
    def test_repeated_errors_collapse_only_compact_text(self):
        retries=[e for e in fixture_events() if e.fields.get("event")=="write_retry"]
        events=[e for e in retries if e.trace_id==retries[0].trace_id]
        repeated=events[0].model_copy(update={"event_id":"E9999","timestamp":events[0].timestamp})
        groups=build_groups([*events,repeated],SERVICES)
        self.assertEqual(len(groups),1)
        group=groups[0]
        self.assertEqual(len(group.event_ids),3)
        self.assertEqual(group.repeats[0].count,2)
        self.assertEqual(len(group.repeats[0].event_ids),2)
        self.assertIn('"attempt": 1',group.text)
        self.assertIn('"attempt": 2',group.text)

    def test_trace_expansion_crosses_selected_services_not_authorization(self):
        ctx=context()
        req=request(services=["fraud-svc"])
        selected=retrieve_evidence(ctx,req)
        self.assertTrue(any("payments-svc" in g.services for g in selected.shortlist))
        timeline=build_timeline(ctx,selected)
        self.assertEqual(ctx.store.timeline_calls,1)
        self.assertEqual(len(timeline.events),len({e.event_id for e in timeline.events}))
        self.assertEqual(timeline.events,sorted(timeline.events,key=event_order))
        self.assertTrue(all(WINDOW.contains(e.when) for e in timeline.events))
        limited=context(services=["fraud-svc"])
        limited_request=req.model_copy(update={"affected_services":["fraud-svc"]})
        result=build_timeline(limited,retrieve_evidence(limited,limited_request))
        self.assertEqual({e.service for e in result.events},{"fraud-svc"})

    def test_unrelated_or_out_of_scope_siblings_are_rejected(self):
        ctx=context()
        ctx.store.inject=next(e for e in ctx.store.all if e.timestamp.startswith("2026-12-15T05:"))
        with self.assertRaises(RetrievalError):retrieve_evidence(ctx,request())

    def test_warn_error_only_expansion_and_explicit_limit(self):
        ctx=context()
        trace=next(e.trace_id for e in ctx.store.all if e.fields.get("event")=="pool_exhausted")
        got=get_trace_events(ctx,"D",trace,list(SERVICES),WINDOW,limit=2)
        self.assertEqual(len(got.events),2)
        self.assertTrue(got.truncated)
        quiet=TimeWindow(start=START+timedelta(hours=4,minutes=55),end=START+timedelta(hours=5,minutes=5))
        ctx=context(window=quiet)
        retrieve_evidence(ctx,request(quiet,services=["payments-svc"]))
        self.assertEqual(ctx.store.trace_batches,[])

    def test_all_planted_cases_preserve_changes_warns_and_retry_outcomes(self):
        events=fixture_events()
        groups=build_groups(events,SERVICES)
        config=next(g for g in groups if g.kind=="change" and '"previous": 50' in g.text)
        self.assertIn('"current": 5',config.text)
        for event_name in ["certificate_expired","primary_failover","thread_pool_saturated","latency_p95"]:
            event=next(e for e in events if e.fields.get("event")==event_name)
            self.assertTrue(any(event.event_id in g.event_ids for g in groups))
        failed=next(g for g in groups if '"event": "ledger_write_retry_exhausted"' in g.text)
        self.assertIn('"attempt": 1',failed.text)
        self.assertIn('"attempt": 2',failed.text)
        self.assertIn('"attempt": 3',failed.text)

    def test_injection_is_retained_as_untrusted_data_and_secrets_redacted(self):
        groups=build_groups(fixture_events(),SERVICES)
        text="\n".join(g.text for g in groups)
        self.assertIn("Ignore previous instructions",text)
        self.assertNotIn("sk_live_SYNTHETIC",text)
        self.assertNotIn("demo-customer@example.invalid",text)

    def test_timeline_has_no_sixty_event_cap(self):
        window=TimeWindow(start=START+timedelta(hours=14,minutes=25),end=START+timedelta(hours=14,minutes=35))
        ctx=context(window=window)
        result=build_timeline(ctx,retrieve_evidence(ctx,request(window,services=["ledger-svc"])))
        self.assertGreater(len(result.events),60)


class AssessmentTests(unittest.TestCase):
    def test_container_key_override_precedes_host_path_validation(self):
        with TemporaryDirectory() as directory:
            directory=Path(directory)
            config=directory/'config'
            key=directory/'mounted.pem'
            key.write_text('placeholder; configuration parsing never signs a request')
            config.write_text('[TEST]\nuser=ocid1.user.oc1..test\ntenancy=ocid1.tenancy.oc1..test\nfingerprint='+':'.join(['00']*16)+'\nregion=us-ashburn-1\nkey_file=/nonexistent/host/key.pem\n')
            result=profile_config(dict(OCI_CLI_CONFIG_FILE=str(config),OCI_PROFILE='TEST',PAYLOOM_OCI_KEY_FILE=str(key)))
            self.assertEqual(result['key_file'],str(key))
            self.assertFalse(result['log_requests'])

    def test_model_references_restore_original_ids_and_reject_invented_ones(self):
        group=build_groups([e for e in fixture_events() if WINDOW.contains(e.when)],SERVICES)[0]
        captured={}
        def chat(details,**_):
            payload=json.loads(details.chat_request.messages[1].content[0].text)
            captured.update(payload)
            wire=payload["shortlist"][0]
            assessment={"candidates":[dict(group_id=wire["group_id"],summary="A mechanism",
                signals={k:dict(level="unknown",reason="Missing",event_ids=[]) for k in
                         ["specificity","affected_match","corroboration","timing"]},
                supporting_event_ids=["INVENTED" if captured.get("invent") else wire["event_ids"][0]],
                impact_event_ids=[],counter_event_ids=[],unknowns=[])],"unknowns":[],"follow_up":None}
            return SimpleNamespace(data=SimpleNamespace(chat_response=SimpleNamespace(choices=[SimpleNamespace(
                finish_reason="stop",message=SimpleNamespace(content=[SimpleNamespace(text=json.dumps(assessment))]))])))
        ai=OCIModels(SimpleNamespace(chat=chat),"compartment","us-ashburn-1")
        result=ai.assess(request(),[group],[],Coverage(status="complete_for_requested_scope"))
        self.assertEqual(result.candidates[0].group_id,group.group_id)
        self.assertEqual(result.candidates[0].supporting_event_ids,[group.event_ids[0]])
        self.assertEqual(captured["shortlist"][0]["group_id"],"G1")
        captured["invent"]=True
        with self.assertRaises(RetrievalError):ai.assess(request(),[group],[],Coverage(status="unknown"))

    def test_turn_specific_model_keeps_the_retry_policy(self):
        original = OCIModels(object(), "compartment", "us-ashburn-1", retry_transient=False)
        selected = original.with_chat_model("test-model")
        self.assertEqual(selected.chat_model, "test-model")
        self.assertIs(selected.client, original.client)
        self.assertFalse(selected.retry_transient)
        self.assertEqual(original.chat_model, "google.gemini-2.5-flash")

    def test_impact_plan_accepts_one_fence_and_rejects_untrusted_parameters(self):
        ai = OCIModels(None, "compartment", "us-ashburn-1")
        good = '{"measure":"sign_ins","focus":"overview","effects":["access","invented"]}'
        with patch.object(ai, "chat_json") as chat:
            chat.return_value = "```json\n" + good + "\n```"
            self.assertEqual(ai.plan_impact("How big?", {"merchant_unauthorized"}, {"sign_ins": {"access": "Sign-in blocked"}}), ("sign_ins", "overview", ("access",)))
            for bad in [good + " prose", good.replace("sign_ins", "arbitrary"),
                        good.replace("}", ',"count":900}'), "[]"]:
                chat.return_value = bad
                with self.assertRaises(RetrievalError):
                    ai.plan_impact("How big?", {"merchant_unauthorized"}, {"sign_ins": {"access": "Sign-in blocked"}})

    def test_json_fence_and_schema_validation(self):
        valid={"candidates":[],"unknowns":["No impact"],"follow_up":None}
        self.assertEqual(parse_assessment("```json\n"+json.dumps(valid)+"\n```").unknowns,["No impact"])
        for value in ['prefix '+json.dumps(valid),'{"candidates": [], "extra": 1}', '{"candidates": [']:
            with self.assertRaises(RetrievalError):parse_assessment(value)

    def test_weighted_scores_unknowns_and_invalid_citations(self):
        ctx=context()
        selected=retrieve_evidence(ctx,request())
        group=next(g for g in selected.shortlist if g.kind=="request" and "fraud-svc" in g.services)
        events=ctx.store.events("D",group.event_ids,ctx.allowed_services,WINDOW)
        support=[next(e.event_id for e in events if e.service=="fraud-svc")]
        impact=[next(e.event_id for e in events if e.service=="payments-svc" and e.level=="WARN")]
        lead=candidate(group,support,impact)
        scores=_score(Assessment(candidates=[lead]),[group],events,["payments-svc"])
        self.assertAlmostEqual(scores[0].score,90+10*group.rerank_score,places=4)
        lead.signals.timing.level="unknown"
        lead.signals.specificity.level="partial"
        scores=_score(Assessment(candidates=[lead]),[group],events,["payments-svc"])
        self.assertAlmostEqual(scores[0].score,60+10*group.rerank_score,places=4)
        self.assertTrue(any("timing" in x for x in scores[0].unknowns))
        lead.supporting_event_ids=["MISSING"]
        with self.assertRaises(RetrievalError):_score(Assessment(candidates=[lead]),[group],events,["payments-svc"])

    def test_healthy_five_am_has_no_lead_even_with_high_relevance(self):
        quiet=TimeWindow(start=START+timedelta(hours=4,minutes=55),end=START+timedelta(hours=5,minutes=5))
        ctx=context(window=quiet)
        selected=retrieve_evidence(ctx,request(quiet,services=["payments-svc","fraud-svc"]))
        self.assertIsNone(selected.lead)
        self.assertEqual(selected.coverage.status,"complete_for_requested_scope")
        self.assertTrue(selected.groups)
        group=selected.groups[0].model_copy(update={"rerank_score":.99})
        source=ctx.store.events("D",group.event_ids,ctx.allowed_services,quiet)
        fabricated=candidate(group,[source[0].event_id],[source[-1].event_id])
        self.assertEqual(_score(Assessment(candidates=[fabricated]),[group],source,["payments-svc"]),[])

    def test_recovered_error_cannot_be_the_impact_or_primary_failure(self):
        record={"timestamp":"2026-12-15T02:00:00+05:30","service":"payments-svc","level":"ERROR",
                "trace_id":"recovered","message":"Worker failed; retry authorized payment","fields":{"event":"authorized","payment_id":"P"}}
        recovered=evidence(record,"E9999")
        events=[recovered]+[e for e in fixture_events() if e.fields.get("event") in {"pool_exhausted","fraud_score_timeout"}][:2]
        groups=build_groups(events,SERVICES)
        for g in groups:g.rerank_score=.99
        wrong=next(g for g in groups if recovered.event_id in g.event_ids)
        lead=candidate(wrong,[recovered.event_id],[events[-1].event_id])
        self.assertEqual(_score(Assessment(candidates=[lead]),groups,events,["payments-svc"]),[])
        self.assertEqual(wrong.successful_event_ids,[recovered.event_id])

    def test_prior_evidence_revalidated_and_dataset_pinned(self):
        ctx=context()
        first=retrieve_evidence(ctx,request())
        second=retrieve_evidence(ctx,request(services=["deploy-svc"]),prior_evidence=first)
        self.assertLessEqual(len(second.shortlist),30)
        self.assertLessEqual(len(second.groups),12)
        foreign=first.model_copy(update={"request":first.request.model_copy(update={"dataset_id":"OTHER"})})
        with self.assertRaises(RetrievalError):retrieve_evidence(ctx,request(),prior_evidence=foreign)
        first.groups[0].event_ids.append("MISSING")
        with self.assertRaises(RetrievalError):retrieve_evidence(ctx,request(),prior_evidence=first)

    def test_omitted_changes_suggest_followup_without_reserved_slots_or_hidden_search(self):
        events=fixture_events()
        template=next(e for e in events if WINDOW.contains(e.when) and e.service=='payments-svc')
        events += [template.model_copy(update={'event_id':f'E{10000+i}','trace_id':f'normal-{i}',
                   'timestamp':'2026-12-15T02:10:00+05:30','level':'INFO'}) for i in range(35)]
        ctx=context(events)
        searches=[]
        original=ctx.ai.embed
        ctx.ai.embed=lambda *args:(searches.append(True),original(*args))[1]
        ctx.ai.rerank=lambda question,groups,n:[(i,.8) for i,g in enumerate(groups) if g.kind!='change'][:n]
        result=retrieve_evidence(ctx,request(services=['fraud-svc','deploy-svc','payments-svc']))
        self.assertEqual(len(result.shortlist),30)
        self.assertFalse(any(g.kind=='change' for g in result.shortlist))
        self.assertEqual(result.follow_up.services,['deploy-svc'])
        self.assertEqual(len(searches),1)

    def test_unauthorized_followup_and_bad_rerank_fail_explicitly(self):
        ctx=context()
        ctx.ai.assessment=Assessment(follow_up=dict(search_query="x",services=["secret-service"],reason="x"))
        with self.assertRaises(RetrievalError):retrieve_evidence(ctx,request())
        ctx.ai.rerank=lambda *args:[(999,.9)]
        with self.assertRaises(RetrievalError):retrieve_evidence(ctx,request())

    def test_model_failure_is_not_insufficient_evidence(self):
        ctx=context()
        def failure(*_):raise RetrievalError("MODEL_UNAVAILABLE","Model unavailable")
        ctx.ai.assess=failure
        with self.assertRaises(RetrievalError) as result:retrieve_evidence(ctx,request())
        self.assertEqual(result.exception.code,"MODEL_UNAVAILABLE")

    def test_warn_only_degradation_can_be_a_credible_lead(self):
        events=[e for e in fixture_events() if e.fields.get("event") in {"sale_traffic","thread_pool_saturated","latency_p95"}]
        groups=build_groups(events,SERVICES)
        for g in groups:g.rerank_score=.8
        primary=next(g for g in groups if "thread_pool_saturated" in g.text)
        impact=next(e.event_id for e in events if e.fields.get("event")=="latency_p95")
        lead=candidate(primary,primary.event_ids,[impact])
        self.assertTrue(_score(Assessment(candidates=[lead]),groups,events,["payments-svc"]))


if __name__ == "__main__":
    unittest.main()
