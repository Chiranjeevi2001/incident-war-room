"""Scoped retrieval, compact groups, validated lead selection and exact timelines."""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable
from hashlib import sha256
import json
import re
from time import monotonic

from syntheticDataGenerator.payloom.json_logs import _redact_text

from .models import (
    Assessment, ChunkSearch, Coverage, EventResult, EvidenceGroup, EvidenceSelection,
    FollowUp, InvestigationLead, Repeat, RetrievalContext, RetrievalError, RetrievalRequest,
    TimelineResult, event_order,
)


CHANGE_EVENTS = frozenset({"config_applied", "config_change", "config_changed", "configuration_changed",
                           "rollout_completed", "deployment_completed", "deployment", "deployed"})
WEIGHTS = {"specificity": 30, "affected_match": 25, "corroboration": 20, "timing": 15}
FACTORS = {"none": 0, "unknown": 0, "partial": .5, "strong": 1}
# In the producer's event contract these operations ultimately succeeded, even
# when their severity records a recovered local failure. These are operation
# outcomes, not incident IDs or a planted-answer lookup.
SUCCESS_EVENTS = frozenset({"checkout_started", "credential_verified", "payment_created", "risk_scored",
                            "authorized", "database_write", "write_committed", "payment_completed", "receipt_sent"})


def _successful(event):
    outcome = event.fields.get("outcome")
    outcome = outcome if isinstance(outcome, str) else None
    operation = event.fields.get("event")
    operation = operation if isinstance(operation, str) else None
    status = event.fields.get("status")
    if outcome in {"failed", "failure", "timeout", "exhausted"} or (type(status) in {int, float} and status >= 400):
        return False
    return outcome in {"success", "succeeded", "completed", "recovered"} or operation in SUCCESS_EVENTS


def _guard(context, dataset_id, services, window):
    if (not context.principal_id or dataset_id not in context.allowed_datasets
            or not services or not set(services) <= context.allowed_services
            or not set(services) <= context.service_map.keys()):
        raise RetrievalError("ACCESS_DENIED", "Evidence scope is unavailable")
    if (window.minutes > min(context.max_window_minutes, 360)
            or window.start < context.permitted_window.start
            or window.end > context.permitted_window.end):
        raise RetrievalError("INVALID_SCOPE", "Time window exceeds trusted policy")
    info = context.store.dataset(dataset_id)
    if info.dataset_id != dataset_id:
        raise RetrievalError("SOURCE_MISMATCH", "Unexpected dataset metadata")
    return info


def _coverage(info, services, window):
    if not info.coverage_verified or info.window is None:
        return Coverage(status="unknown", warnings=["Import coverage has not been verified for this snapshot."])
    warnings = []
    missing = sorted(set(services) - set(info.services))
    if missing:
        warnings.append("Services not imported: " + ", ".join(missing))
    if window.start < info.window.start or window.end > info.window.end:
        warnings.append("Requested time extends outside the imported interval.")
    if info.coverage_windows and not any(window.start >= segment.start and window.end <= segment.end for segment in info.coverage_windows):
        warnings.append("Requested time includes intervals not imported into this snapshot.")
    return Coverage(status="partial" if warnings else "complete_for_requested_scope", warnings=warnings)


def _events(context, dataset_id, events, services, window):
    unique = {}
    for event in events:
        if (event.dataset_id != dataset_id or event.service not in services
                or not window.contains(event.when)):
            raise RetrievalError("SOURCE_MISMATCH", "Adapter returned an out-of-scope event")
        key = (event.dataset_id, event.event_id)
        if key in unique and unique[key] != event:
            raise RetrievalError("SOURCE_MISMATCH", "Conflicting copies of one source event")
        unique[key] = event
    return sorted(unique.values(), key=event_order)


def _expand(context, dataset_id, seed, window):
    traces = {e.trace_id for e in seed if e.level in {"WARN", "ERROR"} and e.trace_id}
    siblings = context.store.trace_events(dataset_id, traces, context.allowed_services, window) if traces else []
    if any(e.trace_id not in traces for e in siblings):
        raise RetrievalError("SOURCE_MISMATCH", "Adapter returned an unrequested trace")
    return _events(context, dataset_id, [*seed, *siblings], context.allowed_services, window)


def _line(event):
    return (f"[{event.event_id}] {event.timestamp} {event.level} {event.service}: "
            f"{event.message} {json.dumps(event.fields, sort_keys=True, ensure_ascii=False)}")


def build_groups(events, service_map, scores=None):
    """Compact only exact repeated WARN/ERROR signatures within one request.

    Attempt, outcome and measurement fields are part of the signature. Distinct
    retries, traces and changing measurements therefore remain separate.
    """
    scores = scores or {}
    buckets = defaultdict(list)
    for event in sorted(events, key=event_order):
        operation = event.fields.get("event")
        change = event.service == "deploy-svc" and isinstance(operation, str) and operation in CHANGE_EVENTS
        key = ("change", event.event_id) if change else ("trace", event.trace_id or event.event_id)
        buckets[key].append(event)
    groups = []
    for (bucket, _), members in buckets.items():
        services = sorted({e.service for e in members})
        request = any(e.fields.get("payment_id") or e.fields.get("request_id") for e in members) or len(services) > 1
        kind = "change" if bucket == "change" else "request" if request else "observation"
        text_lines, repeats, seen = [], [], {}
        for event in members:
            signature = (event.service, event.level, event.message, json.dumps(event.fields, sort_keys=True))
            if kind == "request" and event.level in {"WARN", "ERROR"} and signature in seen:
                repeats[seen[signature]].event_ids.append(event.event_id)
                repeats[seen[signature]].count += 1
                continue
            if kind == "request" and event.level in {"WARN", "ERROR"}:
                seen[signature] = len(repeats)
                repeats.append(Repeat(representative_event_id=event.event_id, event_ids=[event.event_id], count=1))
            text_lines.append(_line(event))
        header = f"{kind} evidence. Services: {', '.join(services)}."
        if kind == "change":
            target = members[0].fields.get("target")
            callers = sorted(s for s, calls in service_map.items() if target in calls)
            header += f" Target: {target or 'unknown'}. Callers: {', '.join(callers) or 'unknown'}."
        repeated = [r for r in repeats if r.count > 1]
        if repeated:
            text_lines.append("Repeated errors: " + json.dumps([r.model_dump() for r in repeated]))
        text = header + "\n" + "\n".join(text_lines)
        shortened = len(text) > 6000
        if shortened:
            text = text[:5900] + "\n[Display shortened; original event IDs and records retained. Treat omitted details as unknown.]"
        ids = [e.event_id for e in members]
        gid = sha256(json.dumps([members[0].dataset_id, kind, sorted(ids)]).encode()).hexdigest()
        groups.append(EvidenceGroup(
            dataset_id=members[0].dataset_id, group_id=gid, kind=kind, services=services,
            trace_ids=sorted({e.trace_id for e in members if e.trace_id}),
            start=members[0].when, end=members[-1].when, event_ids=ids, text=text,
            successful_event_ids=[e.event_id for e in members if _successful(e)],
            text_truncated=shortened, repeats=repeated,
            retrieval_score=max((scores.get(i, 0) for i in ids), default=0),
        ))
    return sorted(groups, key=lambda g: (-g.retrieval_score, g.start, g.group_id))


def search_chunks(context, dataset_id, services, window, query, limit=15):
    info = _guard(context, dataset_id, services, window)
    return _search(context, info, services, window, query, limit)


def _search(context, info, services, window, query, limit, timings=None):
    if not query.strip() or len(query) > 8000 or not 1 <= limit <= 15:
        raise RetrievalError("INVALID_REQUEST", "Invalid query or per-service limit")
    if (info.model, info.dimensions) != ("cohere.embed-v4.0", 1536):
        raise RetrievalError("INCOMPATIBLE_EMBEDDING", "Dataset does not use supported Embed 4 document vectors")
    query = _redact_text(query)
    before = monotonic()
    vector = context.ai.embed(query, info)
    if timings is not None:
        timings["embedding"] = round(monotonic()-before, 4)
    before = monotonic()
    chunks = context.store.search(info.dataset_id, services, window, query, vector, limit)
    if timings is not None:
        timings["sql_search"] = round(monotonic()-before, 4)
    chunks = list({(c.dataset_id, c.chunk_id): c for c in chunks}.values())
    counts = defaultdict(int)
    for chunk in chunks:
        if (chunk.dataset_id != info.dataset_id or chunk.service not in services
                or chunk.parent_window.start >= window.end or chunk.parent_window.end <= window.start):
            raise RetrievalError("SOURCE_MISMATCH", "Adapter returned an out-of-scope chunk")
        counts[chunk.service] += 1
    if any(n > limit for n in counts.values()):
        raise RetrievalError("SOURCE_MISMATCH", "Adapter exceeded the per-service budget")
    before = monotonic()
    events, memberships = context.store.chunk_events(info.dataset_id, [c.chunk_id for c in chunks], services, window)
    if timings is not None:
        timings["sql_membership"] = round(monotonic()-before, 4)
    events = _events(context, info.dataset_id, events, services, window)
    by_id = {e.event_id: e for e in events}
    result = []
    for chunk in chunks:
        ids = memberships.get(chunk.chunk_id, [])
        if not ids:
            continue
        if not set(ids) <= by_id.keys():
            raise RetrievalError("SOURCE_MISMATCH", "Chunk membership cannot be resolved")
        if any(by_id[i].service != chunk.service or not chunk.parent_window.contains(by_id[i].when) for i in ids):
            raise RetrievalError("SOURCE_MISMATCH", "Chunk membership crosses its service or parent window")
        # Whole stored chunk text can cross a narrow boundary. Rebuild it only
        # from the authorized records, without fetching or exposing vectors.
        result.append(chunk.model_copy(update={"event_ids": ids, "sanitized_text": "\n".join(_line(by_id[i]) for i in ids)}))
    used = {i for chunk in result for i in chunk.event_ids}
    return ChunkSearch(chunks=result, events=[e for e in events if e.event_id in used], coverage=_coverage(info, services, window),
                       truncated=any(n == limit for n in counts.values()))


def get_chunk_events(context, dataset_id, chunk_ids, services, window):
    _guard(context, dataset_id, services, window)
    events, members = context.store.chunk_events(dataset_id, _ids(chunk_ids), services, window)
    return EventResult(events=_events(context, dataset_id, events, services, window), memberships=members)


def get_trace_events(context, dataset_id, trace_id, services, window, limit=None):
    _guard(context, dataset_id, services, window)
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", trace_id) or (limit is not None and limit < 1):
        raise RetrievalError("INVALID_REQUEST", "Invalid trace or limit")
    events = _events(context, dataset_id, context.store.trace_events(dataset_id, [trace_id], services, window), services, window)
    return EventResult(events=events if limit is None else events[:limit], truncated=limit is not None and len(events) > limit)


def _ids(values):
    if not isinstance(values, (list, tuple, set, frozenset)) or any(not isinstance(i, str) or not 1 <= len(i) <= 256 for i in values):
        raise RetrievalError("INVALID_REQUEST", "Invalid evidence identifiers")
    return list(dict.fromkeys(values))


def resolve_events(context, dataset_id, event_ids):
    _guard(context, dataset_id, context.allowed_services, context.permitted_window)
    ids = _ids(event_ids)
    events = _events(context, dataset_id, context.store.events(dataset_id, ids, context.allowed_services,
                     context.permitted_window), context.allowed_services, context.permitted_window)
    return EventResult(events=events, unresolved_ids=sorted(set(ids) - {e.event_id for e in events}))


def _score(assessment, groups, events, affected_services):
    by_group = {g.group_id: g for g in groups}
    by_id = {e.event_id: e for e in events}
    allowed_ids = {i for g in groups for i in g.event_ids}
    leads = []
    for candidate in assessment.candidates:
        if candidate.group_id not in by_group:
            raise RetrievalError("INVALID_ASSESSMENT", "Assessment references an unknown evidence group")
        grade_ids = [i for grade in candidate.signals for i in grade[1].event_ids]
        cited = set(candidate.supporting_event_ids + candidate.impact_event_ids + candidate.counter_event_ids + grade_ids)
        if not cited <= allowed_ids or not cited <= by_id.keys():
            raise RetrievalError("INVALID_ASSESSMENT", "Assessment cites unresolved evidence")
        for _, grade in candidate.signals:
            if grade.level in {"partial", "strong"} and not grade.event_ids:
                raise RetrievalError("INVALID_ASSESSMENT", "Positive signal grades require source citations")
        positive = {"partial", "strong"}
        # A concrete mechanism, an affected-service match and corroboration are
        # required. A high relevance score alone can never make a lead credible.
        credible = (all(getattr(candidate.signals, k).level in positive for k in
                        ("specificity", "affected_match", "corroboration"))
                    and bool(candidate.supporting_event_ids) and bool(candidate.impact_event_ids)
                    and any(by_id[i].level in {"WARN", "ERROR"} and not _successful(by_id[i]) for i in candidate.impact_event_ids)
                    and any(by_id[i].service in affected_services for i in cited)
                    and bool(set(candidate.supporting_event_ids) - set(candidate.impact_event_ids)))
        group = by_group[candidate.group_id]
        if group.kind != "change" and not any(by_id[i].level in {"WARN", "ERROR"} and not _successful(by_id[i]) for i in group.event_ids):
            credible = False
        if not set(candidate.supporting_event_ids) & set(group.event_ids):
            credible = False
        if group.kind == "change" and candidate.impact_event_ids and group.start > min(by_id[i].when for i in candidate.impact_event_ids):
            credible = False
        if not credible:
            continue
        breakdown = {name: maximum * FACTORS[getattr(candidate.signals, name).level] for name, maximum in WEIGHTS.items()}
        relevance = group.rerank_score or 0
        breakdown["oci_relevance"] = 10 * relevance
        unknowns = list(candidate.unknowns)
        unknowns.extend(f"{name}: {grade.reason}" for name, grade in candidate.signals if grade.level == "unknown")
        leads.append(InvestigationLead(**candidate.model_dump(exclude={"unknowns"}),
                     unknowns=list(dict.fromkeys(unknowns)), score=round(sum(breakdown.values()), 4),
                     score_breakdown=breakdown, rerank_score=relevance))
    return sorted(leads, key=lambda lead: (-lead.score, lead.group_id))


def _select_groups(lead, groups):
    by_group = {g.group_id: g for g in groups}
    ordered = sorted(groups, key=lambda g: (-(g.rerank_score or 0), g.group_id))
    if lead is None:
        return ordered[:12]
    selected = [by_group[lead.group_id]]
    needed = set(lead.supporting_event_ids + lead.impact_event_ids + lead.counter_event_ids)
    needed.update(i for _, grade in lead.signals for i in grade.event_ids)
    covered = set(selected[0].event_ids)
    while needed - covered:
        best = max((g for g in ordered if g not in selected),
                   key=lambda g: (len((needed-covered) & set(g.event_ids)), g.rerank_score or 0), default=None)
        if best is None or not (needed-covered) & set(best.event_ids) or len(selected) == 12:
            return None
        selected.append(best)
        covered.update(best.event_ids)
    selected.extend(g for g in ordered if g not in selected and not set(g.event_ids) <= covered)
    return selected[:12]


def retrieve_evidence(context: RetrievalContext, request: RetrievalRequest, prior_evidence: EvidenceSelection | None = None,
                      *, progress: Callable[[str, str], None] | None = None):
    request = RetrievalRequest.model_validate(request)
    # The returned selection can enter graph checkpoints. Sanitize its request
    # too, rather than protecting only the outgoing model calls.
    request = request.model_copy(update={"question": _redact_text(request.question),
                                         "search_query": _redact_text(request.search_query)})
    started = monotonic()
    timings = {}

    def stage(name, call):
        if monotonic() - started >= context.deadline_seconds:
            raise RetrievalError("DEADLINE_EXCEEDED", "Evidence retrieval exceeded its deadline")
        before = monotonic()
        result = call()
        timings[name] = round(monotonic() - before, 4)
        if monotonic() - started > context.deadline_seconds:
            raise RetrievalError("DEADLINE_EXCEEDED", "Evidence retrieval exceeded its deadline")
        return result

    info = stage("scope", lambda: _guard(context, request.dataset_id, request.services, request.window))
    if not set(request.affected_services) <= context.allowed_services:
        raise RetrievalError("ACCESS_DENIED", "Affected services are unavailable")
    if progress:
        progress("Evidence Retriever", f"Searching logs from {len(request.services)} services in the approved window.")
    search = stage("search", lambda: _search(context, info, request.services, request.window, request.search_query, 15, timings))
    seeds = search.events
    if progress:
        progress("Log search", f"Found {len(seeds)} records in {len(search.chunks)} log windows (up to 15 per service).")
    events = stage("trace_expansion", lambda: _expand(context, request.dataset_id, seeds, request.window))
    scores = {}
    for chunk in search.chunks:
        for eid in chunk.event_ids:
            scores[eid] = max(scores.get(eid, 0), chunk.retrieval_score)
    groups = stage("grouping", lambda: build_groups(events, context.service_map, scores))
    if progress and groups:
        progress("Evidence grouping", f"Organized {len(events)} distinct records into {len(groups)} groups.")
    ranks = stage("reranking", lambda: context.ai.rerank(_redact_text(request.question), groups, min(30, len(groups)))) if groups else []
    shortlist, indices = [], set()
    for index, score in ranks:
        if type(index) is not int or index in indices or not 0 <= index < len(groups) or not 0 <= score <= 1:
            raise RetrievalError("INVALID_RERANK", "Reranker returned invalid document indices or scores")
        indices.add(index)
        shortlist.append(groups[index].model_copy(update={"rerank_score": score}))
    if len(shortlist) != min(30, len(groups)):
        raise RetrievalError("INVALID_RERANK", "Reranker returned an incomplete shortlist")
    if progress and shortlist:
        progress("Reranking", f"Ranked {len(groups)} groups by relevance and kept {len(shortlist)} for review.")
    prior_groups = []
    if prior_evidence is not None:
        prior = EvidenceSelection.model_validate(prior_evidence)
        if prior.request.dataset_id != request.dataset_id:
            raise RetrievalError("INVALID_SCOPE", "Prior evidence belongs to a different dataset")
        ids = _ids([i for g in prior.groups for i in g.event_ids])
        previous = stage("prior_resolution", lambda: context.store.events(request.dataset_id, ids, context.allowed_services, request.window))
        previous = _events(context, request.dataset_id, previous, context.allowed_services, request.window)
        if {e.event_id for e in previous} != set(ids):
            raise RetrievalError("INVALID_SCOPE", "Prior evidence is unresolved or outside the active scope")
        previous = _expand(context, request.dataset_id, previous, request.window)
        prior_groups = build_groups(previous, context.service_map)
        def prior_key(group):
            return (group.kind, tuple(group.event_ids) if group.kind == "change" or not group.trace_ids else tuple(group.trace_ids))
        old_scores = {prior_key(g): g.rerank_score for g in prior.groups}
        prior_groups = [g.model_copy(update={"rerank_score": old_scores.get(prior_key(g))}) for g in prior_groups]
        events = _events(context, request.dataset_id, [*events, *previous], context.allowed_services, request.window)
    considered = {g.group_id: g for g in prior_groups}
    considered.update({g.group_id: g for g in shortlist})
    coverage = _coverage(info, context.allowed_services, request.window)
    assessed = stage("assessment", lambda: context.ai.assess(request, shortlist, prior_groups, coverage, context.allowed_services)) if considered else Assessment(unknowns=["No matching evidence was retrieved."])
    assessment = Assessment.model_validate(assessed)
    if assessment.follow_up and not set(assessment.follow_up.services) <= context.allowed_services:
        raise RetrievalError("INVALID_ASSESSMENT", "Suggested follow-up exceeds authorized services")
    leads = _score(assessment, list(considered.values()), events, request.affected_services)
    lead, selected = None, None
    for candidate in leads:
        selected = _select_groups(candidate, list(considered.values()))
        if selected is not None:
            lead = candidate
            break
    if selected is None:
        selected = _select_groups(None, shortlist)
    unknowns = list(assessment.unknowns) + coverage.warnings
    follow_up = assessment.follow_up
    sampled = search.truncated or len(groups) > len(shortlist)
    if sampled:
        unknowns.append("Retrieval is a capped sample; unselected records can contain additional causes or counter-evidence.")
    # This is only a search suggestion, never a reserved assessment slot or an
    # implicit new search. It lets the Commander recover omitted causal context.
    related = set(request.affected_services)
    pending = list(related)
    while pending:
        for service in context.service_map.get(pending.pop(), []):
            if service not in related:
                related.add(service)
                pending.append(service)
    by_event = {e.event_id:e for e in events}
    omitted_change = any(g.kind == "change" and any(by_event[i].fields.get("target") in related
                         for i in g.event_ids if isinstance(by_event[i].fields.get("target"), str)) for g in groups)
    if (omitted_change and not any(g.kind == "change" for g in considered.values())
            and "deploy-svc" in context.allowed_services):
        unknowns.append("Relevant changes fell outside the combined rerank shortlist; their causal role is unknown.")
        follow_up = FollowUp(
            search_query="Deployment and configuration changes affecting " + ", ".join(sorted(related)) + " before the observed failures",
            services=["deploy-svc"], reason="Inspect change evidence omitted by the combined top-30 relevance shortlist.",
        )
    if lead is None:
        unknowns.append("No credible investigation lead connects a specific mechanism to observed impact.")
    elif lead.unknowns:
        unknowns.extend(lead.unknowns)
    if any(g.text_truncated for g in considered.values()):
        unknowns.append("Some compact group text was shortened; original events remain available.")
    timings["total"] = round(monotonic() - started, 4)
    return EvidenceSelection(
        request=request, groups=selected, lead=lead, coverage=coverage,
        unknowns=list(dict.fromkeys(unknowns)), follow_up=follow_up, timings=timings,
        candidates_count=len(search.chunks), groups_count=len(groups), shortlist=shortlist,
        search_order=[g.group_id for g in groups], candidate_chunk_ids=[c.chunk_id for c in search.chunks],
        truncated=sampled,
    )


def build_timeline(context: RetrievalContext, selection: EvidenceSelection):
    selection = EvidenceSelection.model_validate(selection)
    request = selection.request
    info = _guard(context, request.dataset_id, context.allowed_services, request.window)
    started = monotonic()
    if any(g.dataset_id != request.dataset_id for g in selection.groups):
        raise RetrievalError("INVALID_SCOPE", "Selected groups belong to a different dataset")
    ids = _ids([i for group in selection.groups for i in group.event_ids])
    events = context.store.timeline(request.dataset_id, ids, context.allowed_services, request.window)
    events = _events(context, request.dataset_id, events, context.allowed_services, request.window)
    seed = [e for e in events if e.event_id in set(ids)]
    if {e.event_id for e in seed} != set(ids):
        raise RetrievalError("UNRESOLVED_EVIDENCE", "Selected events cannot be resolved in the active scope")
    traces = {e.trace_id for e in seed if e.trace_id and e.level in {"WARN", "ERROR"}}
    if any(e.event_id not in set(ids) and e.trace_id not in traces for e in events):
        raise RetrievalError("SOURCE_MISMATCH", "Timeline contains an unrelated source event")
    if monotonic()-started > context.deadline_seconds:
        raise RetrievalError("DEADLINE_EXCEEDED", "Timeline building exceeded its deadline")
    return TimelineResult(events=events, coverage=_coverage(info, context.allowed_services, request.window),
                          timings={"total": round(monotonic()-started, 4)})
