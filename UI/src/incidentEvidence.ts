/** One resolved, redacted record and its turn-local citation. */
export type Source = {
  id: string;
  event_id: string;
  dataset_id?: string;
  timestamp: string;
  source: string;
  line: number;
  service: string;
  level: string;
  message: string;
  fields: Record<string, unknown>;
  trace_id: string | null;
  relation: string;
};

export type TraceGroup = { traceId: string; events: Source[] };
export type Trigger = {
  change: Source;
  failure: Source;
  timeout: Source;
  gateway: Source;
};

function time(event: Source) {
  return Date.parse(event.timestamp);
}

function isMetric(event: Source) {
  return (
    event.relation === "impact_metric" ||
    (Number.isFinite(event.fields.baseline_pct) &&
      Number.isFinite(event.fields.observed_pct))
  );
}

function isChange(event: Source) {
  return (
    event.relation === "prior_change" || event.fields.event === "config_applied"
  );
}

function hasTrace(event: Source) {
  return Boolean(event.dataset_id?.trim() && event.trace_id && /^[A-Za-z0-9_-]{1,256}$/.test(event.trace_id));
}

function sameRequestGroups(events: Source[], includePaymentSeeds: boolean): TraceGroup[] {
  const groups = new Map<string, TraceGroup>();
  for (const event of events) {
    if (
      !hasTrace(event) ||
      !Number.isFinite(time(event)) ||
      isChange(event) ||
      isMetric(event)
    )
      continue;
    const key = JSON.stringify([event.dataset_id, event.trace_id]);
    const group = groups.get(key) ?? { traceId: event.trace_id!, events: [] };
    group.events.push(event);
    groups.set(key, group);
  }
  return Array.from(groups.values()).filter(
    (group) => new Set(group.events.map((event) => event.service)).size >= 2 ||
      (includePaymentSeeds && group.events.some((event) => event.fields.payment_id)),
  );
}

function hasSuccessfulOutcome(event: Source) {
  const kind = event.fields.event;
  return (
    (event.service === "fraud-svc" && kind === "risk_scored") ||
    (event.service === "payments-svc" &&
      (kind === "authorized" || kind === "payment_completed")) ||
    (event.service === "ledger-svc" && kind === "write_committed") ||
    (event.service === "api-gateway" &&
      typeof event.fields.status === "number" &&
      event.fields.status >= 200 &&
      event.fields.status < 300)
  );
}

function likelyTrigger(
  groups: TraceGroup[],
  records: Source[],
): Trigger | null {
  const poolChanges = records.filter(
    (event) =>
      event.service === "deploy-svc" &&
      event.fields.event === "config_applied" &&
      event.fields.setting === "db_pool_max",
  );
  // Compare requests chronologically; recoveries and conflicting payment IDs make
  // a request unsuitable as evidence of this specific unrecovered failure chain.
  for (const { events } of groups) {
    if (
      events.some(hasSuccessfulOutcome) ||
      new Set(events.map((e) => e.fields.payment_id).filter((id) => id != null))
        .size > 1
    )
      continue;
    const failure = events.find(
      (e) =>
        e.service === "fraud-svc" &&
        e.fields.event === "pool_exhausted" &&
        e.level === "ERROR" &&
        Number.isInteger(e.fields.pool_max),
    );
    if (!failure) continue;
    const timeout = events.find(
      (e) =>
        time(e) > time(failure) &&
        e.service === "payments-svc" &&
        (e.level === "WARN" || e.level === "ERROR") &&
        e.fields.event === "fraud_score_timeout",
    );
    if (!timeout) continue;
    const gateway = events.find(
      (e) =>
        time(e) > time(timeout) &&
        e.service === "api-gateway" &&
        e.fields.event === "upstream_timeout" &&
        e.fields.status === 504,
    );
    if (!gateway) continue;

    const eligible = poolChanges.filter(
      (e) =>
        e.dataset_id === failure.dataset_id &&
        e.fields.target === failure.service &&
        time(e) <= time(failure) &&
        time(e) >= time(failure) - 15 * 60 * 1000,
    );
    const change = eligible[eligible.length - 1];
    if (
      !change ||
      time(change) >= time(failure) ||
      change.fields.current !== failure.fields.pool_max ||
      typeof change.fields.previous !== "number" ||
      typeof change.fields.current !== "number" ||
      !Number.isInteger(change.fields.previous) ||
      change.fields.current < 0 ||
      change.fields.previous <= change.fields.current
    )
      continue;
    if (
      eligible.some(
        (e) =>
          time(e) === time(change) &&
          (e.fields.previous !== change.fields.previous ||
            e.fields.current !== change.fields.current),
      )
    )
      continue;
    return { change, failure, timeout, gateway };
  }
  return null;
}

export function deriveIncident(evidence: readonly Source[], includePaymentSeeds = false) {
  const seen = new Set<string>();
  const records = evidence
    .filter((e) => {
      const key = JSON.stringify([
        e.dataset_id,
        e.event_id || [e.source, e.line],
      ]);
      if (seen.has(key)) return false;
      seen.add(key);
      return true;
    })
    .sort((a, b) => {
      const aTime = time(a),
        bTime = time(b);
      if (Number.isFinite(aTime) !== Number.isFinite(bTime))
        return Number.isFinite(aTime) ? -1 : 1;
      return aTime - bTime || a.event_id.localeCompare(b.event_id);
    });

  // A single cited event can have a trace ID even when there is no cross-service path.
  const traceRefs = new Map<string, Source>();
  for (const event of records) {
    if (!hasTrace(event)) continue;
    const key = JSON.stringify([event.dataset_id, event.trace_id]);
    if (!traceRefs.has(key)) traceRefs.set(key, event);
  }
  const groups = sameRequestGroups(records, includePaymentSeeds);
  const trigger = likelyTrigger(groups, records);
  const impact = records.filter(isMetric);
  const displayed = new Set([
    ...groups.flatMap((group) => group.events),
    ...impact,
  ]);
  if (trigger) displayed.add(trigger.change);
  const standalone = records.filter((e) => !displayed.has(e));
  return { groups, trigger, impact, standalone, traceRefs: [...traceRefs.values()] };
}

const milestones = new Map([
  ["config_applied", "Configuration changed"],
  ["pool_exhausted", "No database connections were free"],
  ["fraud_score_timeout", "Payment timed out waiting for a fraud check"],
  ["upstream_timeout", "Checkout timed out"],
  ["payment_success_rate", "Payment success rate measured"],
  ["gateway_504_spike", "Gateway timeout rate measured"],
  ["certificate_expired", "Sign-in certificate expired"],
  ["tls_handshake_failed", "Secure connection failed"],
  ["merchant_unauthorized", "Merchant sign-in failed"],
  ["primary_failover", "Database switch started"],
  ["write_rejected", "Database rejected a write"],
  ["ledger_write_retry_exhausted", "Ledger retries ran out"],
  ["primary_available", "New database primary accepted writes"],
  ["sale_traffic", "Checkout traffic rose"],
  ["thread_pool_saturated", "All checkout workers were busy"],
  ["latency_p95", "Checkout delay measured"],
]);

export function requestStep({ fields, message, level }: Source) {
  const kind = String(fields.event);
  if (kind === "write_retry" && typeof fields.retry_in_ms === "number")
    return `Write failed. Retrying in ${fields.retry_in_ms} ms`;
  if (kind === "ledger_write_retry_exhausted" && typeof fields.attempt === "number")
    return `Ledger write failed after ${fields.attempt} attempts`;
  if (kind === "write_rejected" && fields.cluster === "ledger-db")
    return "Database rejected the ledger write";
  if (kind === "risk_scored" && fields.risk_decision === "allow" && level === "INFO")
    return "Fraud check passed";
  if (kind === "ledger_write_requested") return "Sent payment to the ledger";
  if (kind === "checkout_started" && level === "INFO") return "Checkout started";
  if (kind === "authorized" && level === "INFO") return "Payment authorized";
  return milestones.get(kind) ?? message;
}

// Read the last recorded outcome so an earlier retry cannot hide a later recovery.
export function requestOutcome(events: Source[]) {
  for (let i = events.length - 1; i >= 0; i--) {
    const event = events[i];
    switch (event.fields.event) {
      case "payment_completed": return "Payment completed";
      case "write_committed": return "Payment recorded in the ledger";
      case "ledger_write_retry_exhausted":
        return events.slice(0, i).some(e => e.fields.event === "authorized")
          ? "Payment authorized, but the ledger write failed"
          : "Ledger write failed after retries";
      case "payment_pending": return "Payment awaiting ledger entry";
      case "merchant_unauthorized":
      case "upstream_timeout": return requestStep(event) +
        (typeof event.fields.status === "number" ? ` (HTTP ${event.fields.status})` : "");
    }
  }
  return "Request outcome unknown";
}

/** Keep the first occurrence of each milestone in the ordered, deduplicated report. */
export function timelineSummary(records: Source[]) {
  const { trigger } = deriveIncident(records);
  const chain = new Map<string, Source>();
  if (trigger) {
    for (const event of Object.values(trigger)) chain.set(String(event.fields.event), event);
  }
  const seen = new Set<string>();
  const steps = [];
  for (const event of records) {
    const kind = String(event.fields.event);
    const label = milestones.get(kind);
    if (!label || seen.has(kind)) continue;
    if (chain.has(kind) && chain.get(kind) !== event) continue;
    if (trigger && isMetric(event)) continue;
    seen.add(kind);
    steps.push({ timestamp: event.timestamp, label, service: event.service });
  }
  if (!steps.length && records.length) {
    const first = records[0], last = records[records.length - 1];
    steps.push({ timestamp: first.timestamp, label: "First recorded event", service: first.service });
    if (last !== first) steps.push({ timestamp: last.timestamp, label: "Last recorded event", service: last.service });
  }
  return steps.length > 5 ? [...steps.slice(0, 4), steps[steps.length - 1]] : steps;
}
