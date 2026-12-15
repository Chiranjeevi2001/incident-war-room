# Incident War Room: proposed V1 backend contracts

**Status: draft for team review, not an implemented API.** This folder defines proposed boundaries between the API, investigation graph, evidence retrieval, review workflow and persistence. It does not implement a backend or frontend. Names, limits and endpoint shapes marked proposed require team agreement.

## Documents

1. [HTTP API and lifecycle](api-contract.md) — requests, responses, progress, clarification, review, reports and errors.
2. [Evidence and retrieval](evidence-contract.md) — generator-to-Oracle mappings, chunks, events, scope and citations.
3. [Graph and agent handoffs](graph-contract.md) — state, node contracts, retries, runbooks, Scribe and checkpointing.
4. [Integration and acceptance](integration-contract.md) — ownership boundaries, deployment, security, evaluation and open decisions.

## What exists today

The executable components are the [synthetic data generator](../syntheticDataGenerator/README.md), [Oracle ingestion pilot](../RAG/ingestion/pilot/README.md) and [grouped retrieval/timeline library](../RAG/retrieval/README.md). The API, application, agents, investigation tools, user-facing workflow and telemetry modules contain descriptions, not implementations. Runbook catalog entries currently contain only `id`, `title`, `risk` and `applies_to`; they are not complete procedural runbooks.

The pilot reads daily objects for **six services** in the **01:45 inclusive–02:15 exclusive IST** window for a selected date. It publishes READY snapshots and four read-only views. Its documented successful snapshot was loaded into Oracle 26ai. General eight-service, 48-hour ingestion and a full agent graph are future work. The retrieval library handles validated date ranges and reports actual snapshot coverage. Do not interpret absence outside the imported coverage as evidence that no incident occurred.

## Design principles

- One current retrieval result list; no parallel-worker reducer. Each retrieval update replaces `candidates`.
- RAG chunks and individual source events are different objects. The timeline contains exact events, not aggregated lookalikes.
- Preserve redacted `message` **and** `fields`; the incident's 50 → 5 config change is in structured fields.
- Every evidence identifier is qualified by `dataset_id`; citations refer to immutable source object identity and one-based line number.
- Search is read-only, time-scoped, service-scoped and authorized. Model output and retrieved content are untrusted.
- A suggested remediation is not executed. If no approved runbook applies, report a gap; a human-supplied solution can become a **draft** pending owner approval.
- Scribe drafts an incident report even when evidence is inconclusive; an authorized engineer reviews the report.
- Oracle 23ai is the intended V1 deployment; verify the actual package and database compatibility. The currently implemented ingestion pilot explicitly targets Oracle 26ai.
- No application cache is required in V1. Checkpointing is persistence for graph pause/resume, not a search cache.

## Recommended implementation order

1. Agree on authenticated principal, dataset selection, coverage and stable IDs.
2. Integrate the implemented read-only evidence adapter over the existing READY-only pilot views; test locally, then in Docker, before Compute deployment.
3. Implement graph state, scope validation, bounded retries and source validation.
4. Add asynchronous HTTP lifecycle and persisted review decisions.
5. Add approved runbook retrieval, Scribe and draft review.
6. Validate end-to-end with the planted P1 case and explicit missing-data cases.
