"""Opt-in INC-001 adapter for the team's Oracle and OCI retrieval assessment."""
from __future__ import annotations

import re
from datetime import datetime
from time import monotonic
from Application.incident_signals import diagnose, plan_window, pool_chain, propose, sign_in_failures, structured_search
from RAG.retrieval.models import Coverage, EvidenceSelection, TimeWindow
from RAG.retrieval.pipeline import build_groups
from syntheticDataGenerator.payloom.events import SERVICES

from RAG.retrieval import (
    RetrievalError, RetrievalRequest, build_timeline, create_runtime, get_trace_events,
    resolve_events, retrieve_evidence,
)
from Application.investigation_evidence import (
    CITATION, FOLLOWUP, IST, ROOM_SERVICES, TRACE, TRACE_ID, WINDOW, _scope_problem,
)
from syntheticDataGenerator.payloom.json_logs import _redact_text
from RAG.retrieval.models import event_order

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
        self.continuous = bool(info.coverage_verified and not info.coverage_windows
                               and info.window.minutes == 48 * 60 and set(SERVICES) <= set(info.services))
        self.coverage = info.window
        if self.continuous:
            self.services = sorted(SERVICES)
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

    def _context(self, window=WINDOW):
        return self.runtime.context(principal_id="local-inc001", allowed_datasets=[self.dataset_id],
                                    allowed_services=self.services, permitted_window=window,
                                    max_window_minutes=360 if self.continuous else 30)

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
            events = get_trace_events(context, self.dataset_id, explicit_ids.pop(), self.services, context.permitted_window).events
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
                events = get_trace_events(context, self.dataset_id, traces.pop(), self.services, context.permitted_window).events
        rows = _timeline_rows(events)
        if not rows:
            return _reply("No matching trace was found in the INC-001 service and time window.")
        refs = " ".join(f"[{r['id']}]" for r in rows)
        return _reply("Matching original records " + refs, rows)

    def _change_evidence(self, context, prior, emit):
        changes = context.store.room_events(self.dataset_id, {"deploy-svc"} & context.allowed_services,
                                            context.permitted_window, ["config_applied", "deployment"])
        # Resolve the previous evidence by immutable IDs before correlating a change.
        event_ids = [e["event_id"] for e in prior if e.get("level") in {"ERROR", "WARN"}]
        failures = resolve_events(context, self.dataset_id, event_ids).events if event_ids else []
        emit("Change Investigator", f"Checked {len(changes)} changes against the earlier investigation.")
        if not changes:
            return _reply("No deployment or configuration change was recorded in this window.")
        matches = []
        for change in changes:
            fields = change.fields
            for event in failures:
                if (event.service == fields.get("target") and change.when < event.when
                        and fields.get("setting") == "db_pool_max" and fields.get("previous") is not None
                        and fields.get("current") is not None
                        and fields["current"] == event.fields.get("pool_max")
                        and event.fields.get("event") == "pool_exhausted"):
                    matches.append((change, event))
                    break
        if len(matches) == 1:
            change, failure = matches[0]
            f = change.fields
            rows = _timeline_rows([change, failure])
            return _reply(
                f"At {change.when.astimezone(IST):%H:%M:%S} IST, {failure.service}’s database pool limit "
                f"changed from {f['previous']} to {f['current']} [E1]. The service later exhausted a pool "
                f"with that limit [E2]. The timing and matching limit suggest this was the trigger. The logs alone cannot prove causation.",
                rows,
            )
        rows = _timeline_rows(changes)
        return _reply("Recorded changes " + " ".join(f"[{r['id']}]" for r in rows)
                      + ". Their link to the failure is unconfirmed.", rows)

    def _ledger_evidence(self, context, emit):
        entries = context.store.room_events(self.dataset_id, {"ledger-svc"} & context.allowed_services,
                                            context.permitted_window, ["write_committed", "ledger_write_retry_exhausted"])
        failures = [e for e in entries if e.fields.get("event") == "ledger_write_retry_exhausted"]
        emit("Evidence Retriever", "Checked ledger commits and exhausted retries in the incident window.")
        if failures:
            return _reply("Ledger writes exhausted their retries [E1]. Reconcile payment IDs with the ledger "
                          "before concluding that entries were lost.", _timeline_rows(failures))
        if entries:
            return _reply("The ledger recorded successful writes [E1]. That does not establish that every "
                          "payment was posted. Reconciliation is needed to rule out missing entries.",
                          _timeline_rows(entries[:1]))
        return _reply("Insufficient ledger evidence to determine whether any entries were missed.")

    def _diagnosis(self, records, summary, proposal, emit, chain=None, selection=None):
        records = sorted({e.event_id: e for e in records}.values(), key=event_order)
        rows = _timeline_rows(records)
        ids = {e["event_id"]: e["id"] for e in rows}
        support = [ids[e.event_id] for e in (chain or records)]
        if len(support) > 30:
            support = support[:3] + support[-2:]
        counter, impact = [], []
        extra = {}
        if selection:
            counter = [ids[e] for e in selection.lead.counter_event_ids]
            impact = [ids[e] for e in selection.lead.impact_event_ids]
            support = list(dict.fromkeys(support + [ids[e] for e in selection.lead.supporting_event_ids]))
            extra = dict(model_label=MODEL_LABEL, model_ms=round(1000 * selection.timings.get("assessment", 0)),
                         coverage=selection.coverage.model_dump(), timings=selection.timings,
                         unknowns=[s for s in selection.unknowns if s.startswith("Retrieval is a capped sample")])
        emit("Skeptic", "Verified the order and service relationships of the cited evidence.")
        emit("Timeline Builder", f"Ordered {len(rows)} distinct original records, including the verified cause and impact.")
        refs = list(dict.fromkeys(support + impact))
        answer = summary + " " + " ".join(f"[{i}]" for i in refs)
        if counter:
            answer += " Counter-evidence: " + " ".join(f"[{i}]" for i in counter)
        if proposal:
            answer += f" Suggested runbook {proposal['id']} · {proposal['title']} ({proposal['risk']} risk). Engineer review required."
            emit("Remediation Planner", f"Verified {proposal['id']} against the catalog for {proposal['service']}.")
        else:
            answer += " No approved runbook applies. Escalate to a senior engineer."
        return _reply(answer, rows, proposal=proposal,
                      hypotheses=[dict(summary=summary, support=support, impact=impact, counter=counter)], **extra)

    def _payment_rates(self, context, emit, customer):
        rates = context.store.impact_measurements(self.dataset_id, context.allowed_services, context.permitted_window)
        rows = _timeline_rows(rates)
        emit("Evidence Retriever", f"Resolved {len(rows)} measured rates from Oracle.")
        facts = []
        for row in rows:
            fields = row["fields"]
            baseline, observed = fields["baseline_pct"], fields["observed_pct"]
            name = {"payment_success_rate": "Payment success", "gateway_504_spike": "Checkout timeouts (HTTP 504)"}.get(
                fields.get("event"), row["message"])
            direction = "rose" if observed > baseline else "fell"
            comparison = f"{direction} from {baseline}% to {observed}%" if observed != baseline else f"stayed at {baseline}%"
            facts.append(f"{name} {comparison} [{row['id']}].")
        answer = " ".join(facts)
        if customer and rows:
            answer += " These rates measure requests and payments. They cannot tell us how many individual customers were affected."
        return _reply(answer or "No measured rates were recorded in this window.", rows)

    def _impact_followup(self, context, question, prior, emit):
        # Only pass known event types to the planner. It never supplies IDs, counts or SQL.
        markers = {
            "sign_ins": {"certificate_expired", "merchant_unauthorized"},
            "ledger": {"primary_failover", "ledger_write_retry_exhausted"},
            "latency": {"thread_pool_saturated", "latency_p95"},
            "payment_rates": {"pool_exhausted", "fraud_score_timeout", "gateway_504_spike", "payment_success_rate"},
        }
        signals = {row.get("fields", {}).get("event") for row in prior}
        signals &= set().union(*markers.values())
        available = {name for name, types in markers.items() if signals & types}
        if not available:
            return _reply("Which incident should I measure? Please specify a service or time.")
        emit("Impact Analyst", "Asking Gemini which measurement answers the follow-up for this incident.")
        started = monotonic()
        try:
            measure, focus = context.ai.plan_impact(question, signals)
        except RetrievalError as exc:
            if exc.code not in {"MODEL_UNAVAILABLE", "DEADLINE_EXCEEDED"} or len(available) != 1:
                raise
            measure, focus = next(iter(available)), "overview"
            emit("Impact Analyst", "Gemini unavailable. Checking the incident directly in Oracle.")
            meta = dict(model_label="Oracle · direct evidence")
        else:
            meta = dict(model_label=MODEL_LABEL, model_ms=round(1000 * (monotonic() - started)))
        if measure not in available:
            return _reply("Which incident should I measure? Please specify a service or time.", **meta)

        emit("Impact Analyst", f"Checking {measure.replace('_', ' ')} against the incident records.")
        if measure == "payment_rates":
            result = self._payment_rates(context, emit, customer=True)
            result.update(meta)
            return result

        events = structured_search(context, self.dataset_id, emit)
        if measure == "sign_ins":
            records = [denial for _, _, denial in sign_in_failures(events)]
            if records:
                count = len(records)
                noun = "request" if count == 1 else "requests"
                first = records[0].when.astimezone(IST)
                last = records[-1].when.astimezone(IST)
                period = f"at {first:%H:%M:%S}" if count == 1 else f"between {first:%H:%M:%S} and {last:%H:%M:%S}"
                answer = f"The gateway returned HTTP 401 for {count} distinct merchant sign-in {noun} {period} IST."
                limit = "These logs count attempts. They do not identify unique merchants or give a failure rate."
        else:
            match = diagnose(events, measure=measure)
            records = []
            if match:
                records, answer, _ = match
                limit = "The logs do not establish how many individual customers were affected."
        if not records:
            return _reply("Insufficient evidence to verify the impact in this window.", **meta)

        rows = _timeline_rows(sorted(records, key=event_order))
        refs = rows if len(rows) <= 10 else rows[:3] + rows[-2:]
        citations = " ".join(f"[{row['id']}]" for row in refs)
        if focus == "people":
            return _reply(f"{limit} {answer} {citations}", rows, **meta)
        if focus == "duration":
            limit += " The observed events do not establish the full outage duration."
        if focus == "rate" and measure != "sign_ins":
            limit += " A failure rate needs the total number of attempts."
        return _reply(f"{answer} {citations} {limit}", rows, **meta)

    def assess(self, question, emit, prior_events=None, incident_events=None):
        if not isinstance(question, str) or not question.strip() or len(question) > 2000:
            return _reply("Provide an incident question of 1–2,000 characters.")
        # A request to trace a symptom is a new investigation, not a trace ID named "a".
        trace_search = re.search(r"\btrace\s+(?:(?:a|the|an)\s+)?(?:failed |failing )?(?:payment|checkout|request)s?\b", question, re.I)
        reference = any(p.search(question) for p in (CITATION, TRACE_ID, FOLLOWUP)) or (
            TRACE.search(question) is not None and not trace_search
        )
        # Scope and safety checks always run, including for pronouns and pinned traces.
        prior = [e for e in (incident_events or prior_events or [])
                 if e.get("dataset_id") == self.dataset_id and e.get("service") in self.services
                 and e.get("event_id")]
        customer = re.search(r"\b(?:customers?|users?|shoppers?|merchants?|buyers?)\b", question, re.I)
        impact = re.search(
            r"\b(?:impact(?:ed)?|affect(?:ed|ing|s)?|outage chart|success rate|timeout rate|failure rate|"
            r"blast radius|how (?:bad|widespread|severe)|experience[ds]?)\b", question, re.I)
        if prior and not impact:
            impact = re.search(
                r"\bhow many (?:failed|401s?|sign.ins?|logins?|requests?|attempts?|payments?|failures?)\b",
                question, re.I)
        change = re.search(
            r"\b(?:what changed|config(?:uration)? changes?|deployments?|what (?:triggered|caused) (?:that|it|this)|"
            r"why (?:did (?:it|this|that) happen|was (?:it|the pool) exhausted)|why did .*pool .*exhaust(?:ed)?)\b",
            question, re.I,
        )
        history = re.search(r"\b(?:timeline|sequence of events|what happened next)\b", question, re.I)
        ledger = re.search(r"\bledger\b", question, re.I) and re.search(
            r"\b(?:miss(?:ed|ing)?|lost|lose|entries|writes?|posted)\b", question, re.I)
        continuation = bool(prior and (change or history or ledger or impact or
                                       (customer and re.search(r"\b(?:how many|what about|what happened to)\b", question, re.I))))
        problem = _scope_problem(question, reference=reference or continuation, continuous=self.continuous)
        if problem:
            emit("Incident Commander", problem)
            return _reply(problem)
        window = WINDOW
        previous = None
        if self.continuous:
            anchor = prior_events if reference else prior
            if anchor and anchor[0].get("dataset_id") == self.dataset_id and anchor[0].get("timestamp"):
                stamp = datetime.fromisoformat(anchor[0]["timestamp"]).astimezone(IST)
                previous = plan_window(stamp.strftime("%Y-%m-%d %H:%M"), self.coverage)
                if anchor[0].get("_scope"):
                    previous = TimeWindow.model_validate(anchor[0]["_scope"])
                    if (previous.minutes > 360 or previous.start < self.coverage.start
                            or previous.end > self.coverage.end or not previous.contains(stamp)):
                        return _reply("The previous time window could not be verified.")
                elif WINDOW.contains(stamp):
                    previous = WINDOW
            try:
                window = plan_window(question, self.coverage, previous if continuation or reference or trace_search else None)
            except ValueError as exc:
                return _reply(str(exc))
            if window != previous:
                prior = [e for e in prior if e.get("timestamp") and window.contains(datetime.fromisoformat(e["timestamp"]))]
            continuation = bool(continuation and prior)
        context = self._context(window)
        emit("Incident Commander", f"Search window {window.start:%d %b %Y, %H:%M}–{window.end:%H:%M} IST.")
        result = self._answer(context, question, emit, prior, prior_events, reference, continuation,
                              history, trace_search, ledger, change, impact, customer)
        result["scope"] = window.model_dump(mode="json")
        return result

    def _answer(self, context, question, emit, prior, prior_events, reference, continuation,
                history, trace_search, ledger, change, impact, customer):
        window = context.permitted_window
        if reference:
            result = self._reference(context, question, prior_events)
            emit("Evidence Retriever", f"Resolved {len(result['timeline'])} original records.")
            return result
        if continuation:
            emit("Incident Commander", "Reusing the incident context and its approved time window.")
        if history and prior:
            originals = resolve_events(context, self.dataset_id, [e["event_id"] for e in prior])
            if originals.unresolved_ids:
                return _reply("Some earlier log lines could not be verified in this room.")
            rows = _timeline_rows(originals.events)
            return _reply(f"Here are all {len(rows)} original lines from the previous investigation in time order.", rows)
        if (self.continuous and continuation and (impact or customer) and not trace_search
                and not change and not re.search(r"\b(?:why|cause|fix|recover|changed|deployment)\b", question, re.I)):
            return self._impact_followup(context, question, prior, emit)
        if self.continuous and not trace_search and (
                re.search(r"\b(?:401s?|auth-svc|login|logins|certificate|latency|slow|failover|thread|traffic|sale|afternoon)\b", question, re.I)
                or (window != WINDOW and not continuation)):
            signals = structured_search(context, self.dataset_id, emit)
            match = diagnose(signals, question)
            if match:
                records, summary, proposal = match
                return self._diagnosis(records, summary, proposal, emit)
            if not any(e.fields.get("event") == "pool_exhausted" for e in signals):
                return _reply("Insufficient evidence. No matching failure chain was found in the checked service signals for this window.")
        if ledger:
            return self._ledger_evidence(context, emit)
        if change and prior:
            return self._change_evidence(context, prior, emit)
        # These questions ask for exact records, like an explicit trace lookup.
        # A causal question still goes through the full OCI assessment.
        if (impact or (customer and continuation)) and not re.search(
                r"\b(?:why|cause|explain|fix|recover|changed|deployment)\b", question, re.I):
            return self._payment_rates(context, emit, customer)
        if trace_search and re.search(r"\bfailed\b", question, re.I):
            trace_id = context.store.failed_checkout_trace(self.dataset_id, context.allowed_services, context.permitted_window)
            if not trace_id:
                return _reply("No checkout with a failed gateway response was found in this window.")
            events = get_trace_events(context, self.dataset_id, trace_id, self.services, context.permitted_window).events
            rows = _timeline_rows(events)
            if not rows:
                return _reply("This trace has no matching records in the approved window.")
            emit("Timeline Builder", f"Resolved {len(rows)} original records on one checkout trace.")
            return _reply("Failed checkout across " + str(len({e.service for e in events})) +
                          " services. " + " ".join(f"[{e['id']}]" for e in rows), rows)
        request = RetrievalRequest(dataset_id=self.dataset_id, question=question, search_query=question,
                                   affected_services=["payments-svc"], services=sorted(ROOM_SERVICES), window=window)
        emit("Evidence Retriever", "Searching the READY Oracle dataset through the team retrieval pipeline.")
        fallback = None
        try:
            selection = retrieve_evidence(context, request)
        except RetrievalError as exc:
            if (exc.code not in {"MODEL_UNAVAILABLE", "DEADLINE_EXCEEDED"}
                    or not re.search(r"\b(?:payments?|checkout|fraud|pool|gateway|504)\b", question, re.I)):
                raise
            fallback = "OCI assessment unavailable. This finding uses verified Oracle log records only."
            emit("Incident Commander", "OCI did not complete. Checking the failure sequence directly in Oracle.")
            signals = structured_search(context, self.dataset_id, emit)
            chain = pool_chain(signals, signals)
            if not chain:
                return _reply("OCI assessment unavailable. Insufficient evidence for a verified payment failure chain.")
            # Re-read the complete request, including any recovery, before making a proposal.
            selection = EvidenceSelection(request=request, groups=build_groups(chain, context.service_map),
                                          coverage=Coverage(status="unknown"))
        else:
            emit("Evidence Retriever", f"{selection.candidates_count} search windows (up to 15 per service) "
                 f"produced {selection.groups_count} groups. Selected {len(selection.groups)} groups "
                 f"from the top {len(selection.shortlist)}.")
        # The timeline query already joins original events to source objects. It
        # verifies the selected IDs and scopes siblings before returning them.
        started = monotonic()
        timeline = build_timeline(context, selection)
        selection.timings["timeline"] = round(monotonic() - started, 4)
        records = list(timeline.events)
        if lead := selection.lead:
            required = set(lead.supporting_event_ids + lead.impact_event_ids + lead.counter_event_ids)
            required.update(i for _, signal in lead.signals for i in signal.event_ids)
            if not lead.supporting_event_ids or not required <= {e.event_id for e in records}:
                raise RetrievalError("SOURCE_MISMATCH", "A hypothesis cites evidence outside this timeline")
        # Impact measurements are direct observations. Keep them out of lead scoring
        # and out of exact trace/citation replies, which return earlier.
        if records:
            rates = context.store.impact_measurements(self.dataset_id, context.allowed_services, context.permitted_window)
            observed = {e.event_id for e in records}
            records.extend(e for e in rates if e.event_id not in observed)
            records.sort(key=event_order)
        if fallback or lead and any(e.fields.get("event") == "pool_exhausted" and
                        e.event_id in lead.supporting_event_ids for e in records):
            emit("Incident Commander", "Checking earlier configuration changes against the failing service and its trace.")
            started = monotonic()
            changes = context.store.room_events(self.dataset_id, {"deploy-svc"} & context.allowed_services,
                                                window, ["config_applied"])
            chain = pool_chain(records, changes)
            selection.timings["change_check"] = round(monotonic() - started, 4)
            if chain:
                change, failure, timeout, gateway = chain
                if not any(e.event_id == change.event_id for e in records):
                    records.append(change)
                old, new = change.fields["previous"], change.fields["current"]
                summary = (f"At {change.when.astimezone(IST):%H:%M:%S} IST, {failure.service}’s database pool limit "
                           f"fell from {old} to {new}. The pool then exhausted, payments-svc timed out waiting for "
                           "fraud checks and the gateway returned HTTP 504. The change is the likely trigger.")
                proposal = propose("RB-07", failure.service, "Verify the previous pool limit before rollback. Check timeouts and payment success afterwards.")
                result = self._diagnosis(records, summary, proposal, emit, chain, None if fallback else selection)
                if fallback:
                    result.update(model_label="Oracle · direct evidence", unknowns=[fallback],
                                  answer=fallback + " " + result["answer"])
                return result
            if fallback:
                return _reply("OCI assessment unavailable. The full request does not confirm the failure chain.")
            emit("Change Investigator", "No earlier pool reduction matched the failing request and observed limit.")
        rows = _timeline_rows(records)
        references = {r["event_id"]: r["id"] for r in rows}
        emit("Timeline Builder", f"{len(timeline.events)} original lines after trace expansion, "
             f"plus {len(rows) - len(timeline.events)} additional impact measurements. Sorted by event time.")
        hypotheses = []
        answer = "The selected evidence does not establish an incident hypothesis."
        if lead := selection.lead:
            group_ids = dict(support=lead.supporting_event_ids, impact=lead.impact_event_ids,
                             counter=lead.counter_event_ids)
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
