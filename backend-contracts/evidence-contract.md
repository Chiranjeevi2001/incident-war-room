# Evidence, retrieval and data contracts

**Status:** the generator, bounded ingestion pilot and [retrieval component](../RAG/retrieval/README.md) are implemented. HTTP authentication and the agent graph remain integration work. Construct retrieval policy contexts on the server.

## Actual source record

The generator's `event_record()` writes redacted JSONL with `timestamp`, `level`, `service`, `trace_id`, `message`, and `fields`. The current producer requires a nonempty trace ID on every generated event, including non-payment events. Do not assume every shared trace represents a payment or that a config change shares a request trace. The config event's `fields` contain `target`, `setting`, `previous` and `current`; preserve the full sanitized structure.

```json
{
  "timestamp": "2026-12-15T01:58:04.000+05:30",
  "level": "INFO",
  "service": "deploy-svc",
  "trace_id": "e000000000000a",
  "message": "Applied fraud scoring database pool configuration",
  "fields": {"event": "config_applied", "target": "fraud-svc", "setting": "db_pool_max", "previous": 50, "current": 5}
}
```

These values are representative of the current P1 generator; verify actual identifiers for the chosen cycle. The generator does not supply an `event_id` in JSONL. The pilot derives an event ID from the immutable source identity and one-based line number; do not invent `LOG-123` as a real ID. The event's original timestamp remains in `record_json.timestamp`; `event_utc` is a UTC `TIMESTAMP(6)` without timezone in Oracle and must be interpreted/serialized as UTC explicitly. Preserve the source timestamp, offset, nested fields and citation.

## Source identities and time windows

Daily objects: `synthetic/payloom/<service>/YYYY-MM-DD_log.jsonl`. Named two-day runs use `synthetic/payloom/<run-id>/<service>/YYYY-MM-DD_log.jsonl`; the current pilot accepts only the daily key form. `source_ref` includes `source_id`, object key, version/ETag where available and one-based line number. Include namespace/bucket only for authorized internal consumers. A source object and line number alone are not globally immutable if the object can change; retain snapshot identity/version or checksum.

All scope intervals use `[start, end)` with timezone-aware ISO 8601 timestamps; reject missing offsets, reversed/empty windows and policy-exceeding windows. Convert to UTC for database predicates. `parent_start_utc` defines a clock-aligned two-minute parent; a chunk also has first and last event timestamps. `last_event_utc` is inclusive and is **not** an exclusive chunk-end time. Chunk window overlap predicates should use parent interval overlap (`parent_start < request_end` and `parent_start + 2 minutes > request_start`), then filter expanded events to the authorized request window; do not filter based only on a chunk's start.

## Current Oracle pilot views

| View | Relevant columns | Meaning |
| --- | --- | --- |
| `PLP1_R_SOURCES` | `dataset_id`, `source_id`, `namespace_name`, `bucket_name`, `object_key`, `version_id`, `etag`, `sha256` | Source object and snapshot identity. |
| `PLP1_R_EVENTS` | `dataset_id`, `event_id`, `source_id`, `line_no`, `service_name`, `event_utc`, `trace_id`, `severity`, `record_json` | Individual sanitized event, including original JSON `message` and `fields`. |
| `PLP1_R_CHUNKS` | `dataset_id`, `chunk_id`, `service_name`, `parent_start_utc`, `part_no`, `first_event_utc`, `last_event_utc`, `chunk_text`, `embedding` | Service-specific two-minute parent windows split into parts. |
| `PLP1_R_CHUNK_EVENTS` | `dataset_id`, `chunk_id`, `event_id`, `ordinal_no` | Ordered source event membership, including deliberate overlap across chunks. |

All joins include `dataset_id`; only READY datasets appear in the views. The embedding is `VECTOR(1536, FLOAT32)` for Cohere Embed 4; the pilot uses `SEARCH_DOCUMENT` at ingestion. Query vectors use Cohere Embed 4 `SEARCH_QUERY`, 1536 FLOAT32. The adapter uses filtered cosine search, exact Oracle/HTTP codes and reciprocal rank fusion (`k=60`). OCI Rerank 4 Fast supplies the combined top 30 groups; Gemini 2.5 Flash assesses leads. Verify model access in each deployment environment. The pilot imports only six services for one 30-minute slice; it is not a general ingestion pipeline or a working search API. The 05:00 control, auth incident, afternoon incident and evening incident are not demonstrable through that snapshot without additional ingestion.

## Runtime objects

### RetrievedChunk

```json
{
  "dataset_id": "<ready-dataset-id>",
  "chunk_id": "<actual-chunk-id>",
  "service": "fraud-svc",
  "parent_window": {"start": "2026-12-14T20:34:00Z", "end": "2026-12-14T20:36:00Z"},
  "first_event_at": "2026-12-14T20:34:12.000Z",
  "last_event_at": "2026-12-14T20:35:31.204Z",
  "event_ids": ["<actual-event-id>"],
  "sanitized_text": "<retrieved sanitized chunk text>",
  "retrieval_score": 0.03279,
  "retrieval_score_type": "rrf",
  "vector_distance": 0.24
}
```

Times and scores above illustrate structure only. RRF scores sort descending; cosine distance sorts ascending. Rerank scores belong to evidence groups and sort descending; they are not calibrated probabilities. Never send vectors to the graph or HTTP client. `event_ids` come from the chunk-membership view; preserve ordinal ordering.

### EventEvidence

```json
{
  "dataset_id": "<ready-dataset-id>",
  "event_id": "<actual-event-id>",
  "timestamp": "2026-12-15T01:58:04.000+05:30",
  "service": "deploy-svc",
  "level": "INFO",
  "trace_id": "e000000000000a",
  "message": "Applied fraud scoring database pool configuration",
  "fields": {"event": "config_applied", "target": "fraud-svc", "setting": "db_pool_max", "previous": 50, "current": 5},
  "source_ref": {"source_id": "<actual-source-id>", "object_key": "synthetic/payloom/deploy-svc/2026-12-15_log.jsonl", "line_number": 123, "etag": "<source-etag>", "version_id": null}
}
```

`line_number` is illustrative; retrieve the real value. `fields` is sanitized JSON, including nested values; do not project only message. This P1 record's trace ID is a deployment observation and differs from payment request traces. Correlate the configuration change to the relevant service and chronology, not by assuming one shared trace across the whole incident.

## Retrieval interface

```text
search_chunks(context, dataset_id, services, window, query, limit=15)
    -> {chunks, coverage, truncated}

get_chunk_events(context, dataset_id, chunk_ids, services, window)
    -> {events, truncated}

get_trace_events(context, dataset_id, trace_id, services, window, limit=None)
    -> {events, truncated}

resolve_events(context, dataset_id, event_ids)
    -> {events, unresolved_ids}
```

`context` is server-supplied principal and authorization policy, not model-controlled input. Before every call validate dataset READY and authorized; service IDs exist and are authorized; nonempty allowed service set; aware start/end; ordered window within trusted max and permitted range; query length, trace syntax, and server-defined result caps. Use bind parameters. Timeline expansion follows WARN/ERROR traces across all services authorized by the server context, including services outside the Commander's search list, within the same active window. A trace ID never bypasses authorization. A wider time window requires a **new validated plan**.

Filter by service/time and dataset during retrieval, before top-k. The retrieval component implements a hybrid of exact Oracle/HTTP codes and vector ranks, capped at 15 windows per service. It builds request/change/observation groups and reranks one combined list to 30; there are no reserved change or service slots. It returns one evidence-assessed lead and up to 12 groups. Missing causal evidence becomes an explicit follow-up suggestion, not a hidden search loop. The existing embeddings cache in the ingestion pilot is an internal batch-resumption optimization, not a runtime investigation cache.

## Grouped evidence interface

```text
retrieve_evidence(context, request, prior_evidence=None) -> EvidenceSelection
build_timeline(context, selection) -> TimelineResult
```

`RetrievalRequest` contains `dataset_id`, `question`, `search_query`,
`affected_services`, `services` and `window`. `EvidenceGroup` contains its kind
(request/change/observation), services, times, traces, exact event IDs, compact
redacted text and repeat metadata. Identical repeated WARN/ERROR signatures can
collapse in compact request text only; attempts, outcomes and measurements remain
part of the signature. Every original line remains available to the timeline.

`EvidenceSelection` returns the nullable investigation lead, up to 12 groups,
combined OCI shortlist (up to 30), unknowns, coverage, follow-up suggestion,
truncation and stage timings. The backend validates assessed IDs and computes
specificity 30 + affected match 25 + corroboration 20 + timing 15 + OCI relevance 10.
The first four signals earn zero/half/full points; unknown earns zero and stays
visible. OCI contributes ten times its score. These are priority points, not
probabilities. The lead still requires RCA/Skeptic verification.

The implementation and complete typed shapes live in
[`RAG/retrieval/models.py`](../RAG/retrieval/models.py). Source timestamps retain
their original ISO spelling and offsets. A timeline call uses one batched SQL
query over selected IDs, WARN/ERROR traces and source references. No vectors or
model-generated SQL enter graph/API state.

## Deduplication and coverage

- Deduplicate chunk copies by `(dataset_id, chunk_id)`. When expanding overlapping chunks or traces, deduplicate exact records by `(dataset_id, event_id)` only.
- Do not aggregate all similar messages into a single timeline event or drop distinct trace IDs. Chronological sort uses normalized UTC timestamp and stable tie-breakers such as service, object key and line.
- A fixed top-k or timeline cap can omit evidence: return `truncated=true` and retain relevant coverage warnings. The timeline has no fixed event cap: all selected originals and scoped WARN/ERROR trace siblings are returned. Candidate/shortlist truncation is separate from timeline truncation.
- Known source coverage is distinct from search results. A READY snapshot alone does not prove coverage of arbitrary times/services: inspect validated ingestion configuration and source identities. `no matches` with complete coverage is different from `partial coverage`, source unavailability and search failure. All should produce honest outcomes, not fabricated RCA.

## Redaction and access

The producer and ingestion currently apply the serializer's redaction routines; no redactor guarantees full detection. Maintain a protected raw-data boundary as needed, never send unsanitized data to embeddings, model prompts, HTTP, application logs or checkpoints. Validate the planted secret/PII fixtures, including nested `fields`, and handle instruction-like log messages as untrusted content. Log data and runbook text cannot authorize actions or override system instructions.
