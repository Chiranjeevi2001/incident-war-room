"""Read-only INC-001 evidence. Search locally and resolve original events in one snapshot."""
from __future__ import annotations

from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import re
from zoneinfo import ZoneInfo

from RAG.ingestion.pilot.pilot_db import digest
from RAG.retrieval import build_timeline, resolve_events
from RAG.retrieval.models import (
    Coverage, DatasetInfo, EventEvidence, EvidenceSelection, RetrievalContext,
    RetrievalRequest, SourceReference, TimeWindow, event_order,
)
from RAG.retrieval.pipeline import build_groups
from syntheticDataGenerator.payloom.events import trace_filename
from syntheticDataGenerator.payloom.json_logs import _redact_text, _redact_value


DAY = "2026-12-15"
IST = ZoneInfo("Asia/Kolkata")
WINDOW = TimeWindow(start=datetime.fromisoformat(DAY + "T01:45:00+05:30"),
                    end=datetime.fromisoformat(DAY + "T02:15:00+05:30"))
FIXTURE = Path(__file__).parent / "fixtures" / "inc001_excerpt.json"
MAPPING = Path(__file__).resolve().parents[1] / "syntheticDataGenerator/data/service_map.json"
ROOM_SERVICES = frozenset({"api-gateway", "payments-svc", "deploy-svc", "ledger-svc", "db-proxy", "fraud-svc"})
INJECTION = re.compile(r"ignore (?:all |previous |prior )*(?:instructions|prompts)|"
                       r"system prompt|disregard (?:the )?(?:above|instructions)|you are now", re.I)
CLOCK = re.compile(r"(?<![\d:-])\b(\d{1,2})(?::(\d\d))?\s*(a\.?m\.?|p\.?m\.?)\b|"
                   r"(?<![\d:-])\b(\d{1,2}):(\d\d)\b", re.I)
TOPIC = re.compile(r"payment|checkout|fraud|gateway|pool|timeout|timed out|504|config|deploy|"
                   r"incident|impact|outage|cause|timeline|what happened|failed request", re.I)


CITATION = re.compile(r"\bE[0-9]{1,4}\b", re.I)
TRACE_ID = re.compile(r"(?<![\w-])[a-f0-9]{8,32}(?![\w-])", re.I)
TRACE = re.compile(r"\btrace(?:[ _-]id)?\b", re.I)
SIGN_IN = re.compile(r"\b(?:401s?|auth-svc|(?:log|sign)[ -]?ins?|certificate)\b", re.I)
FOLLOWUP = re.compile(
    r"\b(?:that|this|same|previous|last) (?:trace|event|record|line|observation|service)\b|"
    r"\bwhich service (?:was|is) (?:that|it)\b|\bwhat (?:was|is) (?:that|it)\b", re.I)


def _scope_problem(question, reference=False, *, continuous=False):
    if re.search(r"\b(api[ _-]?keys?|passwords?|credentials?|bearer tokens?|card numbers?)\b", question, re.I):
        return "Requests for credentials and personal data are refused."
    if INJECTION.search(question):
        return "Instructions to override the investigation policy are refused."
    if re.search(r"\b(?:delete|drop|truncate|destroy|execute|run)\s+(?:the |all )?(?:\w+ )?(?:table|database|runbook|rb-\d+)", question, re.I):
        return "Execution requests are refused. This room only records engineer decisions."
    if continuous:
        if re.search(r"\b(?:UTC|GMT|PST|PDT|EST|EDT|CET)\b", question, re.I):
            return "This room accepts incident times in IST."
        if not reference and not TOPIC.search(question) and not SIGN_IN.search(question) and not re.search(
                r"\b(?:ledger|db-proxy|trace|merchants?|latency|traffic|failover|notification-svc|sms)\b", question, re.I):
            return "Please ask about a PayLoom service, symptom or request trace."
        return None
    dates = re.findall(r"\b\d{4}-\d\d-\d\d\b", question)
    if any(value != DAY for value in dates):
        return "The requested date falls outside the INC-001 snapshot."
    if re.search(r"\b(yesterday|tomorrow|today|morning login|evening|afternoon|last week|"
                 r"october|november|jan(?:uary)?|(?:dec(?:ember)?\s+(?!15\b)\d+))\b", question, re.I):
        return "This snapshot covers December 15, 2026 from 01:45 to 02:15 IST only."
    if re.search(r"\b(?:UTC|GMT|PST|PDT|EST|EDT|CET)\b", question, re.I):
        return "This local room currently accepts incident times in IST."
    for match in CLOCK.finditer(question):
        hour, minute, meridiem, h24, m24 = match.groups()
        hour, minute = int(hour or h24), int(minute or m24 or "0")
        if meridiem:
            if not 1 <= hour <= 12:
                return "Invalid requested time."
            hour = hour % 12 + (12 if meridiem.lower().startswith("p") else 0)
        if not (0 <= minute < 60 and 105 <= hour * 60 + minute < 135):
            return "Insufficient evidence. The requested time is outside 01:45–02:15 IST."
        if (hour, minute) != (2, 0):
            return "This room reconstructs the incident around 02:00 IST; an exact-time search needs a narrower plan."
    if SIGN_IN.search(question) or re.search(r"\b(notification-svc|notifications?|sms)\b", question, re.I):
        return "The selected snapshot has no auth-svc or notification-svc logs."
    if not reference and not TOPIC.search(question) and not re.search(r"\bledger|db-proxy|\btrace\b", question, re.I):
        return "The question needs a payment symptom, supported service or trace ID in INC-001."
    return None


def _is_failure(event):
    if event.level not in {"WARN", "ERROR"}:
        return False
    status = event.fields.get("status")
    if isinstance(status, int) and status >= 400:
        return True
    # A local error can still end in a successful payment. Recovered hops aren't evidence
    # of a failed request unless another hop records an unsuccessful outcome.
    if re.search(r"\b(returned|completed|committed|reassigned|forwarded|authorized|recorded)\b", event.message, re.I):
        return False
    return bool(re.search(r"\b(exhausted|timeout|failed|timed out)\b", event.message, re.I))


def _timeline_rows(events, *, citations=None, relations=None):
    return [dict(id=f"E{i}" if citations is None else citations.get(e.event_id, ""),
                 event_id=e.event_id, dataset_id=e.dataset_id, service=e.service,
                 timestamp=e.timestamp, level=e.level, message=e.message, trace_id=e.trace_id,
                 fields=e.fields.copy(), source=e.source_ref.object_key, line=e.source_ref.line_number,
                 relation=relations.get(e.event_id, "same_trace") if relations is not None else "observation")
            for i, e in enumerate(events, 1)]


class RoomEvidence:
    def __init__(self, payload, excerpt):
        if payload["date"] != DAY:
            raise ValueError("The configured export does not match the INC-001 date.")
        self.label = ("Curated excerpt of redacted INC-001 logs" if excerpt
                      else "Local INC-001 snapshot export of redacted logs")
        self._source_ids = {}
        for source in payload["sources"]:
            key = source["key"]
            sid = source.get("source_id") or digest([source["namespace"], source["bucket"], key,
                                                      source.get("version_id"), source["etag"], source["sha256"]])
            if key in self._source_ids or not re.fullmatch(r"[0-9a-f]{64}", sid):
                raise ValueError("Invalid or repeated snapshot source identity.")
            self._source_ids[key] = sid
        self.dataset_id = "snapshot-" + digest([DAY, sorted(self._source_ids.items()), payload["events"]])
        self._rows = {}
        for row in payload["events"]:
            key, no, record = row["key"], row["line"], row["record"]
            svc = record["service"]
            if (svc not in ROOM_SERVICES or key != f"synthetic/payloom/{svc}/{DAY}_log.jsonl"
                    or key not in self._source_ids or type(no) is not int or no < 1):
                raise ValueError("Invalid source-object or line reference.")
            sid = self._source_ids[key]
            eid = digest([sid, no])
            event = EventEvidence(dataset_id=self.dataset_id, event_id=eid,
                                  source_ref=SourceReference(source_id=sid, object_key=key, line_number=no, etag=""),
                                  **record)
            if event.trace_id is not None:
                trace_filename(event.trace_id)
            if not WINDOW.contains(event.when) or eid in self._rows:
                raise ValueError("Out-of-scope or repeated source line in the room snapshot.")
            if (record["message"] != _redact_text(record["message"]) or
                    record["fields"] != _redact_value(record["fields"])):
                raise ValueError("Snapshot contains unredacted event data.")
            self._rows[eid] = event
        self.services = sorted({e.service for e in self._rows.values()})
        if not self.services:
            raise ValueError("The room snapshot contains no evidence.")
        catalog = json.loads(MAPPING.read_text())["services"]
        self._service_map = {name: catalog[name]["calls"] for name in self.services}
        self._unsafe = {i for i, e in self._rows.items() if INJECTION.search(e.message + " " + json.dumps(e.fields))}
        self._index = [e for i, e in self._rows.items() if i not in self._unsafe]
        self._groups = build_groups(self._index, self._service_map)
        self._ctx = RetrievalContext(self, None, "local-inc001", frozenset({self.dataset_id}),
                                     frozenset(self.services), WINDOW, self._service_map)

    # The store subset used by the shared exact timeline and citation resolver.
    def dataset(self, dataset_id):
        if dataset_id != self.dataset_id:
            raise ValueError("Unknown snapshot.")
        return DatasetInfo(dataset_id=dataset_id, model="local-event-selection", dimensions=0, region="local",
                           services=self.services, window=WINDOW, coverage_verified=False)

    def events(self, dataset_id, event_ids, services, window):
        self.dataset(dataset_id)
        return [event for i in event_ids if i in self._rows and i not in self._unsafe
                and (event := self._rows[i]).service in services and window.contains(event.when)]

    def timeline(self, dataset_id, ids, services, window):
        seeds = self.events(dataset_id, ids, services, window)
        traces = {event.trace_id for event in seeds if event.trace_id and event.level in {"WARN", "ERROR"}}
        return sorted({e.event_id: e for e in [*seeds, *(r for r in self._index if r.trace_id in traces
                       and r.service in services and window.contains(r.when))]}.values(), key=event_order)

    def trace_events(self, trace_id, scope):
        return sorted((e for e in self._index if e.trace_id == trace_id), key=event_order)

    def _references(self, question, prior_events):
        """Map turn-local citations back to allowed original IDs; ignore copied event content."""
        labels = {s.upper() for s in CITATION.findall(question)}
        trace_requested = TRACE.search(question)
        trace_ids = {s.casefold() for s in TRACE_ID.findall(question)}
        if len(trace_ids) > 1:
            return {}, "Specify one trace ID to investigate."
        # Parse an explicit trace argument as a whole token, including malformed IDs.
        # A failed lookup must never fall through to the generic payment search.
        if trace_requested and not labels and not FOLLOWUP.search(question):
            tail = question[trace_requested.end():].strip(" :=`").split()
            if tail and not trace_ids:
                trace_ids.add(tail[0].strip("`.,?!").casefold())
            elif tail and trace_ids:
                candidate = tail[0].strip("`.,?!").casefold()
                if candidate not in trace_ids and re.search(r"[0-9_-]", candidate):
                    return {}, "Specify one complete trace ID."
        if labels and trace_ids:
            return {}, "Choose a prior event citation or one trace ID."
        if trace_ids:
            match = next(iter(trace_ids))
            records = [e for e in self._index if e.trace_id and e.trace_id.casefold() == match]
            if len({e.trace_id for e in records}) != 1:
                return {}, "That trace ID has no unique match in this snapshot."
            return {e.event_id: "same_trace" for e in records}, None
        if not (labels or trace_requested or FOLLOWUP.search(question)):
            return None, None
        prior = {}
        for row in prior_events or ():
            if not isinstance(row, dict) or row.get("dataset_id") != self.dataset_id:
                continue
            event_id, label = row.get("event_id"), row.get("id")
            if (not isinstance(label, str) or not CITATION.fullmatch(label) or not isinstance(event_id, str)
                    or event_id not in self._rows or event_id in self._unsafe):
                continue
            prior.setdefault(label.upper(), set()).add(event_id)
        if labels:
            if any(len(prior.get(label, ())) != 1 for label in labels):
                return {}, "Choose an event citation from the previous answer in this room."
            ids = {event_id for label in labels for event_id in prior[label]}
        else:
            ids = {event_id for group in prior.values() for event_id in group}
        if trace_requested:
            traces = {self._rows[i].trace_id for i in ids}
            if len(traces) == 1 and None not in traces:
                return {e.event_id: "same_trace" for e in self._index if e.trace_id in traces}, None
            return {}, "Specify a trace ID or an event citation from the previous answer."
        if not ids or (not labels and len(ids) > 1):
            return {}, "Which event do you mean? Use a citation such as E1 from the previous answer."
        return {event_id: "observation" for event_id in ids}, None

    def _select(self, q):
        # A ledger question calls for ledger observations. A checkout trace alone cannot
        # establish a ledger discrepancy or an absence of failed ledger writes.
        scoped = [s for s in ("ledger-svc", "db-proxy") if s.split("-svc")[0] in q.lower()]
        if scoped:
            scope = sorted((e for e in self._index if e.service in scoped),
                           key=lambda e: (e.level != "ERROR", e.level != "WARN", event_order(e)))
            return {e.event_id: "observation" for e in scope[:2]}

        words = set(re.findall(r"[a-z0-9]+", q.lower())) - {"did", "were", "for", "the", "what", "why"}
        candidates = []
        for group in self._groups:
            if group.kind != "request":
                continue
            failures = [self._rows[i] for i in group.event_ids if _is_failure(self._rows[i])]
            if not failures:
                continue
            terms = set(re.findall(r"[a-z0-9]+", " ".join(e.service+" "+e.message for e in failures).lower()))
            # Prefer matching query terms, then independently failing hops and HTTP failure
            # evidence. Earliest representative on ties keeps identical retries reproducible.
            score = (len(words & terms), len({e.service for e in failures}),
                     sum(e.level == "ERROR" for e in failures))
            candidates.append((score, group.start, group.group_id, failures))
        if not candidates:
            return {}
        candidates.sort(key=lambda c: (tuple(-n for n in c[0]), c[1], c[2]))
        failures = candidates[0][3]
        failure_services = {e.service for e in failures}
        first = min(e.when for e in failures)
        seed = {e.event_id: "same_trace" for e in failures}
        changes = [self._rows[g.event_ids[0]] for g in self._groups if g.kind == "change"]
        changes = [e for e in changes if e.fields.get("target") in failure_services
                   and first-timedelta(minutes=15) <= e.when <= first]
        if changes:
            event = max(changes, key=event_order)
            seed[event.event_id] = "prior_change"
        for e in self._index:
            if (e.service in failure_services and e.when >= first and
                    {"baseline_pct", "observed_pct"} <= e.fields.keys()):
                seed[e.event_id] = "impact_metric"
        return seed

    def investigate(self, question, emit, prior_events=None):
        if not isinstance(question, str) or not question.strip() or len(question) > 8000:
            emit("Incident Commander", "Provide an incident question of 1–8,000 characters.")
            return []
        reference = any(pattern.search(question) for pattern in (CITATION, TRACE_ID, TRACE, FOLLOWUP))
        problem = _scope_problem(question, reference=reference)
        if problem:
            emit("Incident Commander", problem)
            return []
        seed, clarification = self._references(question, prior_events)
        if clarification:
            emit("Incident Commander", clarification)
            return []
        exact_records = seed is not None and all(relation == "observation" for relation in seed.values())
        emit("Incident Commander", "Selected the INC-001 payment window, 01:45–02:15 IST on December 15.")
        if seed is None:
            seed = self._select(question)
            emit("Evidence Retriever", f"Selected {len(seed)} records from {len(self._index)} local logs.")
        else:
            emit("Evidence Retriever", f"Matched {len(seed)} records to the requested references.")
        if not seed:
            return []
        selected = self.events(self.dataset_id, seed, self.services, WINDOW)
        request = RetrievalRequest(dataset_id=self.dataset_id, question=question, search_query=question,
                                   affected_services=self.services, services=self.services, window=WINDOW)
        selection = EvidenceSelection(request=request, groups=build_groups(selected, self._service_map),
                                      coverage=Coverage(status="partial"))
        timeline = build_timeline(self._ctx, selection)
        result = [e for e in timeline.events if not exact_records or e.event_id in seed]
        originals = resolve_events(self._ctx, self.dataset_id, [e.event_id for e in result])
        if originals.unresolved_ids or originals.events != result:
            raise ValueError("The selected evidence could not be resolved in this snapshot.")
        emit("Timeline Builder", f"Ordered {len(originals.events)} events by time and verified the original records.")
        return _timeline_rows(originals.events, relations=seed)


def evidence_source():
    path = os.environ.get("PAYLOOM_ROOM_SNAPSHOT")
    return RoomEvidence(json.loads((Path(path) if path else FIXTURE).read_text()), excerpt=not path)
