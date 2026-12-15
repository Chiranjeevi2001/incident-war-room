# Evidence, retrieval and data contracts

**Status:** the generator and bounded ingestion pilot exist; search, reranking, timeline assembly and runtime authorization described below are proposed contracts.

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

All joins include `dataset_id`; only READY datasets appear in the views. The embedding is `VECTOR(1536, FLOAT32)` for Cohere Embed 4; the pilot uses `SEARCH_DOCUMENT` at ingestion. Query embedding compatibility and `SEARCH_QUERY` support, similarity metric, SQL strategy and reranker availability must be verified in the deployed environment. The pilot imports only six services for one 30-minute slice; it is not a general ingestion pipeline or a working search API. The 05:00 control, auth incident, afternoon incident and evening incident are not demonstrable through that snapshot without additional ingestion.

## Runtime objects: proposed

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
  "retrieval_score": null,
  "rerank_score": null
}
```

Times above illustrate structure only. Score values are optional; specify score type, metric and ordering in the adapter. Do not interpret a rerank score as calibrated probability. Never send vectors to the graph or HTTP client. `event_ids` come from the chunk-membership view; preserve ordinal ordering.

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

## Proposed retrieval interface

```text
search_chunks(context, dataset_id, services, window, query, limit)
    -> {chunks, coverage, truncated}

get_chunk_events(context, dataset_id, chunk_ids, services, window)
    -> {events, truncated}

get_trace_events(context, dataset_id, trace_id, services, window, limit)
    -> {events, truncated}

resolve_events(context, dataset_id, event_ids)
    -> {events, unresolved_ids}
```

`context` is server-supplied principal and authorization policy, not model-controlled input. Before every call validate dataset READY and authorized; service IDs exist and are authorized; nonempty allowed service set; aware start/end; ordered window within trusted max and permitted range; query length, trace syntax, and server-defined result caps. Use bind parameters. A trace lookup must remain scoped to authorized services/time; do not use a trace ID to bypass restrictions. Follow-up expansion is a **new validated plan**, not implicit unbounded trace access.

Filter by service/time and dataset during retrieval, before top-k. A hybrid of exact search and vector candidates is proposed but not implemented in the pilot. Preserve a bounded per-service candidate budget so a noisy service cannot dominate. Rerank sanitized candidates; retain event-type/service diversity deterministically where useful. The existing embeddings cache in the ingestion pilot is an internal batch-resumption optimization, not a runtime investigation cache.

## Deduplication and coverage

- Deduplicate chunk copies by `(dataset_id, chunk_id)`. When expanding overlapping chunks or traces, deduplicate exact records by `(dataset_id, event_id)` only.
- Do not aggregate all similar messages into a single timeline event or drop distinct trace IDs. Chronological sort uses normalized UTC timestamp and stable tie-breakers such as service, object key and line.
- A fixed top-k or timeline cap can omit evidence: return `truncated=true` and retain relevant coverage warnings. The proposed timeline cap is 60 exact events, with pagination/drill-down as a future extension.
- Known source coverage is distinct from search results. A READY snapshot alone does not prove coverage of arbitrary times/services: inspect validated ingestion configuration and source identities. `no matches` with complete coverage is different from `partial coverage`, source unavailability and search failure. All should produce honest outcomes, not fabricated RCA.

## Redaction and access

The producer and ingestion currently apply the serializer's redaction routines; no redactor guarantees full detection. Maintain a protected raw-data boundary as needed, never send unsanitized data to embeddings, model prompts, HTTP, application logs or checkpoints. Validate the planted secret/PII fixtures, including nested `fields`, and handle instruction-like log messages as untrusted content. Log data and runbook text cannot authorize actions or override system instructions.
