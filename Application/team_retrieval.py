"""Opt-in INC-001 adapter for the team's Oracle and OCI retrieval assessment."""
from __future__ import annotations

import re
from dataclasses import replace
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
    CITATION, FOLLOWUP, IST, ROOM_SERVICES, SIGN_IN, TRACE, TRACE_ID, WINDOW, _scope_problem, _timeline_rows,
)
from syntheticDataGenerator.payloom.json_logs import _redact_text
from RAG.retrieval.models import event_order

TEAM_PROFILE = "team-gemini"
MODEL_LABEL = "OCI · Gemini 2.5 Flash"
CHAT_PROFILES = {
    TEAM_PROFILE: ("google.gemini-2.5-flash", MODEL_LABEL),
    "team-flash-lite": ("google.gemini-2.5-flash-lite", "OCI · Gemini 2.5 Flash-Lite"),
    "team-grok": ("xai.grok-4.20-non-reasoning", "OCI · Grok 4.20"),
}
REGION = "us-ashburn-1"


def _asks_for_customer_update(question):
    audience = re.search(r"\b(?:customers?|users?|merchants?|clients?|shoppers?|buyers?|them)\b", question, re.I)
    return bool((audience and re.search(
        r"\b(?:communicate|inform|notify|announce|write|draft|compose|send|email|message)\b"
        r"|\b(?:tell|share)\b(?!\s+(?:me|us)\b).*\b(?:customers?|users?|merchants?|clients?|shoppers?|buyers?|them)\b"
        r"|\bexplain\b.+\bto (?:the |our )?(?:customers?|users?|merchants?|them)\b"
        r"|\bupdate (?:the |our |affected )?(?:customers?|users?|merchants?|them)\b"
        r"|\b(?:customer|user|merchant|client)[ -](?:facing |incident )?(?:update|notice|communication)\b",
        question, re.I)) or re.search(
        r"\b(?:draft|write|compose|prepare)\b.*\b(?:status[ -]page|announcement|email|notice)\b"
        r"|\bcommunicate (?:this|the) (?:fix|outage|incident|resolution)\b", question, re.I))


# The planner ranks possible symptoms. Only these conditional statements can be
# shown, and only after the corresponding measurement was verified in Oracle.
IMPACT_EFFECTS = {
    "ledger": {
        "history": "A payment could appear late or be temporarily missing from transaction history.",
        "balance": "If the app reads balances from the ledger, it might show an older balance.",
        "pending": "A payment could look pending while the app waits for the ledger to update.",
    },
    "sign_ins": {
        "access": "Merchants may have been unable to open their dashboard until they could sign in again.",
        "retry": "They may have had to retry signing in.",
    },
    "latency": {
        "waiting": "Customers may have waited longer for checkout to finish.",
        "retry": "A slow confirmation could lead someone to try again or leave checkout.",
    },
    "payment_rates": {
        "timeout": "Customers may have seen a timeout instead of a payment confirmation.",
        "retry": "Some may have tried again because they could not tell whether the payment went through.",
    },
}
IMPACT_CHECKS = {
    "ledger": "Match the payment IDs to later ledger entries. Check the transaction history and balance API responses.",
    "sign_ins": "Check sign-in success rates and whether the certificate was renewed.",
    "latency": "Compare checkout times with completed orders and abandoned checkouts.",
    "payment_rates": "Match timed-out requests to final payment records before advising customers to retry.",
}


def _impact_answer(measure, facts, effects, limit, focus="overview"):
    choices = IMPACT_EFFECTS[measure]
    selected = [key for key in effects if key in choices] or list(choices)[:2]
    likely = "\n".join("- " + choices[key] for key in selected)
    if focus == "duration":
        limit += " The logs do not show how long customers saw the problem."
    if focus == "rate" and measure in {"ledger", "latency"}:
        limit += " We need the total number of attempts to calculate a failure rate."
    return (f"### What the logs show\n{facts}\n\n"
            f"### What customers may have seen\n{likely}\n\n"
            f"### What we don't know\n{limit}\n\n"
            f"### Next check\n{IMPACT_CHECKS[measure]}")


def _reply(answer, timeline=None, **extra):
    result = dict(answer=answer, timeline=timeline or [], model_label=None, model_ms=None,
                  hypotheses=[], unknowns=[], coverage=None, timings={})
    result.update(extra)
    return result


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

    def trace_events(self, trace_id, scope):
        window = TimeWindow.model_validate(scope)
        bounds = self.coverage if self.continuous else WINDOW
        if window.start < bounds.start or window.end > bounds.end:
            raise RetrievalError("INVALID_SCOPE", "Trace outside this room")
        return get_trace_events(self._context(window), self.dataset_id, trace_id, self.services, window).events

    def _reference(self, context, question, prior_events, emit):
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
            events = get_trace_events(context, self.dataset_id, next(iter(explicit_ids)), self.services, context.permitted_window).events
        else:
            ids = {previous[label] for label in labels} if labels else set(previous.values())
            if not ids or (not trace and not labels and len(ids) != 1):
                return _reply("Which event do you mean? Use a citation such as E1 from the previous answer.")
            originals = resolve_events(context, self.dataset_id, ids)
            emit("Evidence Retriever", f"Resolved {len(originals.events)} of {len(ids)} requested records.")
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
            emit("Evidence Retriever", "Found no records for this trace in the search window.")
            return _reply("No matching trace was found in the INC-001 service and time window.")
        if explicit_ids or trace:
            emit("Timeline Builder", f"Ordered {len(rows)} records from the requested trace by time.")
        refs = " ".join(f"[{r['id']}]" for r in rows)
        return _reply("Matching original records " + refs, rows)

    def _change_evidence(self, context, prior, emit):
        changes = context.store.room_events(self.dataset_id, {"deploy-svc"} & context.allowed_services,
                                            context.permitted_window, ["config_applied", "deployment"])
        # Resolve the previous evidence by immutable IDs before correlating a change.
        event_ids = [e["event_id"] for e in prior if e.get("level") in {"ERROR", "WARN"}]
        failures = resolve_events(context, self.dataset_id, event_ids).events if event_ids else []
        if not changes:
            emit("Change Investigator", "Found no deployments or configuration changes in this window.")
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
        emit("Change Investigator", f"Compared {len(changes)} changes with {len(failures)} earlier warnings or errors. "
             f"Found {len(matches)} matching changes.")
        if len(matches) == 1:
            change, failure = matches[0]
            f = change.fields
            rows = _timeline_rows([change, failure])
            return _reply(
                f"At {change.when.astimezone(IST):%H:%M:%S} IST, the database connection limit for {failure.service} "
                f"changed from {f['previous']} to {f['current']} [E1]. The service then ran out of connections [E2]."
                "\n\n**Likely cause** The timing and the matching limit point to this change, but the logs alone cannot prove it.",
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
        if chain is None:
            emit("Timeline Builder", f"Ordered {len(rows)} distinct records by event time.")
        else:
            emit("Timeline update", f"Ordered {len(rows)} distinct records including the configuration change.")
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
            extra = dict(model_ms=round(1000 * selection.timings.get("assessment", 0)),
                         coverage=selection.coverage.model_dump(), timings=selection.timings,
                         unknowns=[s for s in selection.unknowns if s.startswith("Retrieval is a capped sample")])
        refs = list(dict.fromkeys(support + impact))
        emit("Evidence check", f"Matched {len(set(refs + counter))} references in the finding to original log lines.")
        answer = summary + " " + " ".join(f"[{i}]" for i in refs)
        if counter:
            answer += " Counter-evidence: " + " ".join(f"[{i}]" for i in counter)
        if proposal:
            answer += f" Suggested runbook {proposal['id']} · {proposal['title']} ({proposal['risk']} risk). Engineer review required."
            emit("Runbook recommendation", f"Suggested {proposal['id']} for {proposal['service']}. Engineer review required.")
        else:
            answer += " No approved runbook applies. Escalate to a senior engineer."
        return _reply(answer, rows, proposal=proposal,
                      hypotheses=[dict(summary=summary, support=support, impact=impact, counter=counter)], **extra)

    def _payment_rates(self, context, emit, customer, effects=(), focus="overview"):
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
            facts.append(f"- **{name}** {comparison} [{row['id']}].")
        answer = "\n".join(facts)
        if customer and rows:
            answer = _impact_answer("payment_rates", answer, effects,
                "These figures count requests and payments. They cannot tell us how many individual customers were affected.", focus)
        return _reply(answer or "No measured rates were recorded in this window.", rows)

    def _customer_update(self, context, question, prior, emit):
        # A runbook decision does not establish that the fix was applied.
        originals = resolve_events(context, self.dataset_id, [e["event_id"] for e in prior])
        emit("Evidence Retriever", f"Resolved {len(originals.events)} earlier records in the approved window.")
        if originals.unresolved_ids:
            return _reply("I couldn't verify the earlier incident. Please run the investigation again before drafting an update.")
        events = originals.events
        failures = sign_in_failures(events)
        if failures:
            records = failures[0]
            issue = "An expired security certificate prevented some merchants from signing in to PayLoom"
            check = "Confirm the renewed certificate is live and test a merchant sign-in."
            resolution = "We renewed the security certificate and verified that sign-in works again. Please try signing in now."
        else:
            symptoms = {
                "ledger_write_retry_exhausted": (
                    "Some PayLoom payments may have appeared late in transaction history",
                    "Reconcile the affected payments and check that their entries are visible.",
                    "We verified that the affected payments now appear in transaction history."),
                "latency_p95": (
                    "Some customers experienced slower checkout on PayLoom",
                    "Check that checkout times have returned to normal.",
                    "Checkout times are back to normal."),
                "upstream_timeout": (
                    "Some PayLoom checkouts timed out before customers received confirmation",
                    "Verify that new checkouts succeed and check the status of timed-out payments.",
                    "We verified that checkout is working again."),
            }
            matches = [e for e in events if e.fields.get("event") in symptoms]
            if not matches:
                return _reply("Which customer-facing failure should I describe? I couldn't verify one in the earlier records.")
            if len({e.fields["event"] for e in matches}) > 1:
                return _reply("Which issue should the customer update cover? The earlier records show several symptoms.")
            symptom = matches[0]
            records = [symptom]
            issue, check, resolution = symptoms[symptom.fields["event"]]
        topics = {
            r"checkout|payments?": {"upstream_timeout", "latency_p95", "ledger_write_retry_exhausted"},
            r"ledger|failover": {"ledger_write_retry_exhausted"},
            r"latency|slow": {"latency_p95"},
            r"timeouts?|504s?": {"upstream_timeout"},
        }
        if (SIGN_IN.search(question) and not failures) or any(
                re.search(rf"\b(?:{topic})\b", question, re.I) and records[-1].fields["event"] not in kinds
                for topic, kinds in topics.items()):
            return _reply("That sounds like a different incident. Please investigate it first so the update uses the right evidence.")
        rows = _timeline_rows(records)
        when = records[-1].when.astimezone(IST)
        draft = (f"{issue} around {when:%H:%M} IST on {when:%d %B}. "
                 "We’re sorry for the disruption. We’ll share an update once we’ve verified the fix.")
        citations = " ".join(f"[{r['id']}]" for r in rows)
        answer = (f"### Customer update\n{draft}\n\n"
                  f"### Before announcing a fix\nRecovery is unconfirmed. {check} {citations}\n\n"
                  f"### Only after verification\n“{resolution}”")
        emit("Customer update", "Prepared a draft from verified records. No message was sent.")
        return _reply(answer, rows, customer_draft=draft, model_label="Oracle · direct evidence")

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
        emit("Impact Analyst", "Checking which customer impact the incident records can support.")
        started = monotonic()
        try:
            measure, focus, effects = context.ai.plan_impact(
                question, signals, {key: IMPACT_EFFECTS[key] for key in available})
        except RetrievalError as exc:
            if exc.code not in {"MODEL_UNAVAILABLE", "DEADLINE_EXCEEDED"} or len(available) != 1:
                raise
            measure, focus, effects = next(iter(available)), "overview", ()
            emit("Impact Analyst", "Selected model unavailable. Checking the incident directly in Oracle.")
            meta = dict(model_label="Oracle · direct evidence")
        else:
            meta = dict(model_ms=round(1000 * (monotonic() - started)))
        if measure not in available:
            return _reply("Which incident should I measure? Please specify a service or time.", **meta)

        emit("Impact Analyst", f"Checking {measure.replace('_', ' ')} against the incident records.")
        if measure == "payment_rates":
            result = self._payment_rates(context, emit, customer=True, effects=effects, focus=focus)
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
                limit = "We don't know how many individual customers were affected."
                if measure == "ledger":
                    limit += " These logs cannot confirm what the app displayed or whether any entries were permanently lost."
        if not records:
            return _reply("Insufficient evidence to verify the impact in this window.", **meta)

        rows = _timeline_rows(sorted(records, key=event_order))
        emit("Timeline Builder", f"Ordered {len(rows)} records used to measure impact.")
        refs = rows if len(rows) <= 10 else rows[:3] + rows[-2:]
        citations = " ".join(f"[{row['id']}]" for row in refs)
        return _reply(_impact_answer(measure, f"{answer} {citations}", effects, limit, focus), rows, **meta)

    def assess(self, question, emit, prior_events=None, incident_events=None, *, model="auto"):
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
        communication = not reference and not trace_search and _asks_for_customer_update(question)
        impact = re.search(
            r"\b(?:impact(?:ed)?|affect(?:ed|ing|s)?|outage chart|success rate|timeout rate|failure rate|"
            r"blast radius|how (?:bad|widespread|severe)|experience[ds]?)\b", question, re.I)
        if prior and not impact:
            impact = re.search(
                r"\b(?:how many (?:failed|401s?|sign.ins?|logins?|requests?|attempts?|payments?|failures?)|"
                r"(?:customers?|users?|merchants?) (?:have )?(?:see|notice|experience|face)|"
                r"missing (?:data|payments?|transactions?)|(?:in|on) the (?:ui|app|dashboard))\b",
                question, re.I)
        change = re.search(
            r"\b(?:what changed|config(?:uration)? changes?|deployments?|what (?:triggered|caused) (?:that|it|this)|"
            r"why (?:did (?:it|this|that) happen|was (?:it|the pool) exhausted)|why did .*pool .*exhaust(?:ed)?)\b",
            question, re.I,
        )
        history = re.search(r"\b(?:timeline|sequence of events|what happened next)\b", question, re.I)
        ledger = re.search(r"\bledger\b", question, re.I) and re.search(
            r"\b(?:miss(?:ed|ing)?|lost|lose|entries|writes?|posted)\b", question, re.I)
        continuation = bool(prior and (communication or change or history or ledger or impact or
                                       (customer and re.search(r"\b(?:how many|what about|what happened to)\b", question, re.I))))
        problem = _scope_problem(question, reference=reference or continuation or communication, continuous=self.continuous)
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
        profile = TEAM_PROFILE if model == "auto" else model
        if profile not in CHAT_PROFILES:
            raise RetrievalError("INVALID_MODEL", "Choose an available chat model")
        model_id, label = CHAT_PROFILES[profile]
        context = self._context(window)
        if profile != TEAM_PROFILE:
            context = replace(context, ai=context.ai.with_chat_model(model_id))
        emit("Incident Commander", f"Search window {window.start:%d %b %Y, %H:%M}–{window.end:%H:%M} IST.")
        if communication:
            if not prior:
                return _reply("Which incident should the customer update cover? Investigate the service and time first.")
            result = self._customer_update(context, question, prior, emit)
        else:
            result = self._answer(context, question, emit, prior, prior_events, reference, continuation,
                                  history, trace_search, ledger, change, impact, customer)
        if result["model_ms"] is not None:
            result["model_label"] = label
        result["scope"] = window.model_dump(mode="json")
        return result

    def _answer(self, context, question, emit, prior, prior_events, reference, continuation,
                history, trace_search, ledger, change, impact, customer):
        window = context.permitted_window
        if reference:
            return self._reference(context, question, prior_events, emit)
        if continuation:
            emit("Incident Commander", "Using earlier evidence within this search window.")
        if history and prior:
            originals = resolve_events(context, self.dataset_id, [e["event_id"] for e in prior])
            if originals.unresolved_ids:
                emit("Evidence Retriever", f"Could not resolve {len(originals.unresolved_ids)} earlier records.")
                return _reply("Some earlier log lines could not be verified in this room.")
            rows = _timeline_rows(originals.events)
            emit("Timeline Builder", f"Resolved {len(rows)} earlier records in time order.")
            return _reply(f"Here are all {len(rows)} original lines from the previous investigation in time order.", rows)
        if (self.continuous and continuation and (impact or customer) and not trace_search
                and not change and not re.search(r"\b(?:why|cause|fix|recover|changed|deployment)\b", question, re.I)):
            return self._impact_followup(context, question, prior, emit)
        if self.continuous and not trace_search and (
                SIGN_IN.search(question) or re.search(r"\b(?:latency|slow|failover|thread|traffic|sale|afternoon)\b", question, re.I)
                or (window != WINDOW and not continuation)):
            signals = structured_search(context, self.dataset_id, emit)
            match = diagnose(signals, question)
            if match:
                records, summary, proposal = match
                emit("Incident analysis", f"Matched a known failure pattern across {len({e.service for e in records})} services.")
                return self._diagnosis(records, summary, proposal, emit)
            emit("Incident analysis", "No matching failure pattern was found in these records.")
            if not any(e.fields.get("event") == "pool_exhausted" for e in signals):
                return _reply("Insufficient evidence. The logs we checked do not show a matching failure in this time window.")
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
            emit("Evidence Retriever", "Found a failed checkout." if trace_id else "Found no failed checkout in this window.")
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
        fallback = None
        try:
            selection = retrieve_evidence(context, request, progress=emit)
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
            if "assessment" in selection.timings:
                elapsed = selection.timings["assessment"]
                emit("Evidence assessment", f"The model reviewed {len(selection.shortlist)} groups in {elapsed:.2f} s. "
                     f"Selected {len(selection.groups)} groups for the timeline.")
        # The timeline query already joins original events to source objects. It
        # verifies the selected IDs and scopes siblings before returning them.
        started = monotonic()
        timeline = build_timeline(context, selection)
        selection.timings["timeline"] = round(monotonic() - started, 4)
        records = list(timeline.events)
        emit("Timeline Builder", f"Ordered {len(records)} original records by time, including any related trace events.")
        if lead := selection.lead:
            required = set(lead.supporting_event_ids + lead.impact_event_ids + lead.counter_event_ids)
            required.update(i for _, signal in lead.signals for i in signal.event_ids)
            if not lead.supporting_event_ids or not required <= {e.event_id for e in records}:
                raise RetrievalError("SOURCE_MISMATCH", "A hypothesis cites evidence outside this timeline")
            emit("Model reference check", f"Found all {len(required)} records cited by the model in the timeline.")
        # Impact measurements are direct observations. Keep them out of lead scoring
        # and out of exact trace/citation replies, which return earlier.
        if records:
            rates = context.store.impact_measurements(self.dataset_id, context.allowed_services, context.permitted_window)
            observed = {e.event_id for e in records}
            records.extend(e for e in rates if e.event_id not in observed)
            records.sort(key=event_order)
            added = len(records) - len(observed)
            emit("Impact measurements", f"Added {added} measurements to the timeline." if added
                 else "Found no additional impact measurements in this window.")
        if fallback or lead and any(e.fields.get("event") == "pool_exhausted" and
                        e.event_id in lead.supporting_event_ids for e in records):
            started = monotonic()
            changes = context.store.room_events(self.dataset_id, {"deploy-svc"} & context.allowed_services,
                                                window, ["config_applied"])
            chain = pool_chain(records, changes)
            selection.timings["change_check"] = round(monotonic() - started, 4)
            if chain:
                change, failure, timeout, gateway = chain
                emit("Change Investigator", "Matched the earlier connection limit to the failed request and its gateway timeout.")
                if not any(e.event_id == change.event_id for e in records):
                    records.append(change)
                old, new = change.fields["previous"], change.fields["current"]
                summary = (f"At {change.when.astimezone(IST):%H:%M:%S} IST, the database connection limit for "
                           f"{failure.service} fell from {old} to {new}. This likely triggered the outage. "
                           "The fraud service ran out of connections. Payments waited too long for fraud checks, "
                           "so the gateway returned HTTP 504.")
                proposal = propose("RB-07", failure.service, "Verify the previous pool limit before rollback. Check timeouts and payment success afterwards.")
                result = self._diagnosis(records, summary, proposal, emit, chain, None if fallback else selection)
                if fallback:
                    result.update(model_label="Oracle · direct evidence", unknowns=[fallback],
                                  answer=fallback + " " + result["answer"])
                return result
            emit("Change Investigator", "No earlier pool reduction matched the failing request and observed limit.")
            if fallback:
                return _reply("OCI assessment unavailable. The full request does not confirm the failure chain.")
        rows = _timeline_rows(records)
        references = {r["event_id"]: r["id"] for r in rows}
        hypotheses = []
        answer = "The logs we checked do not show a clear cause."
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
        return _reply(answer, rows, model_ms=milliseconds, hypotheses=hypotheses,
                      unknowns=[_narrative(s) for s in selection.unknowns],
                      coverage=selection.coverage.model_dump(), timings=dict(selection.timings))
