"""Correlate structured service events inside an authorized, bounded session search."""
from collections import defaultdict
from datetime import datetime, timedelta
import json
from pathlib import Path
import re

from Application.investigation_evidence import CLOCK, IST, SIGN_IN
from RAG.retrieval.models import TimeWindow

CATALOG = {r["id"]: r for r in json.loads(
    (Path(__file__).resolve().parents[1] / "syntheticDataGenerator/data/runbooks.json").read_text())}


def applicable(service):
    return [r for r in CATALOG.values() if service in r["applies_to"] or "*" in r["applies_to"]]


def propose(runbook, service, reason):
    options = applicable(service)
    selected = next((r for r in options if r["id"] == runbook), None)
    if not selected:
        return None
    return {**selected, "service": service, "reason": reason, "options": options}


def plan_window(question, coverage, previous=None):
    """Anchor relative language to the last imported IST day, never the server clock."""
    q = question.lower()
    final = coverage.end.astimezone(IST) - timedelta(days=1)
    dates = re.findall(r"\b\d{4}-\d\d-\d\d\b", q)
    if len(dates) > 1 or re.search(r"\b(today|yesterday|tomorrow|last week|october|november)\b", q):
        raise ValueError("Choose one date in the imported range using YYYY-MM-DD.")
    date = datetime.fromisoformat(dates[0]).replace(tzinfo=IST) if dates else final
    named = re.search(r"\b(?:dec(?:ember)?\s+(\d{1,2})|(\d{1,2})\s+dec(?:ember)?)\b", q)
    if named:
        if dates:
            raise ValueError("Please choose just one incident date.")
        date = date.replace(month=12, day=int(named[1] or named[2]))
    clocks = list(CLOCK.finditer(q))
    if len(clocks) > 1:
        raise ValueError("Please choose one incident time in IST.")
    if clocks:
        h, m, ampm, hh, mm = clocks[0].groups()
        hour, minute = int(h or hh), int(m or mm or 0)
        if ampm:
            if not 1 <= hour <= 12:
                raise ValueError("Invalid requested time.")
            hour = hour % 12 + 12 * ampm.startswith("p")
        moment = date.replace(hour=hour, minute=minute)
        start, end = moment - timedelta(minutes=15), moment + timedelta(minutes=15)
    elif re.search(r"\b(morning|afternoon|evening|night)\b", q):
        hour = next(h for term, h in (("morning", 6), ("afternoon", 12), ("evening", 18), ("night", 0))
                    if re.search(rf"\b{term}\b", q))
        start = date.replace(hour=hour)
        end = start + timedelta(hours=6)
    elif previous and not dates and not named:
        return previous
    elif SIGN_IN.search(q):
        start, end = date.replace(hour=6), date.replace(hour=12)
    else:
        start, end = date.replace(hour=1, minute=45), date.replace(hour=2, minute=15)
    if start >= coverage.end or end <= coverage.start or date < coverage.start or date >= coverage.end:
        raise ValueError("Insufficient evidence. The date is outside the imported period.")
    return TimeWindow(start=max(coverage.start, start), end=min(coverage.end, end))


def pool_chain(events, changes):
    """Require the latest pool setting and the actual failed hops of one request."""
    for failure in events:
        if failure.fields.get("event") != "pool_exhausted" or not failure.trace_id:
            continue
        relevant = [c for c in changes if c.service == "deploy-svc" and c.when < failure.when
                    and c.fields.get("target") == failure.service and c.fields.get("event") == "config_applied"
                    and c.fields.get("setting") == "db_pool_max"]
        if not relevant:
            continue
        change = max(relevant, key=lambda e: e.when)
        old, new = change.fields.get("previous"), change.fields.get("current")
        if not (isinstance(old, (int, float)) and isinstance(new, (int, float)) and old > new
                and new == failure.fields.get("pool_max")
                and sum(c.when == change.when for c in relevant) == 1):
            continue
        hops = {e.fields.get("event"): e for e in events if e.trace_id == failure.trace_id}
        timeout, gateway = hops.get("fraud_score_timeout"), hops.get("upstream_timeout")
        if (timeout and gateway and failure.service == "fraud-svc" and timeout.service == "payments-svc"
                and gateway.service == "api-gateway" and gateway.fields.get("status") == 504
                and failure.when <= timeout.when <= gateway.when and "payment_completed" not in hops):
            return change, failure, timeout, gateway


def structured_search(context, dataset, emit):
    """One SQL pass for structured failures and measurements. Never infer totals from top K."""
    names = ["certificate_expired", "tls_handshake_failed", "merchant_unauthorized", "primary_failover",
             "primary_available", "ledger_write_retry_exhausted", "write_rejected",
             "sale_traffic", "thread_pool_saturated", "latency_p95", "pool_exhausted",
             "fraud_score_timeout", "upstream_timeout", "config_applied"]
    events = context.store.room_events(dataset, context.allowed_services, context.permitted_window, names)
    emit("Evidence Retriever", f"Checked structured service signals in Oracle. Found {len(events)} matching records.")
    return events


def sign_in_failures(events):
    """One failed request per trace, with the ordered certificate and TLS evidence."""
    cert = None
    handshakes = {}
    failures = {}
    for event in events:
        name, trace = event.fields.get("event"), event.trace_id
        if event.service == "auth-svc" and name == "certificate_expired":
            cert = event
        if event.service != "api-gateway" or not trace:
            continue
        if (cert and name == "tls_handshake_failed" and event.fields.get("upstream") == "auth-svc"
                and event.fields.get("reason") == "certificate_expired"):
            handshakes[trace] = (cert, event)
        if name == "merchant_unauthorized" and event.fields.get("status") == 401 and trace in handshakes:
            failures.setdefault(trace, (*handshakes[trace], event))
    return list(failures.values())


def diagnose(events, question="", *, measure=None):
    groups = defaultdict(list)
    for event in events:
        groups[event.service, event.fields.get("event")].append(event)
    def rows(service, name):
        return groups[service, name]
    if SIGN_IN.search(question) or re.search(r"merchant|morning", question, re.I):
        failures = sign_in_failures(events)
        if failures:
            cert, tls, denial = failures[0]
            return ([cert, tls, denial], "Merchants could not sign in because the auth-svc certificate expired. "
                    "The gateway could not connect securely and returned HTTP 401.",
                    propose("RB-09", cert.service, "Renew the expired certificate and verify merchant sign-in."))
    if measure == "ledger" or re.search(r"ledger|failover|db-proxy|afternoon", question, re.I):
        for failover in rows("db-proxy", "primary_failover"):
            if failover.fields.get("cluster") != "ledger-db":
                continue
            restored = next((e for e in rows("db-proxy", "primary_available")
                             if e.when > failover.when and e.fields.get("cluster") == "ledger-db"), None)
            rejects = {e.trace_id: e for e in rows("db-proxy", "write_rejected")
                       if e.trace_id and e.fields.get("cluster") == "ledger-db" and e.when >= failover.when
                       and (not restored or e.when < restored.when)}
            failed = [e for e in rows("ledger-svc", "ledger_write_retry_exhausted")
                      if e.fields.get("payment_id") and e.fields.get("reason") == "primary_unavailable"
                      and e.trace_id in rejects and e.when >= rejects[e.trace_id].when]
            if failed:
                count = len({e.fields["payment_id"] for e in failed})
                evidence = [failover, rejects[failed[0].trace_id], *failed]
                if restored:
                    evidence.append(restored)
                summary = f"The ledger could not record {count} distinct payments during the database failover, even after retries."
                if not measure:
                    summary += " The logs do not show whether those payments were recorded later."
                return (evidence, summary,
                        propose("RB-15", "ledger-svc", "Confirm the primary is healthy and reconcile payment IDs to avoid duplicate writes."))
    if measure == "latency" or re.search(r"checkout|slow|latency|traffic|thread|sale|evening", question, re.I):
        for traffic in rows("api-gateway", "sale_traffic"):
            base, observed = traffic.fields.get("baseline_rps"), traffic.fields.get("observed_rps")
            if not base or not observed or observed <= base:
                continue
            for pool in rows("payments-svc", "thread_pool_saturated"):
                if pool.when < traffic.when or not pool.fields.get("workers_max") or pool.fields.get("workers_busy") != pool.fields.get("workers_max"):
                    continue
                for latency in rows("payments-svc", "latency_p95"):
                    if latency.when >= pool.when and latency.fields.get("p95_ms"):
                        return ([traffic, pool, latency], f"Checkout traffic reached {observed / base:g}x baseline. "
                                f"All {pool.fields['workers_max']} payment workers were busy (thread pool saturation). "
                                f"The slowest 5% of checkouts took about {latency.fields['p95_ms']/1000:g} seconds or longer.",
                                propose("RB-12", pool.service, "Increase capacity and verify queue depth and checkout latency."))
    return None
