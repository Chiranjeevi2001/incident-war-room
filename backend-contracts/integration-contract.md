fjjckugbuifthcvkfkrhiivk
# Integration, security and acceptance contract

**Status: retrieval/timeline component implemented; HTTP, graph and review integration remain proposals.** V1 is the backend and investigator interface; this document does not prescribe frontend implementation. No cloud resources are created by this contract.

## Team handoffs

| Boundary | Producer | Consumer | Agreement |
| --- | --- | --- | --- |
| Generated logs | Synthetic-data generator | OCI ingestion | Redacted UTF-8 JSONL, aware millisecond timestamps, eight known service IDs, preserved `fields`, trace IDs and stable source lines. |
| Evidence snapshot | Ingestion pilot | Investigation retrieval | READY-only views, dataset-qualified IDs, UTC database timestamps, exact source identity and chunk-event mapping. |
| Retrieval | Evidence adapter | Graph | Scoped chunks with scores and member IDs; exact events for timeline; coverage/truncation metadata. |
| Graph | Investigation API | API consumers | Persisted lifecycle, reviewable findings, evidence refs and safe status/progress; no model chain-of-thought. |
| Runbook catalog | Catalog owner | Runbook recommender | Current JSON only has ID/title/risk/applies_to; define approval/version/environment/procedure metadata before claiming they exist. |
| Scribe | Graph | Report store and reviewer | Cited draft derived from state, including unknowns and human decision. |
| Review | Authenticated engineer | Graph and audit store | Decision bound to investigation, exact proposal, reviewer and revision; no execution. |

## Current facts that affect the design

1. `syntheticDataGenerator/payloom/events.py` defines the eight services and an Event with `timestamp`, `level`, `service`, `trace_id`, `message`, `fields`. JSON serialization redacts sensitive fields and preserves `fields`.
2. Daily publisher keys use `synthetic/payloom/<service>/<date>_log.jsonl`; named two-day runs add a run ID. The importer currently accepts the daily pattern, not the named-run pattern.
3. The pilot reads `api-gateway`, `db-proxy`, `deploy-svc`, `fraud-svc`, `ledger-svc`, `payments-svc` and 01:45–02:15 IST. It explicitly uses an Ashburn embedding endpoint, Cohere Embed 4 `SEARCH_DOCUMENT`, 1536 FLOAT32 dimensions, two-minute windows, estimated ~800-token chunks and overlap of up to two events. Verify query-mode/model/region availability at implementation.
4. Source rows, exact redacted JSON records and ordered chunk-event membership are exposed through `PLP1_R_SOURCES`, `PLP1_R_EVENTS`, `PLP1_R_CHUNKS`, `PLP1_R_CHUNK_EVENTS` for READY datasets. DB timestamps are UTC; original source timestamps and offsets are in the record JSON.
5. The answer key is for evaluation only. Do not ingest it into retrieval or prompt context. The checked-in seed entries in `runbooks.json` contain only IDs, titles, risk labels and applicable services. Explicitly approved runbook-gap procedures are appended with a procedure, approval status, configured principal and timestamp; risk remains `unassessed`, and there is no version history yet.
6. The current P1 configuration-change message does not embed the old/new values: they are in `fields`. Payment errors share a request trace; the config event is a distinct trace. Event IDs are derived by the ingestion pilot and are not generator-supplied.
7. The implemented pilot documents Oracle 26ai; the agreed architecture calls for 23ai. Do not promise compatibility until the importer, schema DDL, query plan, driver and checkpointer have been tested against the actual target.

## Minimum security boundaries

- Authenticate UI/API clients. Resolve the caller's incident, dataset, environment and service scope server-side. Check permissions on every search, evidence resolution, review, report and draft write.
- Use separate identities for ingestion/writes, read-only evidence retrieval, checkpoint persistence and runbook administration where feasible; provision least privilege in OCI and Oracle. Graph nodes and MCP callers do not receive arbitrary SQL or shell execution permissions.
- Treat source logs, runbooks, user inputs and LLM outputs as untrusted. Redact before persistent model-facing records, vectors, prompts and logs; apply deterministic secret detectors alongside PII redaction and test nested fields. Do not log credentials or raw unredacted fixtures.
- Deterministically enforce time/service/result/retry budgets and approved runbook applicability. Check `event_id` references against authorized source records and assess claim support independently.
- A review `approve` records the engineer's decision; no production execution endpoint exists. Draft runbook publication requires separate owner authorization. Require atomic state transitions and immutable review audit metadata.
- Raw Object Storage files, checkpoints, reports and audit events need access control and retention decisions. Checkpoints may contain conversation/evidence: they are sensitive persisted state, not an automatically disposable cache.

## Availability and recovery

- Every external call has a deadline. Bound retries on retryable transient failures with backoff; do not retry authorization, validation or unsupported-model errors as if transient.
- Persist investigation IDs, state revision, checkpoint `thread_id`, principal association, dataset ID and final decisions. The checkpointer is not automatically an audit log.
- `interrupt` nodes can restart from the beginning when resumed; avoid non-idempotent work before the interrupt. Resume only the authorized incident and exact proposal with the same thread ID. Test stop → restart → resume.
- Deduplicate writes and graph resumes via idempotency keys plus atomic compare-and-set on revision. A repeated review must not generate duplicate decisions, report drafts or catalog entries.
- Cache is not required for V1. If introduced later, authorization and data-version scope must be part of the cache strategy; TTL or eviction must not destroy active checkpoint state.

## Contract acceptance scenarios

| Scenario | Expected result |
| --- | --- |
| Missing incident date/time | `awaiting_clarification`; no search. Resume with same thread after response. |
| Naive timestamp, end before start, or over-limit window | Rejected before query. |
| Unknown/unauthorized service or dataset | Fail closed before lookup; no scope expansion via trace IDs. |
| P1 config event | Structured fields retain `previous=50`, `current=5` and source citation. |
| Same event appears in overlapping chunks | Timeline contains one exact event per `(dataset_id,event_id)`; distinct events and traces remain distinct. |
| Hypothesis cites `MISSING` | Evidence resolution fails; do not present as supported. |
| Two deeper-search rounds exhausted | Finish with findings/unknowns; no additional search. |
| No matching records in incomplete snapshot | Report partial/unknown coverage, not “no incident.” |
| Secret or injected text in fixture | Redact secrets before storage/model; embedded instructions do not drive behavior. |
| No approved runbook | Report gap. Human may offer a solution; optional draft remains unapproved until owner review. |
| Approval repeated or stale | Idempotent replay or revision conflict; no action is executed. |
| Report draft is edited | Revalidate citations/support or surface warnings before approval. |
| Process restarts during review | Resume authorized thread from durable checkpoint; no duplicate decision. |
| OCI or model unavailable | Return/record error or explicit degraded status, not a fabricated RCA. |

Use the existing generator's evaluation key to assess planted incidents **outside** the retrieval corpus. P1 is the only case directly within the currently documented pilot scope; broader evaluation requires importing the corresponding dates, services and windows.

## Decisions before implementation

1. Finalize auth mechanism, roles, dataset access and resource-existence disclosure policy.
2. Determine how API chooses/pins a READY dataset and how import coverage is represented for multiple dates and services.
3. Agree exact JSON schema and versioning for public HTTP errors, event payloads, pagination and request limits.
4. Integrate the implemented Embed 4 query vectors, scoped cosine/exact-code RRF search, Rerank 4 Fast combined top 30 and Gemini 2.5 Flash assessment. Keep weights and source validation deterministic. Failed dependencies remain explicit; do not present mock relevance as measured.

   Implementation note: the current `Agents` graph integrates scoped search, grouping, Rerank 4 Fast and timeline helpers through typed batches. It does not invoke the retrieval library's Gemini assessment: investigation reasoning remains with the OCI managed Analyst and Skeptic agents as required for this project. Candidate, group-shortlist and timeline-selection caps are recorded as warnings separately from source coverage. The API/UI must expose those warnings along with the result.
5. Define approved runbook storage, owner identity, versions, procedures and publish semantics; current catalog has no such fields.
6. Select and test the Oracle checkpointer and schema permissions; validate target 23ai/26ai compatibility and durable review pause/resume.
7. Agree server-side search/retry/review limits and retention for reports, checkpoints and idempotency keys.
8. Confirm whether Scribe and runbook drafting are V1 deliverables or optional demo scope.
