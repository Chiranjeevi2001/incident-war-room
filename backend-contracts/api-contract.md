# V1 investigation HTTP contract

Base path `/api/v1`. Examples use illustrative IDs, not IDs returned by the current pilot. Times are ISO 8601 with an explicit offset. Backend storage and comparisons use UTC; windows are `[start, end)`.

## Common rules

- JSON, `Content-Type: application/json`. The current controlled demo has no authentication and uses a configured demo principal. The backend derives allowed datasets, services, environments and roles from trusted server-side policy, never from the request or LLM. Do not expose it to an untrusted network until authentication is added.
- `investigation_id` is a server-generated opaque ID. `dataset_id` identifies one immutable READY evidence snapshot; IDs for chunks/events are meaningful only together with that dataset. Avoid exposing bucket internals to callers without permission.
- Searches and follow-ups are constrained by the same authorization and trusted server-side limits. The proposed maximum window is 360 minutes; choose a smaller policy when needed. Aware timestamps, `start < end`, and window duration are mandatory. Server policy cannot be enlarged by user input.
- Mutating requests require a client-generated `Idempotency-Key` scoped by authenticated principal and endpoint. Reuse with the same canonical request returns the original outcome; reuse with a different body returns `409`. Retention period and storage implementation are deployment decisions.
- Paused-state mutations use optimistic concurrency: include the current integer `expected_revision`. The server atomically validates status, revision and action, records the decision and resumes the matching thread. A stale or duplicate action returns `409` (except an idempotent replay). Increment `revision` whenever persisted state changes.
- Async API returns a resource, not a fabricated immediate diagnosis. Poll status for V1. SSE can be added without changing the investigation contract. Redact internal exceptions and secrets; include a request ID for troubleshooting.

## Lifecycle

```text
queued -> investigating -> awaiting_clarification -> investigating
                        -> awaiting_remediation_review -> investigating | awaiting_report_review
                        -> awaiting_solution -> awaiting_runbook_approval | awaiting_report_review
                        -> awaiting_runbook_approval -> awaiting_report_review
                        -> awaiting_report_review -> completed
                        -> failed | cancelled
```

The Scribe produces a report after a supported RCA/review, a runbook gap, or an inconclusive search. `awaiting_solution` is optional: a user may skip supplying a solution. A no-runbook solution is a human proposal, not an approved runbook. If a retry or revision budget is exhausted, return the current evidence and unknowns. No V1 endpoint performs remediation.

**Status vs outcome:** `status` represents lifecycle; once terminal, `outcome` is `supported`, `insufficient_evidence`, `failed`, or `cancelled`. A `supported` conclusion is a verified hypothesis, not proof of causation. Review and report statuses live in their own objects. `revision` is a concurrency token, not the investigation retry counter.

## 1. Start an investigation

`POST /investigations` — requires `Idempotency-Key`. Successful response: `202 Accepted`, `Location: /api/v1/investigations/{investigation_id}`.

```json
{
  "question": "Why did payments fail around 2 a.m.?",
  "dataset_id": "<ready-dataset-id>",
  "incident_time": "2026-12-15T02:00:00+05:30",
  "timezone": "Asia/Kolkata",
  "service_hint": "payments-svc",
  "environment": "demo"
}
```

`question` and `dataset_id` are required; other fields may be omitted. Do not guess an ambiguous date or timezone: create the investigation and transition to clarification. Validate supplied service and time; do not expose the answer key to the investigator.

```json
{
  "investigation_id": "inv-example-001",
  "dataset_id": "<ready-dataset-id>",
  "status": "queued",
  "outcome": null,
  "revision": 1,
  "created_at": "2026-12-15T05:00:00Z"
}
```

`202` means accepted, not that retrieval or RCA succeeded. An unknown dataset, unauthorized dataset or unsupported environment must not be silently substituted. Where existence disclosure matters, return the same not-found response for unauthorized and unknown resources.

## 2. Get status, progress and result

`GET /investigations/{investigation_id}` → `200`.

```json
{
  "investigation_id": "inv-example-001",
  "dataset_id": "<ready-dataset-id>",
  "status": "awaiting_remediation_review",
  "outcome": null,
  "revision": 8,
  "stage": "engineer_review",
  "progress_message": "An applicable runbook is ready for review.",
  "requested_scope": {
    "incident_time": "2026-12-15T02:00:00+05:30",
    "timezone": "Asia/Kolkata",
    "service_hint": "payments-svc"
  },
  "effective_scope": {
    "window": {"start": "2026-12-15T01:45:00+05:30", "end": "2026-12-15T02:15:00+05:30"},
    "services": ["api-gateway", "payments-svc", "fraud-svc", "deploy-svc"]
  },
  "coverage": {"status": "complete_for_requested_scope", "warnings": []},
  "investigation_round": 0,
  "max_deeper_rounds": 2,
  "clarification": null,
  "hypotheses": [],
  "skeptic_review": null,
  "remediation": {"proposal_id": "prop-example-001", "runbook_id": "RB-07", "version": null, "status": "pending_review"},
  "report": {"report_id": null, "status": "not_started"},
  "updated_at": "2026-12-15T05:01:00Z"
}
```

The example omits intermediate result details to keep it readable; actual responses use the models in [evidence](evidence-contract.md) and [graph](graph-contract.md). Evidence and report content can be served on dedicated endpoints to avoid repeatedly transmitting large payloads. `stage` is an allowlisted display label, not raw prompts or internal chain-of-thought. The client supplies polling frequency; avoid promising live node-start events from `updates` alone. `coverage.status` is `complete_for_requested_scope`, `partial`, or `unknown`, based on trustworthy dataset metadata, not the absence of returned events. A partial/unknown coverage response includes warnings and must not be reported as a confirmed absence of an incident.

`GET /investigations/{investigation_id}/evidence?cursor=<opaque>&limit=50` returns an authorized page of exact `EventEvidence` objects. Cursor pagination is bound to investigation, principal, dataset and filters; `limit` is server-capped. Evidence must be reauthorized on each read. To avoid confusion, ranked evidence groups and investigation leads are internal by default; do not expose raw vectors.

An example evidence page:

```json
{
  "investigation_id": "inv-example-001",
  "dataset_id": "<ready-dataset-id>",
  "items": [
    {
      "dataset_id": "<ready-dataset-id>",
      "event_id": "<actual-event-id>",
      "timestamp": "2026-12-15T01:58:04.000+05:30",
      "service": "deploy-svc",
      "level": "INFO",
      "trace_id": "<actual-trace-id>",
      "message": "Applied fraud scoring database pool configuration",
      "fields": {"target":"fraud-svc","setting":"db_pool_max","previous":50,"current":5},
      "source_ref": {"source_id":"<source-id>","object_key":"synthetic/payloom/deploy-svc/2026-12-15_log.jsonl","line_number":123,"etag":"<etag>","version_id":null}
    }
  ],
  "next_cursor": null,
  "truncated": false
}
```

The line number and identifiers above are placeholders. Actual results use source records from the pinned dataset. Before adding `object_key` or source metadata to an external response, enforce the caller's disclosure policy.

### Shared nested response objects

These proposed shapes apply wherever fields are populated; `null` means not yet available, while `[]` means the step ran and returned none.

```json
{
  "hypotheses": [{
    "hypothesis_id": "hyp-example-001",
    "summary": "The fraud-service pool reduction is a likely cause of timeouts.",
    "supporting_event_ids": ["<event-id-1>", "<event-id-2>"],
    "contradicting_event_ids": [],
    "unknowns": ["The total number of affected transactions is not yet confirmed."],
    "confidence": "medium",
    "confidence_reason": "The configuration change preceded the pool errors."
  }],
  "skeptic_review": {
    "verdict": "supported",
    "reason": "The available event sequence supports the hypothesis, subject to the unknowns.",
    "missing_evidence": ["Confirmed affected transaction count"],
    "alternative_explanations": [],
    "suggested_next_search": null
  },
  "remediation": {
    "proposal_id": "prop-example-001",
    "runbook_id": "RB-07",
    "version": null,
    "title": "Roll back last config change",
    "service": "fraud-svc",
    "risk": "low",
    "reason": "A relevant configuration change preceded pool exhaustion.",
    "status": "pending_review",
    "review": null
  }
}
```

`hypothesis_id` and proposal IDs are API-generated, not pilot evidence IDs. A verdict of `supported` requires citation resolution **and** a support assessment; neither guarantees causality. `confidence` is a qualitative label. The existing catalog has no version or procedural sections, so `version` is `null` until a versioned catalog is implemented. Before treating a catalog item as approved, agree how approval is represented and verified.

## 3. Submit clarification

`POST /investigations/{investigation_id}/clarifications` — `Idempotency-Key`, only when `status=awaiting_clarification`.

```json
{
  "expected_revision": 3,
  "response": "The failures started on 15 December 2026 at 02:00 Asia/Kolkata."
}
```

`202` returns the updated resource ID, `status` and `revision`; the graph resumes with the existing thread. Server rechecks access and validates any extracted values before searching. A clarification is not permission to broaden access. The pause and resume share the same thread ID and use a persistent checkpointer.

## 4. Review an approved-runbook proposal

`POST /investigations/{investigation_id}/remediation-reviews` — `Idempotency-Key`, authorized reviewer only, when `status=awaiting_remediation_review`.

```json
{
  "expected_revision": 8,
  "proposal_id": "prop-example-001",
  "decision": "changes_requested",
  "comment": "Please show the preconditions for the demo environment."
}
```

`decision` is `approved`, `rejected`, or `changes_requested`; `comment` is required for `changes_requested`. Server identifies the reviewer from authentication, verifies the proposal ID/version and current policy, and stores reviewer, timestamp, proposal snapshot and decision. `202` returns the updated investigation resource. `approved` records a decision; it does **not** execute a command. A request for changes re-enters runbook selection, revalidates policy and pauses again, bounded by a server-controlled revision budget. On exhaustion, record the unresolved outcome and continue to the report.

## 5. Record a solution for a runbook gap

`POST /investigations/{investigation_id}/solutions` — `Idempotency-Key`, only when `status=awaiting_solution` and authorized.

```json
{
  "expected_revision": 10,
  "action": "provide",
  "text": "Restore the previously approved pool configuration after checking the current deployment."
}
```

`action` is `provide` or `skip`; `text` is required for `provide` and omitted for `skip`. `202` records the human-supplied proposal and proceeds to `awaiting_runbook_approval`. The approval prompt includes the exact proposed procedure. It does not attest correctness or execute an action.

## 6. Approve publication of a runbook

`POST /investigations/{investigation_id}/runbook-publications` — `Idempotency-Key`, only when `status=awaiting_runbook_approval`. Include the current `expected_revision` and `decision` (`approve` or `reject`).

```json
{"expected_revision": 11, "decision": "approve"}
```

Approval appends the exact supplied procedure to `syntheticDataGenerator/data/runbooks.json`, keyed by a deterministic runbook ID so a resumed checkpoint cannot append duplicates. The entry records the configured principal and UTC approval time, status `approved`, and risk `unassessed`. Rejection leaves the catalog unchanged. The investigation then continues to report review. The demo principal is not proof of user identity; authenticated attribution is deferred to the auth integration.

## 7. Report generation and review

`GET /investigations/{investigation_id}/report` → report ID, status (`not_started`, `draft`, `approved`, `rejected`) and report content when available. Scribe uses cited evidence, caveats, runbook status and the recorded human decision. It never claims a fix was executed without independent authorized evidence.

```json
{
  "investigation_id": "inv-example-001",
  "report_id": "report-example-001",
  "status": "draft",
  "summary": "Payment requests timed out following fraud-service pool exhaustion.",
  "timeline_event_ids": ["<event-id-1>", "<event-id-2>"],
  "hypothesis_ids": ["hyp-example-001"],
  "unknowns": ["The total affected transaction count is not confirmed."],
  "runbook_status": "approved_by_engineer",
  "remediation_executed": "unknown",
  "reviewer": null,
  "reviewed_at": null
}
```

`runbook_status` can reflect `not_proposed`, `no_applicable_runbook`, `pending_review`, `approved_by_engineer`, or `rejected_by_engineer`; this is distinct from catalog approval. `remediation_executed` is `unknown` unless separately substantiated; V1 does not execute it. Real report content and detailed per-claim citations should remain linked to authorized evidence IDs.

`POST /investigations/{investigation_id}/report-reviews` — `Idempotency-Key`, authorized reviewer, `status=awaiting_report_review`.

```json
{
  "expected_revision": 14,
  "report_id": "report-example-001",
  "decision": "approve",
  "edited_text": null,
  "comment": null
}
```

`decision` is `approve`, `edit_and_approve`, or `reject`; `edited_text` is required only for `edit_and_approve`. Recheck citations and flag unsupported edits before accepting a revised report; do not silently treat edits as verified. `200` returns the finalized report status and new investigation revision. Approved reports are saved; external publication is out of scope.

Graph integration note: `edit_and_approve` currently pauses for a second confirmation after checking the submitted (or existing) cited event IDs against the timeline and source store. It presents the edited text with an explicit warning that the claims have not been independently verified. The API/UI must expose this pause and accept confirm or cancel against the same report ID. A confirmed edit receives a new report ID; cancellation returns to report review. The HTTP endpoint and its status/revision semantics remain to be implemented.

## 8. Error envelope

All failures use a consistent sanitized shape. `details` contains field-level explanations only where safe.

```json
{
  "error": {
    "code": "INVALID_TIME_WINDOW",
    "message": "The end time must be after the start time.",
    "details": {"field": "window"},
    "request_id": "req-example-001"
  }
}
```

| HTTP | Example codes | Behavior |
| --- | --- | --- |
| 400 | `INVALID_REQUEST`, `INVALID_TIME_WINDOW`, `WINDOW_TOO_LARGE` | Correct request; no graph search. |
| 401 / 403 | `UNAUTHENTICATED`, `FORBIDDEN` | Fail closed; avoid resource enumeration. |
| 404 | `NOT_FOUND` | Unknown or intentionally concealed resource. |
| 409 | `REVISION_CONFLICT`, `INVALID_STATE`, `IDEMPOTENCY_CONFLICT` | Refresh status or use a new key as appropriate. |
| 422 | `INVALID_SERVICE`, `INVALID_TIMESTAMP` | Invalid structured value. |
| 429 | `RATE_LIMITED` | Return `Retry-After` if applicable. |
| 503 | `EVIDENCE_UNAVAILABLE`, `MODEL_UNAVAILABLE` | Do not invent results; distinguish failure from insufficient evidence. |

Individual background failures set `status=failed` with a safe error code retrievable from the investigation; they are not turned into a successful `insufficient_evidence` outcome. `cancelled` is reserved for a future cancellation operation, which is not defined in V1.
