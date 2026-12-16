"""Opt-in INC-001 adapter for the team's Oracle and OCI retrieval assessment."""
from __future__ import annotations

import re

from RAG.retrieval import (
    RetrievalError, RetrievalRequest, build_timeline, create_runtime, get_trace_events,
    resolve_events, retrieve_evidence,
)
from Application.investigation_evidence import (
    CITATION, DAY, FOLLOWUP, ROOM_SERVICES, TRACE, TRACE_ID, WINDOW, _scope_problem,
)
from syntheticDataGenerator.payloom.json_logs import _redact_text

TEAM_PROFILE = "team-gemini"
MODEL_LABEL = "OCI · Gemini 2.5 Flash"
REGION = "us-ashburn-1"


def _reply(answer, timeline=None, **extra):
    result = dict(answer=answer, timeline=timeline or [], model_label=None, model_ms=None,
                  hypotheses=[], unknowns=[], coverage=None, timings={})
    result.update(extra)
    return result


def _timeline_rows(events):
    return [dict(id=f"E{i}", event_id=e.event_id, dataset_id=e.dataset_id, service=e.service,
                 timestamp=e.timestamp, level=e.level, message=e.message, trace_id=e.trace_id,
                 fields=e.fields.copy(), source=e.source_ref.object_key, line=e.source_ref.line_number,
                 relation="observation") for i, e in enumerate(events, 1)]


def _narrative(value):
    # Only our mappings from immutable source IDs may introduce clickable citations.
    return re.sub(r"\[(E[0-9]+)\]", r"(\1)", _redact_text(value), flags=re.I)


class TeamRetrieval:
    label = "Oracle READY dataset · OCI retrieval and assessment"
    services = sorted(ROOM_SERVICES)

    def __init__(self, runtime, dataset_id):
        if not re.fullmatch(r"[0-9a-f]{64}", dataset_id or ""):
            raise ValueError("Configure a server-side READY dataset ID")
        if runtime.ai.region != REGION:
            raise ValueError("INC-001 retrieval requires an Ashburn runtime")
        info = runtime.store.dataset(dataset_id)
        if (info.dataset_id != dataset_id or info.region != REGION or not info.window
                or info.window.start > WINDOW.start or info.window.end < WINDOW.end
                or not ROOM_SERVICES.issubset(info.services)):
            raise ValueError("The configured READY dataset does not cover the INC-001 room")
        self.runtime = runtime
        self.dataset_id = dataset_id

    @classmethod
    def from_settings(cls, settings, runtime_factory=create_runtime):
        dataset_id = settings.get("PAYLOOM_TEAM_DATASET_ID", "")
        if not re.fullmatch(r"[0-9a-f]{64}", dataset_id):
            raise ValueError("Set PAYLOOM_TEAM_DATASET_ID to enable team retrieval")
        runtime = runtime_factory(settings.get("PAYLOOM_ENV_FILE"))
        try:
            return cls(runtime, dataset_id)
        except Exception:
            runtime.close()
            raise

    def close(self):
        self.runtime.close()

    def _context(self):
        return self.runtime.context(principal_id="local-inc001", allowed_datasets=[self.dataset_id],
                                    allowed_services=self.services, permitted_window=WINDOW,
                                    max_window_minutes=30)

    def _reference(self, context, question, prior_events):
        labels = {label.upper() for label in CITATION.findall(question)}
        trace = TRACE.search(question)
        explicit_ids = set(s.lower() for s in TRACE_ID.findall(question))
        previous = {r["id"]: r["event_id"] for r in prior_events or ()
                    if r.get("dataset_id") == self.dataset_id and isinstance(r.get("event_id"), str)
                    and isinstance(r.get("id"), str) and CITATION.fullmatch(r["id"])}
        if (len(explicit_ids) > 1 or (labels and explicit_ids) or labels - previous.keys()):
            return _reply("Choose one trace ID or a citation from the previous answer in this room.")
        if trace and not labels and not FOLLOWUP.search(question):
            suffix = question[trace.end():].strip(" :=`").split()
            if suffix:
                candidate = suffix[0].strip(".,?!`").lower()
                if not explicit_ids:
                    if not re.fullmatch(r"[a-z0-9_-]{1,128}", candidate):
                        return _reply("Provide a complete trace ID.")
                    explicit_ids.add(candidate)
                elif candidate not in explicit_ids and re.search(r"[0-9_-]", candidate):
                    return _reply("Provide one complete trace ID.")
        if explicit_ids:
            events = get_trace_events(context, self.dataset_id, explicit_ids.pop(), self.services, WINDOW).events
        else:
            ids = {previous[label] for label in labels} if labels else set(previous.values())
            if not ids or (not trace and not labels and len(ids) != 1):
                return _reply("Which event do you mean? Use a citation such as E1 from the previous answer.")
            originals = resolve_events(context, self.dataset_id, ids)
            if originals.unresolved_ids:
                return _reply("That citation could not be resolved in this room.")
            events = originals.events
            if trace:
                traces = {e.trace_id for e in events}
                if len(traces) != 1 or None in traces:
                    return _reply("Specify one trace ID or one event citation from the previous answer.")
                events = get_trace_events(context, self.dataset_id, traces.pop(), self.services, WINDOW).events
        rows = _timeline_rows(events)
        if not rows:
            return _reply("No matching trace was found in the INC-001 service and time window.")
        refs = " ".join(f"[{r['id']}]" for r in rows)
        return _reply("Matching original records " + refs, rows)

    def assess(self, question, emit, prior_events=None):
        if not isinstance(question, str) or not question.strip() or len(question) > 2000:
            return _reply("Provide an incident question of 1–2,000 characters.")
        reference = any(p.search(question) for p in (CITATION, TRACE_ID, TRACE, FOLLOWUP))
        problem = _scope_problem(question, reference=reference)
        if problem:
            emit("Incident Commander", problem)
            return _reply(problem)
        context = self._context()
        emit("Incident Commander", f"Scoped the request to six services on {DAY}, 01:45–02:15 IST.")
        if reference:
            result = self._reference(context, question, prior_events)
            emit("Evidence Retriever", f"Resolved {len(result['timeline'])} original records.")
            return result
        request = RetrievalRequest(dataset_id=self.dataset_id, question=question, search_query=question,
                                   affected_services=["payments-svc"], services=self.services, window=WINDOW)
        emit("Evidence Retriever", "Searching the READY Oracle dataset through the team retrieval pipeline.")
        selection = retrieve_evidence(context, request)
        timeline = build_timeline(context, selection)
        originals = resolve_events(context, self.dataset_id, [e.event_id for e in timeline.events])
        if originals.unresolved_ids or originals.events != timeline.events:
            raise RetrievalError("SOURCE_MISMATCH", "Timeline citations did not resolve to the original records")
        rows = _timeline_rows(originals.events)
        references = {r["event_id"]: r["id"] for r in rows}
        emit("Timeline Builder", f"Resolved {len(rows)} cited original records in chronological order.")
        hypotheses = []
        answer = "The selected evidence does not establish an incident hypothesis."
        if lead := selection.lead:
            group_ids = dict(support=lead.supporting_event_ids, impact=lead.impact_event_ids,
                             counter=lead.counter_event_ids)
            required = {i for group in group_ids.values() for i in group}
            required.update(i for _, signal in lead.signals for i in signal.event_ids)
            if not lead.supporting_event_ids or not required <= references.keys():
                raise RetrievalError("SOURCE_MISMATCH", "A hypothesis cites evidence outside this timeline")
            refs = {k: list(dict.fromkeys(references[i] for i in group)) for k, group in group_ids.items()}
            summary = _narrative(lead.summary)
            hypotheses.append(dict(summary=summary, **refs))
            cited = " ".join(f"[{ref}]" for ref in dict.fromkeys(refs["support"] + refs["impact"]))
            answer = f"Investigation hypothesis: {summary} {cited}"
            if refs["counter"]:
                answer += " Counter-evidence: " + " ".join(f"[{ref}]" for ref in refs["counter"])
        milliseconds = (round(1000 * selection.timings["assessment"], 3)
                        if "assessment" in selection.timings else None)
        if milliseconds is not None:
            emit("Evidence assessment", f"Gemini assessment stage completed in {milliseconds:.0f} ms.")
        return _reply(answer, rows, model_label=MODEL_LABEL if milliseconds is not None else None,
                      model_ms=milliseconds, hypotheses=hypotheses,
                      unknowns=[_narrative(s) for s in selection.unknowns],
                      coverage=selection.coverage.model_dump(), timings=dict(selection.timings))
