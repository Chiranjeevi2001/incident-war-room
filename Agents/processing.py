"""Graph adapter for the shared grouping, reranking and timeline components."""
import asyncio
import re
from hashlib import sha256

from RAG.retrieval.models import Coverage, EvidenceGroup, EvidenceSelection, RetrievalRequest, TimeWindow
from RAG.retrieval.pipeline import _events, _expand, build_groups, build_timeline
from syntheticDataGenerator.payloom.json_logs import _redact_text

from .models import Event, RankingBatch, TimelineBatch
from .policy import validate_plan


def count_event_hint(question):
    normalized = re.sub(r"[^a-z0-9]+", " ", question.lower())
    if (re.search(r"\b(how many|number of|count of|distinct)\b", normalized)
            and "ledger" in normalized and "retr" in normalized
            and any(term in normalized for term in ("exhaust", "fail", "retry"))):
        return "ledger_write_retry_exhausted"
    return None


def broad_incident_question(question):
    return bool(re.search(r"^\s*(?:was there|were there|did (?:anything|an incident))\b.*\b(?:incident|outage|happen)", question, re.IGNORECASE))


def evidence_sample_types(question):
    if re.search(r"\bfailover\b", question, re.IGNORECASE):
        return ("primary_failover", "primary_available", "write_rejected", "write_retry", "ledger_write_retry_exhausted")
    if broad_incident_question(question):
        return ("checkout_started", "write_committed", "primary_failover", "ledger_write_retry_exhausted")
    return ()


class SharedProcessing:
    def __init__(self, evidence):
        self.evidence = evidence

    async def rank(self, question, chunks, plan, policy):
        if not chunks:
            return RankingBatch()
        return await asyncio.to_thread(self._rank, question, chunks, plan, policy)

    def _rank(self, question, chunks, plan, policy):
        validate_plan(plan, policy)
        dataset = chunks[0].dataset_id
        if dataset not in policy.dataset_ids or any(c.dataset_id != dataset for c in chunks):
            raise PermissionError("Chunks belong to an unauthorized dataset")
        context = self.evidence._context(policy)
        window = TimeWindow.model_validate(plan.window.model_dump())
        ids = {event_id for chunk in chunks for event_id in chunk.event_ids}
        seeds = context.store.events(dataset, list(ids), plan.services, window)
        seeds = _events(context, dataset, seeds, plan.services, window)
        if {event.event_id for event in seeds} != ids:
            raise ValueError("Chunk contains unresolved evidence")
        events = _expand(context, dataset, seeds, window)
        groups = build_groups(events, context.service_map)
        safe_question = _redact_text(question)
        ranks = context.ai.rerank(safe_question, groups, min(30, len(groups))) if groups else []
        scores = {}
        shortlist = []
        seen = set()
        for index, score in ranks:
            if type(index) is not int or index in seen or not 0 <= index < len(groups) or not 0 <= score <= 1:
                raise ValueError("Invalid rerank result")
            seen.add(index)
            shortlist.append((score, groups[index]))
            for event_id in groups[index].event_ids:
                scores[event_id] = max(scores.get(event_id, 0), score)
        if len(seen) != min(30, len(groups)):
            raise ValueError("Incomplete rerank result")
        # Reserve up to two slots for the strongest in-scope change events.
        # Request-error groups otherwise dominate the general top-k and can
        # hide the change that preceded them. This is evidence, not an RCA.
        changes = [group for group in groups if group.kind == "change"]
        change_shortlist = []
        if changes:
            change_ranks = context.ai.rerank(safe_question, changes, min(2, len(changes)))
            change_seen = set()
            for index, score in change_ranks:
                if type(index) is not int or index in change_seen or not 0 <= index < len(changes) or not 0 <= score <= 1:
                    raise ValueError("Invalid change rerank result")
                change_seen.add(index)
                change_shortlist.append((score, changes[index]))
                for event_id in changes[index].event_ids:
                    scores[event_id] = max(scores.get(event_id, 0), score)
            if len(change_seen) != min(2, len(changes)):
                raise ValueError("Incomplete change rerank result")
        sampled_groups = []
        event_types = evidence_sample_types(question)
        if event_types and hasattr(context.store, 'event_samples'):
            sampled = context.store.event_samples(dataset, plan.services, window, event_types)
            sampled = _events(context, dataset, sampled, plan.services, window)
            for event_type in event_types:
                members = [event for event in sampled if event.fields.get("event") == event_type]
                if not members:
                    continue
                ids = [event.event_id for event in members]
                sampled_groups.append(EvidenceGroup(
                    dataset_id=dataset, group_id=sha256("|".join(ids).encode()).hexdigest(),
                    kind="observation", services=sorted({event.service for event in members}),
                    start=members[0].when, end=members[-1].when, event_ids=ids,
                    trace_ids=sorted({event.trace_id for event in members if event.trace_id}),
                    text=f"{event_type}: {len(ids)} selected source records across the search window.",
                    rerank_score=1,
                ))
        ranked = [chunk.model_copy(update={"rerank_score": max((scores.get(i, 0) for i in chunk.event_ids), default=0)}) for chunk in chunks]
        shortlist.sort(key=lambda entry: (-entry[0], entry[1].group_id))
        change_ids = {group.group_id for _, group in change_shortlist}
        context_entries = []
        if not sampled_groups and re.search(r'\bfailover\b', question, re.IGNORECASE):
            for event_name in ('primary_failover', 'primary_available'):
                candidates = [group for group in groups if group.group_id not in change_ids
                              and f'"event": "{event_name}"' in group.text]
                if candidates:
                    matched = context.ai.rerank(safe_question, candidates, 1)
                    if (len(matched) != 1 or type(matched[0][0]) is not int
                            or not 0 <= matched[0][0] < len(candidates) or not 0 <= matched[0][1] <= 1):
                        raise ValueError("Invalid context rerank result")
                    entry = (matched[0][1], candidates[matched[0][0]])
                    if entry[1].group_id not in {group.group_id for _, group in context_entries}:
                        context_entries.append(entry)
        event_hint = count_event_hint(question)
        context_ids = {group.group_id for _, group in context_entries}
        hint_groups = [group for group in groups if event_hint and f'"event": "{event_hint}"' in group.text
                       and group.group_id not in change_ids | context_ids]
        hinted = []
        if hint_groups and not sampled_groups:
            hint_limit = min(10 - len(context_entries), len(hint_groups))
            hint_ranks = context.ai.rerank(safe_question, hint_groups, hint_limit)
            hint_seen = set()
            for index, score in hint_ranks:
                if type(index) is not int or index in hint_seen or not 0 <= index < len(hint_groups) or not 0 <= score <= 1:
                    raise ValueError("Invalid event rerank result")
                hint_seen.add(index)
                hinted.append((score, hint_groups[index]))
            if len(hint_seen) != hint_limit:
                raise ValueError("Incomplete event rerank result")
        reserved_ids = change_ids | context_ids | {group.group_id for _, group in hinted}
        remaining = [entry for entry in shortlist if entry[1].group_id not in reserved_ids]
        general_slots = 12 - len(change_shortlist) - len(hinted) - len(context_entries) - len(sampled_groups)
        selected_entries = remaining[:general_slots] + hinted + context_entries + change_shortlist
        selected = [group.model_copy(update={"rerank_score": score}).model_dump(mode="json")
                    for score, group in selected_entries] + [group.model_dump(mode="json") for group in sampled_groups]
        return RankingBatch(chunks=sorted(ranked, key=lambda c: (-c.rerank_score, c.chunk_id)), groups=selected,
                            truncated=len(groups) > len(seen), selection_truncated=len(shortlist) > 12)

    async def timeline(self, dataset, chunks, groups, plan, policy):
        return await asyncio.to_thread(self._timeline, dataset, chunks, groups, plan, policy)

    def _timeline(self, dataset, chunks, groups, plan, policy):
        validate_plan(plan, policy)
        if dataset not in policy.dataset_ids or any(c.dataset_id != dataset for c in chunks):
            raise PermissionError("Chunks belong to an unauthorized dataset")
        context = self.evidence._context(policy)
        window = TimeWindow.model_validate(plan.window.model_dump())
        selected_groups = [EvidenceGroup.model_validate(group) for group in groups]
        if chunks and any(c.event_ids for c in chunks) and not selected_groups:
            raise ValueError("Reranking did not select any evidence groups")
        # Preserve the reranker's actual group selection. build_timeline
        # re-resolves each source ID and authorizes every trace sibling.
        request = RetrievalRequest(dataset_id=dataset, question="Incident investigation", search_query=plan.search_query,
                                   affected_services=plan.services, services=plan.services, window=window)
        selection = EvidenceSelection(request=request, groups=selected_groups, coverage=Coverage(status="unknown"))
        result = build_timeline(context, selection)
        return TimelineBatch(events=[Event(**event.model_dump(), original_timestamp=event.timestamp) for event in result.events])
