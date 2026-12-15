"""Explicit live acceptance check; never runs automatically on import or startup."""
import argparse
import json
from pathlib import Path
import sys
from time import monotonic

from . import create_runtime, retrieve_evidence, build_timeline, search_chunks
from .models import RetrievalError, RetrievalRequest, TimeWindow, event_order


PILOT_DATASET = "76adff4de598c1764a9c19502a577c8196fd787c3f6c94a1e06995e2e14afd30"


def live_check(runtime, dataset_id):
    """A test driver, not a Commander or an automatic production retry loop.

    The two explicit follow-up plans exercise the agreed P1 acceptance case.
    Expected incident features below are test assertions, never retrieval hints
    or data supplied to the assessor. No answer-key file is loaded.
    """
    from datetime import timedelta

    info = runtime.store.dataset(dataset_id)
    if info.window is None:
        raise RetrievalError("CHECK_FAILED", "Live acceptance needs declared import coverage")
    context = runtime.context(principal_id="local-integration-check", allowed_datasets=[dataset_id],
                              allowed_services=info.services, permitted_window=info.window)
    request = RetrievalRequest(
        dataset_id=dataset_id, question="Why did payments fail around 2 a.m.?",
        search_query="Why did payments fail around 2 a.m.?", affected_services=["payments-svc"],
        services=info.services, window=info.window,
    )
    reports, prior = [], None
    # These are explicit test plans with the same bounds as the Commander.
    plans = [request,
             request.model_copy(update={"services":["deploy-svc"],
                 "search_query":"Deployment and configuration changes affecting payments and its dependencies before the failures"}),
             request.model_copy(update={"services":[s for s in ["fraud-svc","payments-svc","api-gateway"] if s in info.services],
                 "search_query":"Upstream resource failures and their effects on payment requests"})]
    final, timeline = None, None
    for round_no, plan in enumerate(plans):
        started = monotonic()
        selection = retrieve_evidence(context, plan, prior_evidence=prior)
        timeline = build_timeline(context, selection)
        elapsed = monotonic()-started
        if elapsed >= 60:
            raise RetrievalError("CHECK_FAILED", "Pilot evidence pipeline exceeded the 60-second budget")
        if len(selection.groups)>12 or len(selection.shortlist)>30:
            raise RetrievalError("CHECK_FAILED", "Evidence group budgets were exceeded")
        if timeline.events != sorted(timeline.events,key=event_order) or len(timeline.events)!=len({e.event_id for e in timeline.events}):
            raise RetrievalError("CHECK_FAILED", "Timeline order or exact-event deduplication failed")
        events = {e.event_id:e for e in timeline.events}
        kinds = {e.fields.get("event") for e in timeline.events}
        config = {i for i,e in events.items() if e.fields.get("event")=="config_applied"
                  and e.fields.get("previous")==50 and e.fields.get("current")==5}
        lead_support = set(selection.lead.supporting_event_ids) if selection.lead else set()
        chain = bool(config & lead_support) and {"pool_exhausted","fraud_score_timeout"} <= kinds and bool({"upstream_timeout","gateway_504_spike"} & kinds)
        reports.append({
            "round":round_no,"search_services":plan.services,"candidates":selection.candidates_count,
            "groups":selection.groups_count,"shortlisted":len(selection.shortlist),"selected":len(selection.groups),
            "timeline_events":len(timeline.events),"lead":selection.lead.model_dump(mode="json") if selection.lead else None,
            "coverage":selection.coverage.model_dump(),"unknowns":selection.unknowns,
            "follow_up":selection.follow_up.model_dump() if selection.follow_up else None,
            "timings":{**selection.timings,"timeline":timeline.timings["total"],"end_to_end":round(elapsed,4)},
            "search_order":selection.search_order,
            "oci_order":[g.group_id for g in selection.shortlist],
            "investigation_order":[g.group_id for g in selection.groups],
            "complete_p1_chain":chain,
        })
        print(json.dumps({"round":round_no,"candidates":selection.candidates_count,
              "groups":selection.groups_count,"shortlisted":len(selection.shortlist),"selected":len(selection.groups),
              "timeline_events":len(timeline.events),"lead":selection.lead.summary if selection.lead else None,
              "score":selection.lead.score if selection.lead else None,
              "timings":reports[-1]["timings"],"complete_p1_chain":chain}),flush=True)
        final, prior = selection, selection
        if chain:
            break
    if not reports[-1]["complete_p1_chain"]:
        raise RetrievalError("CHECK_FAILED", "P1 cause and impact chain were not recovered within two explicit follow-ups")
    # Exercise the exact-code branch of the actual Oracle hybrid query.
    code_hits = search_chunks(context,dataset_id,["api-gateway"],info.window,"HTTP 504",15)
    if not code_hits.chunks or not any(e.fields.get("status")==504 for e in code_hits.events):
        raise RetrievalError("CHECK_FAILED", "Exact HTTP-code search did not return source evidence")
    # A narrow window must clip stored two-minute parents before model exposure.
    tiny = TimeWindow(start=info.window.start+timedelta(minutes=20,seconds=30),
                      end=info.window.start+timedelta(minutes=21))
    narrow = search_chunks(context,dataset_id,["fraud-svc"],tiny,"timeouts",15)
    if any(not tiny.contains(e.when) for e in narrow.events):
        raise RetrievalError("CHECK_FAILED", "Narrow window leaked boundary events")
    return {"passed":True,"dataset_id":dataset_id,"rounds":reports,
            "http_code_search":True,"narrow_window_filter":True,
            "timeline_line_ids":[{"event_id":e.event_id,"source_ref":e.source_ref.model_dump()} for e in timeline.events]}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live-check",action="store_true",help="Run read-only pilot acceptance against Oracle and OCI (billable inference)")
    parser.add_argument("--env-file")
    parser.add_argument("--dataset-id",default=PILOT_DATASET)
    parser.add_argument("--output",type=Path,help="Write a redacted validation report")
    args=parser.parse_args()
    if not args.live_check:
        parser.error("Choose --live-check; run offline checks with python -m unittest RAG.retrieval.test_retrieval")
    try:
        with create_runtime(args.env_file) as runtime:
            report=live_check(runtime,args.dataset_id)
        if args.output:
            args.output.parent.mkdir(parents=True,exist_ok=True)
            args.output.write_text(json.dumps(report,indent=2)+"\n")
            args.output.chmod(0o600)
        print(json.dumps({"passed":True,"rounds":len(report["rounds"]),"report":str(args.output) if args.output else None}))
        return 0
    except RetrievalError as exc:
        print(json.dumps({"passed":False,"code":exc.code,"message":str(exc)}),file=sys.stderr)
        return 1
    except Exception as exc:
        # Config/SDK exceptions may contain connection details. Keep the CLI safe.
        print(json.dumps({"passed":False,"code":"STARTUP_FAILED","type":type(exc).__name__}),file=sys.stderr)
        return 1


if __name__=="__main__":
    raise SystemExit(main())
