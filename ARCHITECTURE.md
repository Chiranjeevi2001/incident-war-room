# PayLoom architecture and implementation reference

PayLoom is an incident investigation workspace for a synthetic payments platform. It turns a question about an incident into a scoped search, a source-backed timeline, a reviewable root-cause analysis, and a report. A browser and a Codex MCP client can work on the same V1 investigation. An engineer can review a runbook recommendation, propose a missing procedure for publication, and approve or edit the report.

This guide follows the implementation at commit `aa3dabd`. It covers the runnable V1 investigation workflow, the room/session application shipped by Compose, and the shared data pipeline. Examples use synthetic incidents and placeholder IDs.

## Contents

1. [Start here](#1-start-here)
2. [From generated log to queryable dataset](#2-from-generated-log-to-queryable-dataset)
3. [Hybrid search, reranking, and timeline construction](#3-hybrid-search-reranking-and-timeline-construction)
4. [V1 LangGraph investigation](#4-v1-langgraph-investigation)
5. [Follow-ups and conversation memory](#5-follow-ups-and-conversation-memory)
6. [V1 HTTP and browser contracts](#6-v1-http-and-browser-contracts)
7. [MCP integration](#7-mcp-integration)
8. [Storage, recovery, security, and monitoring](#8-storage-recovery-security-and-monitoring)
9. [Room and session application](#9-room-and-session-application)
10. [External service calls](#10-external-service-calls)
11. [Walkthrough, decisions, and verification](#11-walkthrough-decisions-and-verification)

## 1. Start here

```mermaid
flowchart LR
    Gen[Synthetic service log generator] --> Obj[OCI Object Storage JSONL]
    Obj --> Load[Pilot or continuous importer]
    Load --> Embed[Cohere Embed 4 document vectors]
    Load --> Read[(Oracle READY evidence)]
    Embed --> Read
    Browser[React V1 browser] --> HTTP[FastAPI investigation API]
    Codex[Codex] -->|stdio MCP| Bridge[PayLoom FastMCP adapter]
    Bridge -->|loopback HTTP| HTTP
    HTTP --> Worker[Persistent queue worker]
    Worker --> Graph[LangGraph investigation]
    Graph --> Read
    Graph --> Models[OCI Agents and OCI GenAI]
    HTTP --> App[(Oracle application records)]
    Graph --> Check[(Oracle graph checkpoints)]
    Worker --> LS[Optional LangSmith timing telemetry]
    Graph --> Catalog[Runbook catalog JSON]
```

| Entry point | Typical client | Execution and state |
| --- | --- | --- |
| `API.app:app`, V1, normally loopback port 8000 | `UI/dist/v1.html` and PayLoom MCP | Managed OCI agent roles orchestrated in LangGraph. Oracle evidence, Oracle application tables, and Oracle graph checkpoints. |
| `API.local_chat:create_app`, CLI normally loopback port 8765 | Room/session React workspace | SQLite transcripts with a browser owner cookie. Evidence can come from a local excerpt/export, or from shared Oracle retrieval and a team model. This is the backend selected by `compose.yaml` and `API/Dockerfile`. |
| `RAG.ingestion.pilot.pilot` and `RAG.ingestion.full` | Dataset loader | Publish immutable READY snapshots and audit source membership. |
| `RAG.retrieval` | In-process Python callers and acceptance CLI | Shared Oracle search, OCI embedding/reranking, grouping and timeline. Also exports a standalone evidence-assessment workflow used by team retrieval. |

The service map describes which synthetic services call each other. The LangGraph graph describes which **processing step** runs next. A request trace correlates individual source events through `trace_id`. Each represents a different relationship.

**Glossary**

- **Dataset** is a published, pinned snapshot of logs and chunk membership. The dataset ID is part of an event's identity and authorization scope.
- **Event** is one original JSONL record with a one-based source line and normalized structured fields. It retains its original timestamp and can have a request trace ID.
- **Chunk** is a searchable document for one service and two-minute parent window. It has an embedding and membership links to exact events.
- **Group** is the reranking unit, usually a request trace, a change, or an observation. It can gather events across chunks and services.
- **Timeline** is the exact source records expanded from selected groups, checked against scope and ordered. It supplies report citations and the source viewer.
- **Investigation** is the API resource and conversation. A **turn** is a discrete question or follow-up with its own history snapshot. A **thread** is a LangGraph checkpoint identity. A **revision** is the API's concurrency token for a pending human action.

Implementation entry points [V1 entry point](API/app.py), [room entry point](API/local_chat.py), [deployment](compose.yaml), [local setup](LOCAL_SETUP.md), [service map](syntheticDataGenerator/data/service_map.json).

## 2. From generated log to queryable dataset

### 2.1 Corpus, event routing, and publication

The synthetic platform has `api-gateway`, `auth-svc`, `payments-svc`, `fraud-svc`, `db-proxy`, `ledger-svc`, `notification-svc`, and `deploy-svc`. The generator creates seeded background traffic, with events grouped into request traces, and overlays scripted incident sequences. Source files and the reference answer key support repeatable evaluation. Runtime components read telemetry and the service/runbook catalogs. The evaluator uses the answer key for scoring.

- The generator CLI supports service-partitioned daily logs, combined bulk replay, paced streaming, trace lookup, and publication. Daily partitions use IST calendar dates. JSONL records carry timestamp with offset, level, service, trace ID, message, and structured fields. A line can describe a gateway status, a retry attempt, an upstream timeout, a configuration change, a database event, or a measured signal.
- The daily object key is `synthetic/payloom/{service}/{date}_log.jsonl`. Per-service trace files and the local trace index support offline inspection. Oracle retrieval ingests daily files and reconstructs trace siblings through the database trace ID.
- The log serialization functions redact sensitive text and values before publication. Ingestion applies the record redactor again. Retrieval redacts database records and model-bound text at its own boundaries. Structured signal fields such as change values, retry attempts and status remain useful for deterministic verification.
- The publisher and importer have distinct roles. Publishing writes generated objects and associated publication metadata. Loading discovers and freezes an object manifest, reads source objects, and writes evidence tables.

See [generator commands and formats](syntheticDataGenerator/README.md), [event and redaction code](syntheticDataGenerator/payloom/json_logs.py), [incident sequences](syntheticDataGenerator/payloom/incidents.py), and [publisher](syntheticDataGenerator/payloom/upload.py).

### 2.2 Source validation

The importer checks the expected service/date key and a frozen ETag, then sends a conditional `get_object` with `if_match`. It streams in 65,536-byte blocks, checks the manifest/response sizes and source MD5, computes SHA-256, and checks the response SHA-256 if provided. It parses one JSON object per nonblank line, validates the service partition and timezone-aware IST day, sanitizes the record, and retains events in the selected half-open intervals `[start,end)`. Skipped blank lines still count toward source line numbering. Invalid records and partitions with zero selected events fail the import. The source keeps key, namespace, bucket, ETag, object version when available, byte size, and SHA-256. See [source validation](RAG/ingestion/pilot/sample.py).

### 2.3 Two chunking implementations

| Detail | Pilot and evaluation importer | Continuous 48-hour importer |
| --- | --- | --- |
| Coverage | Normal pilot is the six-service INC-001 interval. Evaluation mode selects multiple explicit intervals and all eight services. | Two full consecutive IST days, eight services, 16 daily objects. The loader checks that total events are between 300,000 and 500,000. |
| Window key | Service, UTC two-minute floor, object key. | Service and UTC two-minute floor. |
| Representation | Header with service, time and object key, then whole records with source line, original timestamp, level, trace, message and canonical JSON fields. | Service header and sorted, distinct strings of level, redacted message and selected signal fields. Membership retains every original occurrence. |
| Split and overlap | Greedily append whole events up to **800 tokens** using the pinned, SHA-256-verified tokenizer. Carry up to **two whole events** into the next part when they fit with the next new record. An oversized singleton stays whole and is subject to provider input limits. | One document per populated service window, `part=1`. Token count is a word/punctuation estimate. Text deduplicates repeated observations and identical document text shares its vector. |
| Provenance | Each part includes ordered `(object key, line)` references. Every selected event must appear in at least one part. | Every ordered original event appears in window membership, including occurrences collapsed in document text. |

The two-minute floor is based on UTC, with seconds and microseconds zeroed. The primary unit is a time window of structured logs. Grouping requests and changes happens later, after retrieval. See [pilot chunking](RAG/ingestion/pilot/sample.py), [pilot coverage modes](RAG/ingestion/pilot/pilot.py), and [continuous importer](RAG/ingestion/full.py).

### 2.4 Embedding and persistence

Both loaders use OCI GenAI in Ashburn with `cohere.embed-v4.0`, `SEARCH_DOCUMENT`, float embeddings, 1,536 dimensions and `truncate=NONE`. The ingestion cache keys embeddings by provider/model mode, dimensions, region endpoint, tenancy/compartment and document text, validates vector shape and finite nonzero values, and persists progress locally in SQLite. The continuous loader also deduplicates equal inputs before requesting embeddings.

The dataset ID is a deterministic digest of the immutable import inputs and configuration. Source IDs hash namespace, bucket, key, version, ETag and SHA-256. Event IDs hash source ID and line. Chunk IDs hash service, parent time, part, ordered references, text hash and token count. Oracle qualifies each ID with dataset ID in its keys. Canonical JSON uses sorted keys, compact separators and rejects NaN. A timestamp's database sort value is UTC and the JSON retains the original timestamp string.

| Evidence relation | Content |
| --- | --- |
| `PLP1_DATASETS` | Dataset ID, frozen manifest hash, import config and coverage, publication state. |
| `PLP1_SOURCES` | Source identity and object metadata, digest and selected event count. |
| `PLP1_EVENTS` | Exact sanitized JSON, source line, service, severity, trace, normalized UTC time. |
| `PLP1_CHUNKS` | Service, two-minute parent start, part, first and last event times, token count, text, `VECTOR(1536,FLOAT32)`. |
| `PLP1_CHUNK_EVENTS` | Dataset-qualified join from chunks to events with ordinal. |
| `PLP1_R_SOURCES`, `PLP1_R_EVENTS`, `PLP1_R_CHUNKS`, `PLP1_R_CHUNK_EVENTS` | Reader views restricted to READY datasets. |

The loader checks exact counts and complete membership before transitioning to READY. Prior READY snapshots are preserved. A retry with the same manifest/config can reuse the same snapshot and cached embeddings. Database indexes cover dataset/service/time and dataset/trace/time. Runtime accounts read published data using bound values. See [DDL, stable IDs and commit protocol](RAG/ingestion/pilot/pilot_db.py) and [source audit](RAG/ingestion/pilot/audit.py).

## 3. Hybrid search, reranking, and timeline construction

### 3.1 Oracle candidate search

1. Validate the server-owned context. Dataset ID must be allowed and READY, services must be in the allowlist and service map, and the timezone-aware window must fit both the permitted range and the six-hour maximum. Verify the snapshot uses the supported embedding model and dimensions.
2. Redact the search query and embed it with the document model's `SEARCH_QUERY` mode. Oracle receives the query vector as a bind. No vector is sent in the evidence response.
3. Filter candidates to the dataset, requested services and intersecting two-minute windows. Require at least one original member inside the requested interval. SQL uses `event_utc >= start_utc AND event_utc < end_utc`.
4. Compute `VECTOR_DISTANCE(embedding, query_vector, COSINE)`. Rank ascending by distance and chunk ID in each service. Recognize explicit Oracle `ORA-12345` codes, `HTTP 504`-style codes, and bounded snake_case event names. Ledger retry and failover language can also add specific event names. Use a bounded regex against **in-window member JSON**. Text-match rank is assigned within the matching subset using the same cosine ordering.
5. Fuse the two ranks with reciprocal rank fusion. For vector rank `v` and lexical-match rank `k`, score is `1/(60+v) + 1/(60+k)`. The second term is zero for a nonmatch. Keep at most **15 chunks per service**, ordered by fused score descending, distance ascending, then chunk ID. For example, vector rank 4 plus lexical rank 1 yields about 0.03202, while vector rank 1 alone yields about 0.01639.
6. Batch-read memberships and events. Discard chunks with no authorized member and rebuild displayed chunk text from allowed records only. Deduplicate by dataset/event ID, fail on conflicting records, and verify each event belongs to its chunk's service and parent interval. Scoring uses the stored whole-chunk vector. Exact text given to the subsequent stages is clipped to authorized events.
7. Compute coverage from import metadata separately from sampling. Verified coverage of the requested services and interval can coexist with a capped sample. A gap in explicitly imported intervals, missing services, or missing verification is reported distinctly.

See [search SQL and lexical patterns](RAG/retrieval/oracle.py) and [authorization, clipping and coverage](RAG/retrieval/pipeline.py).

### 3.2 Request, change, and observation groups

Read each candidate ID as a source event. Collect the trace IDs of retrieved WARN/ERROR events and fetch all in-window siblings across the policy service allowlist. A sibling can come from a service outside the Commander’s search list while remaining inside policy. This join supplies upstream/downstream context and successful recovery records.

Recognized deployment/configuration events from `deploy-svc` become individual change groups keyed by event ID. Other records are grouped by trace ID, falling back to event ID. A group with a request/payment ID or members from multiple services is a request group. Remaining groups are observations. A change's compact text adds target service and known callers. Within a request group, repeated WARN/ERROR entries with identical service, level, message, and canonical structured fields collapse to one representative **in compact text**. Repetition metadata retains every event ID. Different retry attempts and numeric readings survive because their structured fields differ. Group IDs hash dataset, kind and sorted event IDs. Compact text longer than 6,000 characters is shortened and marked. Exact member IDs remain available. See [grouping and success classification](RAG/retrieval/pipeline.py).

### 3.3 V1 reranker

`Agents.processing.SharedProcessing` sends one compact document per group and the redacted question to `cohere.rerank-v4.0-fast`. The combined shortlist is at most **30**. The adapter checks returned indices for range, uniqueness, count, and scores in `[0,1]`. It separately reranks change groups for up to **two reserved slots**. These slots preserve preceding changes that might otherwise lose to repeated request errors.

For failover and broad incident questions the adapter can sample named structured events directly from Oracle, up to 24 per event type. Failover samples include failover, availability, rejected writes, retries and exhausted retries. Broad incident samples include checkout starts, successful writes, failover and exhausted retries. If sampling supplies no groups, failover can reserve best matching failover/availability context groups, and ledger retry count questions can reserve up to ten hint groups minus the context slots. The rest of the **12-group** budget comes from the general shortlist in descending score order, with stable group-ID tie-breaking. Reserved groups are deduplicated against the general list. Display chunk relevance is the highest rerank score of its members. The selected groups themselves determine the timeline. See [V1 processing adapter](Agents/processing.py) and [structured samples](RAG/retrieval/oracle.py).

### 3.4 Standalone team retrieval and lead scoring

`retrieve_evidence` uses the same underlying search, grouping and OCI reranker. Its combined top 30 has no reserved change slots. The configured chat model, Gemini 2.5 Flash by default, assesses up to three leads and can propose a bounded follow-up. The assessment uses call-local citation references which are restored to exact IDs. Code validates that references exist and that leading mechanisms and impact use applicable evidence. Known successful or recovered operations can supply counter-evidence. The deterministic priority score is:

```text
30 × specificity + 25 × affected-service match + 20 × corroboration
+ 15 × timing + 10 × OCI relevance
```

Each assessed signal contributes zero, half or full weight according to its grade. Unknown is visible and contributes zero. The score orders investigation leads on a 0–100 scale. Selection chooses the best eligible lead whose required source groups fit the 12-group budget, and fills remaining slots with relevant groups. Without an eligible lead it can still return evidence groups and explicit unknowns. If related changes were excluded from the combined shortlist, the result can suggest a focused search. Previous selections are re-read under the active scope, and the caller decides whether to run another search. V1 uses its own Analyst/Skeptic nodes and V1 group selection. See [assessment and selection](RAG/retrieval/pipeline.py) and [team model calls](RAG/retrieval/cloud.py).

### 3.5 Timeline builder and source boundaries

`build_timeline(context, selection)` takes exact selected IDs and fetches them plus siblings of WARN/ERROR seeds in a single scoped Oracle timeline query. It validates the chosen dataset, authorized services, time, complete seed resolution, and relationship of every extra record to a qualifying trace. It deduplicates by immutable identity and uses time, service, object key, source line and event ID for stable order. There is no fixed 60-event limit. V1 re-resolves the timeline and required retry IDs through the evidence port, enforces exact membership, and sorts its final graph timeline by `(timestamp, event_id)`. Bounded prior-turn context can contribute separately reauthorized IDs and a missing-context warning. V1’s compact role payloads and UI pagination can contain fewer records than the exact timeline.

An event carries source ID, key, line, ETag, optional version, and SHA-256 plus service, severity, trace, timestamps, message and fields. The browser source view re-resolves a timeline event from the pinned dataset rather than opening an arbitrary object or trace. See [timeline SQL and source projection](RAG/retrieval/oracle.py), [timeline builder](RAG/retrieval/pipeline.py), and [graph timeline node](Agents/graph.py#L504).

## 4. V1 LangGraph investigation

```mermaid
flowchart TD
    S([Start]) --> Guard
    Guard -->|new scope or first turn| Commander
    Guard -->|prior investigation available| Router[Follow-up router]
    Router -->|context sufficient| Answer[Context answer]
    Router -->|new evidence needed| Consent[Interrupt for consent]
    Consent -->|yes| Commander
    Consent -->|no| Answer
    Answer --> E([End])
    Commander -->|missing context| Clarify[Interrupt for clarification]
    Clarify --> Commander
    Commander -->|validated plan| Retrieve --> Rank --> Timeline
    Timeline -->|count query with adapter support| Count[Try scoped aggregate]
    Timeline --> Analyst
    Count -->|ambiguous or unavailable| Analyst
    Count -->|complete scoped aggregate| ReportReview
    Analyst --> Skeptic
    Skeptic -->|concrete evidence gap and budget| Retry --> Commander
    Skeptic -->|supported and actionable| Runbook
    Skeptic -->|other outcomes| Scribe
    Runbook -->|applicable| Review[Interrupt for remediation review]
    Runbook -->|gap| Gap[Interrupt for a solution]
    Review -->|changes requested within budget| Runbook
    Review --> Scribe
    Gap -->|provide| Publish[Interrupt for publication decision]
    Gap -->|skip| Scribe
    Publish --> Scribe
    Scribe --> ReportReview[Interrupt for report review]
    ReportReview -->|edit| Confirm[Interrupt for edit confirmation]
    Confirm -->|cancel| ReportReview
    Confirm -->|confirm| E
    ReportReview -->|approve or reject| E
```

The graph is compiled for a trusted `AccessPolicy` and checkpoint saver. `IncidentState` carries request/scope, prior conversation context, search round, candidates, ranked groups, exact timeline, hypotheses, review outcomes, and report. Ports divide evidence search and resolution, rank/timeline processing, model invocation and guardrails. Nodes return state updates and edges select the next node. External callers start a thread with `ainvoke`, inspect its snapshot, and resume a human interruption with `Command(resume=...)`. The Oracle saver retains state across process restarts. See [state schema](Agents/models.py), [ports](Agents/ports.py), [graph construction](Agents/graph.py), and [start/resume service](Agents/service.py).

| Step | Inputs, validation and output |
| --- | --- |
| `guard` | Verifies owner, dataset, environment and optional service hint against policy. Applies guardrails to the question. Enters `investigating`. |
| `commander` | Receives question, optional structured timestamp/hint, clarification, prior plan, Skeptic gaps, and authorized service map/time range. Returns a plan or clarification, optionally a resolved timezone-aware incident time. Structured time takes precedence. The first search uses exactly 15 minutes on each side, then validates the full window. An incident time close to a policy boundary can therefore yield an invalid initial plan. Failover can add authorized direct dependencies and the keyword `failover`. A broad incident question without a hint can include all allowed services. |
| `clarify` | Pauses with the question. A response is validated, saved and passed back through Commander. Missing date, time or timezone can prevent any evidence search. |
| `retrieve` → `rank` → `timeline` | Replaces candidate chunks each round, remembers prior same-turn source IDs, runs hybrid search and ranking, builds the exact timeline, and carries coverage and deduplicated warnings forward. |
| `analyst` | Guard-checks source content, compacts timeline records, and requests structured hypotheses. A hypothesis has supporting event IDs, optional contradicting IDs, unknowns, confidence and a reason. Citations must resolve among records visible to the role. |
| `skeptic` | Reviews hypotheses and evidence and returns `supported`, `investigate_further` or `insufficient_evidence`. Supported requires complete requested coverage, a hypothesis, and unambiguous supported index. A single hypothesis can default to index zero. Deeper search requires a concrete missing-evidence item. An actionable supported incident reaches runbook selection. |
| `retry` | Increments the round. The graph supports zero, one or two retries via `IncidentState.search_retries`. Its default is zero and the browser/HTTP/MCP start schemas do not expose an override. Direct graph callers and retry-focused tests can opt into two. Commander validates its proposed plan and unions its window with the prior round when the union fits. It expands by up to 15 minutes each side in round one, then up to 30 minutes each side in round two, clipped to policy and six hours. An over-budget union falls back to the prior interval before bounded expansion and adds a warning. Prior same-turn IDs must still resolve in the final scope. |
| `runbook` | Sends the supported hypothesis and catalog to the Runbook role. Supporting services come from the hypothesis's cited events. A recognized deployment target can add an allowed service. The selected ID must exist and match a supporting service or wildcard. A valid selection gets a fresh proposal UUID. |
| `review` | Pauses for approval, rejection or changes requested. The actor must have review permission. A high-risk approval must include the exact runbook ID. Changes requested need a reason and can trigger a revised proposal. At the second change request the graph records `revision_limit_reached` and advances. The review keeps the reviewer, UTC time, proposal snapshot, and supporting services. |
| `gap` and `draft` | With no applicable runbook, ask for a procedure or skip. Supplied text is guard-checked and prompts for a separate publication decision. Approval publishes a deterministic incident-derived runbook ID (`RB-` plus truncated uppercase UUID5 hex) by locked atomic file replacement. The approved catalog entry records audit information and `risk: unassessed`. The workflow records decisions, and automated remediation execution is outside the implementation. |
| `scribe` | Receives hypotheses, coverage, warnings, skeptical assessment, runbook and review state. Produces report text plus immutable event IDs. If hypotheses are empty, builds a deterministic insufficient-evidence report. When relevant, it may append measured changes and preceding configurations as observations. Sample safeguards withhold unsupported totals and absence claims. |
| `report_review` | Pauses on a report UUID. Approve or reject records the decision and completes the turn. Edit-and-approve verifies nonblank text, guardrails, citation membership and exact source resolution, then pauses again to confirm or cancel. Cancel returns to review of the original. Confirm assigns a new report ID and keeps the previous report and the fact that edited claims lack independent support verification. |

### 4.1 Model context and exact counts

Models operate on compact evidence. `model_evidence` prioritizes structured changes, warnings/errors, measurements and required citations, retaining source IDs and relevant fields. Character budgets are approximately 14,000 for Analyst, 5,000 for Skeptic, and 2,500 for Scribe, with required IDs handled separately so important support can survive. Model-context omissions are surfaced to the role. The timeline, source pane and citations are separate from the compact input.

Count intent is recognized by patterns such as “how many” and “distinct”. Code derives an unambiguous service/event pair and supported ID field from matching structured records. The Oracle evidence adapter checks verified coverage and runs a scoped `COUNT(*)`, `COUNT(value)`, and `COUNT(DISTINCT value)` over the exact service, event and time interval. Missing identifier values can invalidate the aggregate. The report includes aggregate scope/provenance and up to three example IDs, with an optional separate failover citation. A valid aggregate bypasses Analyst and Scribe and still goes through report review. If the target is ambiguous or the aggregate cannot be verified, the normal evidence path may answer qualitatively and withhold the requested total. See [aggregate targeting and reporting](Agents/graph.py#L31), [count SQL](Agents/oracle_evidence.py#L52), and [timeline context builder](Agents/graph.py#L92).

## 5. Follow-ups and conversation memory

### 5.1 Three operations that extend an investigation

| Operation | Trigger | Search and persistence |
| --- | --- | --- |
| Clarification or action response | Current turn is paused | Resume its existing checkpoint after checking action type, target and revision. |
| Skeptic deeper search | Same turn has a concrete evidence gap | Loop through Commander, retrieval, ranking and timeline. Keep required prior round IDs and use the bounded retry budget. |
| User follow-up turn | New question after the current investigation resource is `completed` | Allocate another turn ID and graph thread, pin the existing dataset/environment, and route using bounded prior history. Context-only replies finish directly. A new search follows consent and can have its own report review. |

For a new turn, the API records whether time and service were explicitly supplied. It inherits scope hints where omitted and accepts only a time/service inside the server's authorized dataset. History input takes up to three prior questions (1,000 characters each), three prior answer snippets (1,200 each), up to 30 immediately preceding timeline IDs, and up to six projected human decisions. Incident memory comes from the most recent completed **full investigation** with a plan and report. Context-only and direct source turns stay in history while the full investigation remains the investigation anchor.

### 5.2 Routing and consent

1. Check whether an explicit timestamp or service is outside the saved plan. The router also handles certain leading investigation verbs followed by a 24-hour clock and `IST` or `UTC`. A detected scope change forces consent. Otherwise it checks saved evidence against scope, sends a bounded summary and report-cited evidence to the follow-up router, and validates any draft citation IDs against the supplied sample.
2. If context suffices, the router can supply a validated draft directly. The graph checks the text and returns a context report with its cited saved records. When a draft is unavailable, it re-resolves the saved timeline under the prior plan and calls the follow-up answer role. A single corrective retry is allowed for invalid citations. Context answers finish without a new report review. Prior search and coverage limitations carry through.
3. When the router requests new evidence, the turn pauses with a reason and asks for consent. `yes` clears incident memory before Commander runs. For a new scope without an explicit structured timestamp it clears the inherited timestamp so Commander can resolve or ask for the new time. `no` uses only prior evidence. When the requested scope is different, the result summarizes the earlier report and states what remains unknown about the requested scope.
4. A fast path recognizes an explicit source/evidence request naming exactly one 64-hex event ID already present in the preceding timeline, with a saved plan and no explicit new service/time. The worker re-resolves that exact record, checks scope and guardrails, and returns a one-record context answer. This avoids another model or retrieval round.

See [history assembly and source lookup](API/app.py#L297), [new turn API](API/app.py#L653), [follow-up graph](Agents/graph.py#L296), and [turn storage](API/store.py#L232).

## 6. V1 HTTP and browser contracts

### 6.1 Request conventions

FastAPI exposes its generated specification at `/openapi.json` and interactive views at `/docs` and `/redoc`. Application endpoints use JSON, except the SSE stream, PDF, and static UI. Let `I` mean `/api/v1/investigations/{investigation_id}`.

- All V1 POST routes use `Idempotency-Key`. Use the same key and body when retrying a timed-out submission. A successful mutation returns HTTP 202 with a queued receipt. Poll or subscribe for the result. The API returns an existing receipt for a matching replay and 409 for a conflicting replay.
- Human-action POSTs also require integer `expected_revision >= 1`. Use the current revision and any displayed proposal/report ID. Revision and state checks are transactional.
- Questions are nonblank, 1–8,000 characters. Structured `incident_time` is an ISO-8601 timestamp with offset. `timezone` and `service_hint` are optional strings. Service hints must be authorized.
- Response errors are shaped as `{"error":{"code":"…","message":"…","request_id":"…"}}`. Validation errors can include `details.fields`. `X-Request-ID` identifies an HTTP attempt. Common outcomes are 404 missing resource/scope, 409 state/revision/idempotency conflict, 422 invalid or rejected input, 503 unavailable dependencies, and 500 unexpected failures. A background graph failure is exposed in investigation status and SSE after an accepted request.
- Lifecycle values include `queued`, `investigating`, the seven `awaiting_*` statuses below, `completed`, `failed` and `recovery_required`. The public record's `outcome` is derived from status and Skeptic verdict. A completed aggregate/context turn can lack a Skeptic verdict. Read `aggregate` or the turn snapshot’s `answer_kind` and report to interpret those results.

### 6.2 Read endpoints and submissions

| Method and path | Request and result |
| --- | --- |
| `GET /health` | Basic process endpoint returning `{"status":"ok"}`. |
| `GET /api/v1/investigation-config` | Configured `dataset_id`, services, default environment and permitted window. Browser and MCP read it before starting. |
| `GET /api/v1/monitoring/recent?hours=24` | Window `24` or `168`. Returns `configured` and bounded `runs`, or `MONITORING_UNAVAILABLE` on provider failure. |
| `POST /api/v1/investigations` | `question` and `dataset_id`, with optional `incident_time`, `timezone`, `service_hint`, `environment`. Validates scope/content and creates the first turn and investigation record. |
| `GET /api/v1/investigations?limit=50` | Latest public investigation summaries, limit clamped to 1–100. |
| `GET I` | Current ID, dataset, question, status, revision, timestamps, stage/progress, requested/effective scope, coverage/warnings, findings, runbook, report, aggregate and current action. Can reconstruct incomplete saved action metadata from the checkpoint. |
| `GET I/turns` | Ordered `items` with turn ID, sequence, status, question, timestamps and a projected snapshot. Snapshot includes timeline IDs, findings, report/review, coverage, aggregate and answer kind. |
| `POST I/turns` | `question` with optional incident time, timezone and service hint. Creates a subsequent queued turn under the original investigation ID. Requires a completed parent at write time. |
| `GET I/evidence?cursor=0&limit=50` | Current turn's saved timeline page. Cursor is a nonnegative integer offset, limit is clamped 1–100. Returns `items`, `next_cursor` and `truncated`. Pagination truncation is distinct from evidence sampling. |
| `GET I/evidence/{event_id}?turn_id=…` | Optional historical turn. Requires event membership and saved plan. Refreshes READY metadata, resolves the exact event under policy, checks evidence, and returns `item`. |
| `GET I/report` | Current report body, report ID, status and review. Draft and reviewed reports can both be returned. |
| `GET I/report.pdf?turn_id=…` | Selected full investigation report or latest eligible one. Reauthorizes the exact timeline and citations, guard-checks evidence, and renders PDF with the report, source evidence and subsequent completed context turns up to the next full investigation. Returns an attachment with `Cache-Control: no-store`. |
| `GET I/events` | Server-Sent Events. `Last-Event-ID` resumes from a monotonic persisted integer ID. Named `stage`, `status` and `error` events carry JSON. Poll interval is about one second and idle heartbeat interval 15 seconds. |
| `GET /` | Serves `UI/dist/v1.html` when built; the same app mounts the compiled static assets. |

### 6.3 Human-action endpoints

All paths are relative to `I` and all methods are POST. Each body also includes `expected_revision`.

| Path | Current action type / lifecycle status | Body fields |
| --- | --- | --- |
| `/clarifications` | `clarification` / `awaiting_clarification` | `response` string, 1–8,000 characters. |
| `/followup-decisions` | `followup_consent` / `awaiting_followup_consent` | `decision` is `yes` or `no`. |
| `/remediation-reviews` | `remediation_review` / `awaiting_remediation_review` | `proposal_id`, `decision` of `approved`, `rejected` or `changes_requested`, optional `comment`, `confirmation_runbook_id` for high-risk approval. A change request requires a nonblank comment. |
| `/solutions` | `runbook_gap` / `awaiting_solution` | `action` is `provide` or `skip`. `text` is required for `provide`. |
| `/runbook-publications` | `runbook_publication` / `awaiting_runbook_approval` | `decision` is `approve` or `reject`. The revision identifies the displayed candidate. |
| `/report-reviews` | `report_review` / `awaiting_report_review` | `report_id`, `decision` of `approve`, `reject` or `edit_and_approve`, optional `comment`. Edit requires `edited_text` and accepts `cited_event_ids`, defaulting to the draft citations if omitted. |
| `/report-confirmations` | `confirm_report_edit` / `awaiting_edit_confirmation` | Original `report_id` and `decision` of `confirm` or `cancel`. |

For example, a clarification body is `{"expected_revision":2,"response":"15 December 2026 at 02:00 IST, payments-svc"}`. A later action uses the later revision returned by `GET I`.

### 6.4 Browser data flow

`V1.tsx` reads config, lists investigations and restores a selection or a deep link of the form `/?investigation={uuid}`. For a selected investigation it reads detail, turn history and timeline pages in parallel. It listens to SSE for progress, then refreshes canonical API state. Status/revision determine which action form to display. A response sends the current target and retains its idempotency key across transient retries. Report and source actions carry the relevant turn ID so older citations open against the original plan. Monitoring reads its own timing endpoint. No browser code calls OCI models or Oracle directly.

See [HTTP handlers](API/app.py#L492), [Oracle write protocol](API/store.py), [V1 client](UI/src/V1.tsx), and [architecture contracts](backend-contracts/README.md).

## 7. MCP integration

### 7.1 Where MCP sits

PayLoom's MCP server is `API/payloom_mcp.py`, a Python FastMCP process. Codex launches it and communicates over MCP stdio. The adapter sends relative HTTP requests through `httpx.AsyncClient` to the V1 API. V1 owns policy, validation, execution state, audit, evidence and human approval. MCP and the browser therefore share investigation IDs, current actions, and revision checks.

```mermaid
sequenceDiagram
    actor Engineer
    participant Host as Codex MCP host
    participant MCP as PayLoom stdio server
    participant HTTP as V1 HTTP API
    participant Work as Worker and graph
    Engineer->>Host: Investigate the payment failures
    Host->>MCP: investigate_issue
    MCP->>HTTP: GET investigation-config
    MCP->>HTTP: POST investigations with Idempotency-Key
    HTTP-->>MCP: 202 queued receipt
    HTTP->>Work: Process durable queue
    MCP-->>Host: Investigation ID and browser link
    Host->>MCP: get_investigation
    MCP->>HTTP: GET investigation
    HTTP-->>MCP: Status and pending clarification or review
    Host-->>Engineer: Show action and request explicit reply
    Engineer->>Host: Reply to the displayed action
    Host->>MCP: respond_to_investigation with expected_revision
    MCP->>HTTP: POST typed action route
    HTTP->>Work: Resume checkpoint
    Host->>MCP: get_investigation
    MCP->>HTTP: GET current status
    MCP-->>Host: Findings or next action
```

### 7.2 MCP tool inventory

| Tool | Input | HTTP mapping and result |
| --- | --- | --- |
| `investigate_issue` | `issue` with `question`, optional timezone-aware `incident_time`, `service_hint` and `timezone`. Optional UUID `request_id`. | Reads `investigation-config`, then posts to `investigations` with its configured dataset ID. Returns queued receipt and `payloom_url`. |
| `get_investigation` | Investigation UUID and optional integer `wait_seconds` in 0–25, default 0. | Reads the detail endpoint immediately, then polls roughly every 1.5 seconds until the wait expires or status leaves `queued`/`investigating`. A paused status returns the pending action. Falls back to a subsequent call for longer-running work. Strips checkpoint, interrupt and resume marker fields from the action. |
| `ask_followup` | Investigation UUID, another `issue`, optional UUID `request_id`. | Posts the question to the investigation's `/turns` endpoint and returns the receipt and browser link. Follow the status to see whether existing evidence answers it or a new investigation needs consent. |
| `respond_to_investigation` | Investigation UUID, `expected_revision >= 1`, discriminated `reply`, optional UUID `request_id`. | Maps the reply's `type` to the matching human-action route in §6.3, strips `type`, adds `expected_revision`, posts the corresponding body, and returns the new receipt and link. |

FastMCP publishes the Pydantic tool schemas and instructions. Only the read tool has the read-only annotation. The seven reply variants are `clarification`, `followup_consent`, `remediation_review`, `runbook_gap`, `runbook_publication`, `report_review`, and `confirm_report_edit`. The host relays the current question or review and forwards the user's explicit response against that current action. On a conflict, read current state again. The adapter has no tool for arbitrary commands, raw SQL, object browsing or remediation execution. To inspect an exact source from MCP, use the browser link or ask a follow-up referencing a visible exact event ID. The tools' status data carries the report and citation IDs.

### 7.3 Transport, identity and error handling

- `PAYLOOM_URL` defaults to `http://127.0.0.1:8000`. The adapter requires a numeric loopback HTTP origin with no user information, custom path, query or fragment. Calls use a 25-second HTTP timeout, with environment proxy inheritance disabled. The browser URL adds `?investigation=…` to that same origin.
- Setup installs `API/requirements-mcp.txt` and registers the Python process. V1 must be available separately. Optional Codex Code Mode can compose these tools on supported builds.
- For mutations, `request_id` becomes `Idempotency-Key`. If absent, the adapter generates a UUID. A transport failure includes the key so an identical retry can use it. An HTTP rejection is converted to a `ToolError` using the backend's safe error message. Unexpected response bodies and unavailable config are also tool errors.
- There is no separate MCP session database. Continue in another Codex chat or the browser by using the same investigation ID. If another surface handled the same interrupt first, server-side revision/status checks reject a stale response.
- V1 demo identity and server-owned scope apply equally to MCP and the browser. The Adaptive LLM capabilities mentioned in the workspace instructions concern repository analysis and are separate from this checked-in PayLoom adapter.

```sh
# From incident-war-room, with V1 already running on loopback.
.venv/bin/python -m pip install -r API/requirements-mcp.txt
codex mcp add payloom -- "$PWD/.venv/bin/python" "$PWD/API/payloom_mcp.py"
```

See [FastMCP implementation and schemas](API/payloom_mcp.py) and [local MCP configuration](LOCAL_SETUP.md#use-payloom-from-codex).

## 8. Storage, recovery, security, and monitoring

### 8.1 What persists where

| Store | Role |
| --- | --- |
| Oracle evidence schema | READY snapshots and exact source data. Runtime connection is read-only; the loader has a separate role. |
| Oracle `PAYLOOM_API_INVESTIGATIONS` | Current lifecycle, dataset and latest thread, revision, request/state JSON, progress and pending decision. |
| Oracle `PAYLOOM_API_TURNS` | Ordered turn IDs, individual checkpoint threads, statuses, original requests and historical snapshots. Startup backfills earlier initial turns. |
| Oracle `PAYLOOM_API_EVENTS` | Replayable SSE records ordered by event ID. Stage payloads contain allowlisted labels and status. |
| Oracle `PAYLOOM_API_IDEMPOTENCY` | Principal/route/key, body hash, stored response for replay. |
| Oracle `PAYLOOM_API_AUDIT` | Accepted decision records and state needed for lifecycle audit. |
| Oracle `PAYLOOM_API_WORKER_LOCK` | Singleton row held with `SELECT … FOR UPDATE NOWAIT` for the worker lifetime. |
| Oracle LangGraph saver | Internal checkpoint state, `thread_id`, pending interrupt and resume writes. The API store and saver track different parts of the workflow. |
| Runbook catalog JSON | Catalog metadata and explicitly published engineer-supplied procedures, written with a lock and atomic replacement. |
| SQLite in room app | Local chat transcripts, focus, decisions and versioned reports. |
| SQLite in ingestion work area | Resumable embedding cache. |

### 8.2 Commit, work and recover

The V1 lifespan opens the application and reader pools, initializes tables, validates the configured READY dataset, derives allowed scope, acquires the worker lock, starts the configured Investigator and wakes the durable queue. Idempotent submission checks compare canonical body hashes. Matching keys replay the stored receipt; mismatched bodies conflict. A transactional decision locks the investigation row, checks action/revision/target, increments revision, saves the pending answer and records audit in the queueing transaction. The worker picks up queued or interrupted records, with at most one initial-investigation lane and one follow-up lane active. It is woken by writes and also scans about every five seconds. It updates the parent and turn snapshots after a pause or completion. SSE records track user-visible progress independently of graph checkpoint serialization.

On restart, an investigation with no pending human answer can continue from its saved checkpoint if available, or start from its persisted request. With a pending answer, the worker compares the saved action and current interrupt/checkpoint identity, plus the durable resume write marker.

| Recovery finding | Result |
| --- | --- |
| A later interrupt is visible or the graph completed | Persist the later snapshot as the outcome of the accepted action. |
| Original interrupt and checkpoint remain and there is no durable resume write | Replay the accepted answer against that interrupt. |
| Durable resume write matches the accepted answer | Continue the checkpoint. |
| Identifiers or writes are missing, divergent or ambiguous | Set `recovery_required` with `ACTION_OUTCOME_UNKNOWN` and retain the audit state for review. |

See [transactional Oracle store](API/store.py), [worker and recovery branches](API/app.py#L268), and [Oracle saver wiring](Agents/runtime.py).

### 8.3 Trust boundaries

- V1 is intended for controlled local use. Its configured demo principal is an audit identity. There is no per-user authentication in that app. The browser and MCP access the same data permitted by the deployed instance.
- `PAYLOOM_DATASET_ID` pins a READY dataset. `PAYLOOM_ALLOWED_SERVICES` can narrow its service list. The deployed API constructs owner, environment, allowed datasets/services and permitted time range. Model-generated plans and database-returned records are checked against this policy. User and model inputs cannot set database connection details or SQL.
- The API checks human text before enqueueing. Local checks reject credential-shaped data and explicit requests for secrets. OCI Guardrails checks prompt injection and PII. Input rejection maps to 422 and provider failure to 503. The graph repeats checks at model or decision boundaries. Guardrail detection receives complete non-timestamp source records in JSON batches of at most 8,000 ASCII characters, up to three checks in flight. Validated timestamp fields remain in the evidence output. A record that does not fit causes the check to fail.
- Role prompts mark evidence as untrusted data and require typed JSON. Code validates scope, action targets and citations. Citation validation establishes identity, scope and availability. Semantic claim support remains a review/evaluation responsibility.
- The source viewer and PDF reauthorize exact evidence before returning it. API logs use route templates and safe error metadata. Application state and checkpoints can contain submitted text, evidence, and report content, so database access and retention govern that persisted data.
- OCI clients are signed from configured profiles. V1 supports a reloading security-token signer that can use refreshed token files while the process is running. Evidence and checkpoint settings are independently configurable. See [runtime configuration](Agents/runtime.py), [guardrails](Agents/guardrails.py), and [integration boundaries](backend-contracts/integration-contract.md).

### 8.4 Configuration by runtime

| Runtime | Main setting families |
| --- | --- |
| V1 API | `PAYLOOM_DATASET_ID` selects the READY snapshot. `PAYLOOM_DEMO_PRINCIPAL`, `PAYLOOM_DEMO_ENVIRONMENT` and `PAYLOOM_ALLOWED_SERVICES` define the deployed demo scope. `PAYLOOM_APP_SCHEMA` can select the application-store schema. |
| V1 role and guardrail clients | `OCI_CLI_CONFIG_FILE`, `OCI_PROFILE` and optional `PAYLOOM_OCI_KEY_FILE` select the signer. `PAYLOOM_AGENT_REGION` and `PAYLOOM_{COMMANDER,ANALYST,SKEPTIC,RUNBOOK,SCRIBE}_AGENT_ENDPOINT_ID` select agent endpoints. Guardrails uses `PAYLOOM_GUARDRAILS_REGION` and `PAYLOOM_GUARDRAILS_COMPARTMENT_OCID`. |
| Evidence and checkpoints | `PAYLOOM_DB_*` identifies the evidence account, DSN, wallet and optional evidence schema. `PAYLOOM_CHECKPOINT_DB_*` identifies the checkpoint account and DSN, with `PAYLOOM_CHECKPOINT_WALLET_*` aliases for wallet settings. `PAYLOOM_EMBEDDING_REGION` and `PAYLOOM_EMBEDDING_COMPARTMENT_OCID` select V1 inference. |
| Room app | `PAYLOOM_CHAT_DATA` selects the SQLite directory, `PAYLOOM_UI_DIR` selects a compiled bundle, and `PAYLOOM_ROOM_SNAPSHOT` selects a verified local export. `PAYLOOM_TEAM_DATASET_ID` activates Oracle/OCI team mode; `PAYLOOM_PREVIOUS_DATASET_ID` can keep the previous dataset available for existing sessions. Team retrieval uses `PAYLOOM_ENV_FILE` and `PAYLOOM_COMPARTMENT_OCID`. |
| MCP adapter | `PAYLOOM_URL` selects the V1 HTTP loopback origin. Browser links, status and write calls use that same origin. |
| LangSmith | `LANGSMITH_API_KEY` and `LANGSMITH_AGENT_ID` enable trace publication and dashboard queries. `LANGSMITH_AGENT_ENVIRONMENT`, `LANGSMITH_WORKSPACE_ID` and `LANGSMITH_ENDPOINT` adjust routing. |

See [V1 setup and endpoint configuration](Agents/SETUP.md), [room setup](UI/README.md), and [V1 local commands](LOCAL_SETUP.md).

### 8.5 Monitoring

SSE is for the live conversation. LangSmith is optional execution telemetry. With `LANGSMITH_API_KEY` and `LANGSMITH_AGENT_ID`, V1 resolves the specified agent environment to a tracing project and sends one timing run per active execution segment. A pause ends its segment and a resume begins another, excluding engineer wait time. Kinds are investigation, follow-up, resume and source. Stage metadata is limited to allowlisted names, outcomes and milliseconds. Inputs/outputs are empty and failure metadata uses a generic label. The background delivery queue has capacity 64. Monitoring failures do not stop investigations. The dashboard queries up to 24 runs for 24 or 168 hours and displays stage timings and outcomes. See [monitoring implementation](API/monitoring.py), [stage instrumentation](Agents/graph.py#L212), and [monitoring UI](UI/src/Monitoring.tsx).

## 9. Room and session application

Compose starts the room/session path with Nginx on the configured loopback port, normally 8080, proxying `/api/` to the internal Python backend on 8000. The container health check calls `GET /api/v1/rooms`. The deploy config passes OCI profile/wallet/read-only retrieval settings and mounts SQLite chat data. To run V1 locally, start `API.app:app` using [LOCAL_SETUP.md](LOCAL_SETUP.md).

### 9.1 Execution and algorithms

- `API.local_chat` binds a session to the INC-001 room, authenticated locally by an opaque HTTP-only, same-site browser cookie. The server hashes the cookie for ownership checks. Mutating browser requests are checked for same-origin behavior. Each session is pinned to its initial evidence adapter and dataset, including when a previous dataset is available.
- Submission persists a queued SQLite turn and sends it to a thread executor. The browser polls the transcript, including stage activity, turn timing and timeline. SQLite uses foreign keys and WAL. The history store migrates previous transcripts, maintains immutable report versions, and uses a 64-entry session-page cache with up to a 30-second TTL.
- **Excerpt/export mode** uses a checked-in redacted excerpt or `PAYLOOM_ROOM_SNAPSHOT`. It builds data structures for deterministic selection. Ledger/database questions prioritize scoped ERROR, then WARN, then chronological evidence. For checkout, failed request groups are sorted by query-term overlap, number of failing services, error count, then earliest and stable group ID. It selects the nearest applicable change in the preceding 15 minutes and related observations/metrics, then constructs a real-event timeline. This mode can run evidence-only. Optional local model output can add a bounded narrative after source validation.
- **OCI team mode** uses `PAYLOOM_TEAM_DATASET_ID` and pins a READY Oracle dataset. `auto` normally chooses Gemini 2.5 Flash; choices include `team-gemini`, `team-flash-lite`, and `team-grok`. Written scope and prior incident evidence can drive checks for certificate, failover, ledger, saturation, checkout latency and impact metrics. It uses the standalone retrieval and assessment pipeline for general investigations, with dedicated structured queries for some intents. For example, a verified pool change must precede the failure, match the observed limit, and link through a failing request. A narrow provider-outage fallback for payment incidents can return specially labeled direct Oracle evidence when the chain is verifiable. Unresolved model citations stop the turn.
- The team impact path can reuse the latest investigation after a runbook review. The model chooses from supported measurements and at most two candidate customer symptoms, then code validates the choice and measures in scope. Sign-in failure counts distinct traces linking expired certificate, TLS failure and HTTP 401. Ledger counts can use distinct payment IDs. These measurement units differ from people or merchants.
- Optional **Gemini fixture mode** is an explicit CLI flag for the synthetic excerpt. **Ollama** profiles discover available local models and validate local weights before sending redacted prompt data to numeric loopback. Exact citations are checked for both paths. The default evidence-only mode can function without either provider.

See [room application](API/local_chat.py), [local selection](Application/investigation_evidence.py), [team investigation](Application/team_retrieval.py), [structured signals](Application/incident_signals.py), and [session persistence](API/session_history.py).

### 9.2 Room/session HTTP inventory

All paths below are relative to `/api/v1`. Session operations use the browser owner cookie. The room identifier exposed by the app is `INC-001`.

| Method and path | Contract |
| --- | --- |
| `GET /rooms` | Room ID, description, services and evidence label. |
| `GET /model-profiles` | Profile IDs, labels, availability and default. |
| `POST /rooms/{room}/sessions` | Creates a pinned session, 201, issuing the owner cookie when needed. |
| `GET /rooms/{room}/sessions?offset=0&limit=40` | Owner's session page, with limit 1–100. |
| `GET /sessions/{sid}` | Session, ordered turns, current focus, room, durations, stages and evidence. |
| `POST /sessions/{sid}/turns` | Required body fields are `question` (1–2,000 characters) and `model` (1–80 characters, choose the offered profile ID), plus `Idempotency-Key` of 1–128 characters. Returns queued turn, HTTP 202. A session disallows concurrent active turns. |
| `GET /sessions/{sid}/turns/{tid}/trace?event_id=…` | Resolves an existing cited event to a trace using the saved turn scope. Returns exact sibling events and preserves already assigned citation labels. |
| `PUT /sessions/{sid}/focus` | Body `turn_id` and `event_id`. Pins an existing source record after ownership and membership checks. |
| `DELETE /sessions/{sid}/focus` | Clears the saved source focus. |
| `POST /sessions/{sid}/turns/{tid}/decision` | Records `approve`, `reject` or `swap` with `runbook_id`, plus exact `confirmation` for a high-risk approval. Checks stored allowed options and current catalog. Identical replay returns the original decision; conflicts or superseded choices return 409. |
| `GET /sessions/{sid}/reports` | Immutable report version list. |
| `GET /sessions/{sid}/reports/{version}` | Projected report version, evidence, recorded decision and turns through its terminal turn. |

See [room endpoint implementations](API/local_chat.py#L210) and [room browser guide](UI/README.md).

## 10. External service calls

The endpoint and SDK names below are the contracts used in this checkout. OCI managed endpoint IDs, tenancy, compartment, profile, wallet and service credentials are deployment configuration.

| Service and operation | Caller and request | Response, validation and use |
| --- | --- | --- |
| OCI Object Storage `get_namespace`, paginated `list_buckets`, `get_bucket` | Continuous loader resolves the configured bucket OCID in the compartment. Publisher and pilot check expected bucket identity. | Namespace and bucket metadata. Publisher checks private access and configured compartment. |
| OCI Object Storage `list_objects` | Pilot manifest discovery lists the expected key prefix, requesting name, size, ETag and MD5. Follows `next_start_with`. | Exactly one key per service/day. The manifest pins attributes used by the reader. |
| OCI Object Storage `head_object`, `put_object`, `get_object` | Publisher checks existing metadata, conditionally creates with `if_none_match="*"`, NDJSON content type, length and SHA-256, then verifies. Loader reads with `if_match`. | Checksums, metadata and source bytes. Existing or concurrently created objects must verify against the planned bytes to count as a successful replay. |
| OCI GenAI Inference `embed_text` for documents | `EmbedTextDetails`: on-demand Embed 4, compartment, up to 16 uncached document inputs per batch, `SEARCH_DOCUMENT`, `NONE`, 1,536 float output and no echo. | Validate count, shape and finite nonzero values, then commit to cache. The ingestion adapter has bounded exponential backoff for transport and selected transient HTTP errors. |
| OCI GenAI Inference `embed_text` for query | Same model, `SEARCH_QUERY`, single redacted query, `NONE`, no echo. Match snapshot region and embedding metadata. | Exactly one finite, nonzero 1,536-dimensional vector, convertible to FLOAT32. Bound to Oracle distance SQL. |
| OCI GenAI Inference `rerank_text` | `RerankTextDetails`: question `input`, compact `documents`, `cohere.rerank-v4.0-fast`, bounded `top_n`, no echo. Leading immutable hashes are removed from document lines before this call. | Document indices and relevance scores. Indices map back to groups. Selection, scope and evidence resolution remain in application code. |
| OCI GenAI Inference `chat` for team retrieval | On-demand selected team model. System instructions and compact JSON user payload in `GenericChatRequest`, JSON object format, temperature 0 and bounded output tokens. | Checks the first choice finish reason and message shape, parses typed assessment or impact plan, validates IDs and supported measurement/options. |
| OCI GenAI Inference `chat` for fixture | Explicit Gemini fixture runner in Ashburn, with redacted candidate records and the preset question. | Up to four validated call-local citations, resolved to known local observations. The app renders selected source statements. |
| OCI GenAI Agent Runtime `chat` | V1 uses configured endpoints for Commander, Analyst, Skeptic, Runbook and Scribe. Follow-up routing reuses Commander, and context answering reuses Scribe with distinct prompts. Sends role instructions, Pydantic JSON schema and compact data in nonstreaming `ChatDetails`. | Validate response as the requested schema, allowing one complete JSON code fence. Reject unsupported required tool actions. Prompt size is capped at 23,500 characters. A schema correction can trigger another attempt, up to three output attempts. Transient 429/500/502/503/504 responses can retry up to three service attempts per output attempt with bounded backoff. |
| OCI GenAI Agent Runtime `create_session` and `delete_session` | If stateless chat yields the specific missing-session HTTP 400, create a fresh one-call session, send chat, then delete it in a cleanup block. | Session ID is used inside the call. Workflow memory stays in Oracle checkpoints. |
| OCI GenAI Inference `apply_guardrails` | `ApplyGuardrailsDetails` with compartment, `GuardrailsTextInput`, prompt-injection and PII configs. API, graph and evidence read boundaries call it. | Prompt-injection score must be a valid binary value, PII must have valid shape. Flagged content or unavailable/malformed results fail validation. |
| Oracle Database via `python-oracledb` | Loader inserts source/chunk/event data, vectors and links. Retrieval uses bound SELECT statements for dataset info, vector search, membership, exact events, trace batches, structured samples, impact and aggregate. API performs transactional lifecycle writes. `AsyncOracleSaver` persists graph checkpoints with approved state types. | Durable READY data, exact scoped records and transactional state. Separate evidence and application/checkpoint credentials can be used. |
| LangSmith `GET /api/v1/agents/{agent}` | Resolve configured agent environment to its tracing project. | Environment and `tracer_session_id`. Project selection is cached. |
| LangSmith `POST /runs`, `POST /api/v2/runs/query` | Publish sanitized timing metadata. Query bounded runs in the selected project/window for the dashboard. | Accepted trace or selected run timing fields. The client uses HTTPS, API key header and optional workspace header. |
| Ollama `GET /api/tags`, `POST /api/show`, `POST /api/chat` | Room app calls `127.0.0.1:11434`. Allows `qwen2.5:1.5b` and `qwen2.5:0.5b` with installed local GGUF weights. Chat is nonstreaming, temperature 0, with a schema enumerating verified source statements. | Check `done`, returned model ID and schema. Accept up to four exact preselected statements and deduplicate them. The inference payload uses up to 16 candidate events and a bounded redacted question. |

OCI inference adapters distinguish transient provider and transport failures from invalid model output. The shared `OCIModels.call` permits a single bounded retry for early transport or selected transient service errors. A provider outage is surfaced as an execution/dependency failure. Complete-scope judgments and insufficient-evidence reports come from data and graph processing.

See [storage writer](syntheticDataGenerator/payloom/upload.py), [import manifest](RAG/ingestion/pilot/pilot.py), [document embedding](RAG/ingestion/pilot/sample.py), [retrieval SDK adapter](RAG/retrieval/cloud.py), [V1 agent adapter](Agents/oci_agents.py), [guardrails](Agents/guardrails.py), [LangSmith](API/monitoring.py), and [Ollama](Integrations/chat_models.py).

## 11. Walkthrough, decisions, and verification

### 11.1 Trace an INC-001 investigation

1. Ask “Why did payments fail around 2 a.m.?” in V1 or through `investigate_issue`. The API assigns an investigation UUID, uses it as the first turn ID, generates a separate graph thread UUID, and queues the request at revision 1.
2. The date and timezone can be clarified. For the pilot example, use `2026-12-15T02:00:00+05:30`. Commander plans around 01:45–02:15 IST and searches authorized services relevant to checkout.
3. At 01:58:04 IST, a deployment event records the fraud database pool limit changing from 50 to 5. The first synthetic request encounters pool exhaustion at about 02:05:31, followed by the payment-side fraud timeout and gateway HTTP 504 on the same trace. Separate metric records show gateway timeout rate rising from 0.2% to 27% and payment success dropping from 98.6% to 71%. Each rate uses its own denominator. Inspect a checked-in trace with the command below.
4. Oracle retrieves candidate windows. Request and deployment groups compete on relevance, the V1 change slots keep up to two relevant change groups, and the timeline builder fetches exact records. Analyst proposes a causal chain if supported and Skeptic compares it with contradictions and coverage. Source presence, temporal ordering, matching values, affected service and joined request records establish different parts of that chain.
5. When the conclusion supports actionable remediation and a runbook applies, the engineer sees a proposed action. The graph records the review and opens a cited draft report for approval. The browser can open the original source line from a citation and download the report for that turn.
6. “What was the configured pool value?” can be answered from prior findings. “Investigate a different authorized time” can trigger consent and a new investigation turn. “Show source `<event-id>`” can resolve one exact source when that ID belongs to the preceding timeline. Each keeps the original investigation link.

```sh
python3 -m syntheticDataGenerator trace syntheticDataGenerator/examples/daily e0000000000014
```

See [synthetic incident source](syntheticDataGenerator/payloom/incidents.py), [workflow tests](Agents/test_workflow.py), and [live acceptance harness](Agents/test_live_acceptance.py).

### 11.2 High-level implementation decisions

| Decision | Effect and trade-off |
| --- | --- |
| Freeze source identity and store exact event membership | Every retained citation has a replayable object and line identity. Ingestion and source resolution must check data integrity independently of model output. |
| Use time-window documents and exact-code rank fusion | Semantic search covers paraphrases while explicit codes and known event names can promote narrow matches. Small fixed windows, per-service budgets and grouping improve tractability; a capped shortlist can still omit relevant records. |
| Rerank trace/change groups, then resolve source events | A failing request can include multiple services and a preceding change can keep its own relevance. Compact input controls model size while complete group references survive. |
| Separate data, model reasoning and human decisions | Source identity, coverage, scope and allowed actions are enforced in code. Managed roles produce interpretations. The human checkpoint records explicit decisions and carries them across restarts. |
| Compute exact counts with scoped SQL | Counts use full matching authorized rows and named units. A sample of retrieved log records can support examples and qualitative findings. |
| Share one V1 API between browser and MCP | Decisions, links, audit, idempotency and checkpoints stay consistent across surfaces. The MCP adapter can remain a small protocol translation layer. |
| Save API and graph state independently | The API can serve history, event replay and status while the graph preserves execution continuity. Separate commit boundaries require explicit recovery reconciliation. |
| Summarize prior turns and ask before a new scope search | Simple follow-ups can use prior evidence. New retrieval is visible to the engineer and stays bounded by the pinned dataset and policy. |
| Record content-free timing telemetry | Supports identifying slow stages and provider failures without sending investigation content to LangSmith. |

### 11.3 Verification and limits of the evidence

- The guide's HTTP inventory was checked against both generated OpenAPI schemas and its MCP inventory against the four tool registrations. The section and source links were also checked. The Python verification for this guide yielded **286 passed, 9 skipped, and 1,431 passing subtests**. The suite uses fixtures for many OCI and Oracle boundaries.
- The repository includes opt-in checks for Oracle/OCI retrieval, crash/restart and checkpoint handling, larger synthetic corpora, and live browser workflows. For their prerequisites and recorded results, use [LOCAL_SETUP.md](LOCAL_SETUP.md), [retrieval acceptance](RAG/retrieval/README.md), and [performance handoff](PAYLOOM_PERFORMANCE_HANDOFF.md).
- The golden evaluator collects before/after retrieval event recall against synthetic reference criteria, checks timeline citation membership, and screens reports with keywords. Reference answers are used for scoring after the run. Keyword matches and source-ID membership are proxies. The checked-in notes report targeted live successes, with full post-fix golden and independent semantic review still open. See [V1 golden evaluator](evaluation/golden.py) and [session evaluator](evaluation/session_golden.py).

```sh
PYTHONPATH=.:syntheticDataGenerator .venv/bin/python -m pytest --import-mode=importlib \
  API Agents Application Integrations RAG/retrieval RAG/ingestion/pilot syntheticDataGenerator/tests -q
```
