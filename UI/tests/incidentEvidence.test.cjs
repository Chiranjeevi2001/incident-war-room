const { test } = require("node:test");
const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { resolve } = require("node:path");
const { transformSync } = require("esbuild");

const source = readFileSync(
  resolve(__dirname, "../src/incidentEvidence.ts"),
  "utf8",
);
const { code } = transformSync(source, { loader: "ts", format: "esm" });
const projection = import(
  "data:text/javascript;base64," + Buffer.from(code).toString("base64")
);

test("request outcomes distinguish authorization, exhausted retries and later recovery", async () => {
  const { requestOutcome, requestStep, deriveIncident } = await projection;
  const auth = record("a", 1, "payments-svc", "authorized");
  const retry = record("b", 2, "ledger-svc", "write_retry", {retry_in_ms:400});
  const failed = record("c", 3, "ledger-svc", "ledger_write_retry_exhausted", {attempt:3, payment_id:"p"});
  const posted = record("d", 4, "ledger-svc", "write_committed");
  assert.equal(deriveIncident([failed], true).groups.length, 1);
  assert.match(requestOutcome([auth]), /unknown/);
  assert.match(requestStep(retry), /400 ms/);
  assert.match(requestStep(failed), /3 attempts/);
  assert.match(requestOutcome([auth, retry, failed]), /authorized, but the ledger write failed/);
  assert.match(requestOutcome([auth, retry, failed, posted]), /recorded in the ledger/);
});

function record(id, second, service, event, fields = {}, options = {}) {
  return {
    id,
    event_id: "source-" + id,
    dataset_id: "incident",
    service,
    timestamp: new Date(Date.UTC(2026, 11, 15, 0, 0, second)).toISOString(),
    trace_id: "payment_a",
    source: service + ".jsonl",
    line: second + 1,
    level: "INFO",
    message: event,
    relation: "observation",
    fields: { event, ...fields },
    ...options,
  };
}

const change = record(
  "C",
  1,
  "deploy-svc",
  "config_applied",
  { target: "fraud-svc", setting: "db_pool_max", previous: 60, current: 4 },
  { trace_id: "deployment" },
);
const failure = record(
  "F",
  6,
  "fraud-svc",
  "pool_exhausted",
  { pool_max: 4 },
  { level: "ERROR" },
);
const timeout = record(
  "T",
  9,
  "payments-svc",
  "fraud_score_timeout",
  {},
  { level: "WARN" },
);
const gateway = record(
  "G",
  12,
  "api-gateway",
  "upstream_timeout",
  { status: 504 },
  { level: "ERROR" },
);
const metric = record(
  "M",
  14,
  "api-gateway",
  "gateway_504_spike",
  { baseline_pct: 0.1, observed_pct: 4.1 },
  { trace_id: "measurement" },
);

test("sorts and cites real request events; deployment and impact remain independent", async () => {
  const { deriveIncident } = await projection;
  const intake = record("A", 4, "api-gateway", "checkout_started");
  const result = deriveIncident([
    gateway,
    failure,
    metric,
    change,
    intake,
    timeout,
    failure,
  ]);
  assert.deepEqual(result.groups, [
    { traceId: "payment_a", events: [intake, failure, timeout, gateway] },
  ]);
  assert.deepEqual(result.trigger, { change, failure, timeout, gateway });
  assert.deepEqual(result.impact, [metric]);
  assert.deepEqual(result.standalone, []);
});

test("separates interleaved, case-distinct traces, other datasets, and unlinked observations", async () => {
  const { deriveIncident } = await projection;
  const secondTrace = {
    ...timeout,
    trace_id: "PAYMENT_A",
    id: "other-trace",
    event_id: "other-trace",
  };
  const a = { ...timeout, dataset_id: "other" };
  const b = { ...gateway, dataset_id: "other" };
  const missing = {
    ...failure,
    trace_id: null,
    id: "unlinked",
    event_id: "unlinked",
  };
  const malformed = {
    ...gateway,
    trace_id: " payment_a",
    id: "invalid",
    event_id: "invalid",
  };
  const unknownDataset = { ...gateway, dataset_id: undefined };
  // Immutable IDs may repeat across snapshots, but never alias the other snapshot's source.
  const result = deriveIncident([
    failure,
    secondTrace,
    gateway,
    a,
    b,
    missing,
    malformed,
    unknownDataset,
  ]);
  assert.equal(result.groups.length, 2);
  assert.deepEqual(
    result.groups.map((g) => g.events.map((e) => e.dataset_id)),
    [
      ["incident", "incident"],
      ["other", "other"],
    ],
  );
  assert.deepEqual(
    new Set(result.standalone),
    new Set([secondTrace, missing, malformed, unknownDataset]),
  );
  assert.equal(result.trigger, null);
});

test("requires the setting, observed cap, temporal order, authorization scope and a failed outcome", async () => {
  const { deriveIncident } = await projection;
  const lead = (rows) => deriveIncident(rows).trigger;
  const fmt = (e, extra) => ({ ...e, fields: { ...e.fields, ...extra } });
  for (const altered of [
    [fmt(change, { previous: 1 }), failure, timeout, gateway],
    [fmt(change, { current: 9 }), failure, timeout, gateway],
    [fmt(change, { target: "ledger-svc" }), failure, timeout, gateway],
    [{ ...change, dataset_id: "another" }, failure, timeout, gateway],
    [
      {
        ...change,
        timestamp: new Date(
          Date.parse(failure.timestamp) - 901000,
        ).toISOString(),
      },
      failure,
      timeout,
      gateway,
    ],
    [change, failure, { ...timeout, timestamp: gateway.timestamp }, gateway],
    [change, failure, { ...timeout, trace_id: "other" }, gateway],
    [change, failure, timeout, fmt(gateway, { status: 200 })],
    [
      change,
      failure,
      timeout,
      gateway,
      record("done", 15, "payments-svc", "payment_completed"),
    ],
    [
      change,
      failure,
      timeout,
      gateway,
      {
        ...fmt(change, { current: 20 }),
        id: "newer",
        event_id: "newer",
        timestamp: new Date(Date.parse(failure.timestamp) - 1000).toISOString(),
      },
    ],
    [
      change,
      failure,
      timeout,
      gateway,
      { ...fmt(change, { current: 20 }), id: "conflict", event_id: "conflict" },
    ],
  ])
    assert.equal(lead(altered), null);
});

test("returns a plain evidence view for an empty result or single observation", async () => {
  const { deriveIncident } = await projection;
  assert.deepEqual(deriveIncident([]), {
    groups: [],
    trigger: null,
    impact: [],
    standalone: [],
    traceRefs: [],
  });
  assert.deepEqual(deriveIncident([failure]).standalone, [failure]);
});

test("shows IDs from single records, scopes repeated IDs to each dataset and retains the separate change trace", async () => {
  const { deriveIncident } = await projection;
  const other = { ...failure, dataset_id: "another", id: "other" };
  const noTrace = { ...gateway, trace_id: null };
  const result = deriveIncident([gateway, change, failure, other, noTrace]);
  assert.equal(result.traceRefs.length, 3);
  assert.ok(result.traceRefs.includes(change));
  assert.ok(result.traceRefs.includes(failure));
  assert.ok(result.traceRefs.includes(other));
  assert.deepEqual(deriveIncident([noTrace]).traceRefs, []);
});

test("report highlights keep actual timestamps, collapse repeats and retain recovery", async () => {
  const { timelineSummary } = await projection;
  const events = [
    record("A", 1, "db-proxy", "primary_failover"),
    record("B", 2, "ledger-svc", "ledger_write_retry_exhausted"),
    record("C", 3, "ledger-svc", "ledger_write_retry_exhausted"),
    record("D", 4, "db-proxy", "primary_available"),
  ];
  const steps = timelineSummary(events);
  assert.deepEqual(steps.map(s => s.timestamp), [events[0], events[1], events[3]].map(e => e.timestamp));
  assert.match(steps[2].label, /accepted writes/);
  assert.deepEqual(timelineSummary([]), []);
  assert.equal(timelineSummary([record("Z", 5, "other", "unknown")]).length, 1);
});
