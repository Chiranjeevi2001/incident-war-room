# Incident investigation graph

The LangGraph workflow handles scope and clarification, scoped retrieval, evidence ranking and timeline construction, root-cause hypotheses, a skeptic review, runbook selection or a gap, engineer decisions, and report review. It records proposed actions and never executes remediation. When an engineer supplies a procedure for a runbook gap, an explicit approval publishes it directly to the shared catalog.

The Commander can return a timezone-aware incident time extracted from the question or a clarification. If the structured input and Commander result both lack one, the graph asks for the date, time and timezone without searching. A supplied structured time takes precedence over the model result. The first search always uses 15 minutes on each side of the resolved time. On the first and second deeper-search rounds, the graph expands the previous and newly proposed window by up to 15 and 30 minutes on each side, respectively. Expansion stops at the authorized time boundaries and the six-hour maximum; a proposed union above six hours is rejected. Current candidates are replaced each round, while earlier timeline event IDs are re-resolved against the active authorized scope before being included again. A follow-up fails rather than silently retaining inaccessible prior events. Model extraction of natural-language dates still requires live evaluation.

The Skeptic must identify a nonblank evidence gap before the graph starts a deeper search. If two runbook revisions are requested without approval, the graph records the final proposal snapshot, reviewer, UTC review time and `revision_limit_reached`, then proceeds to the report with the unresolved decision.

When multiple hypotheses exist, the Skeptic must identify which one is supported before runbook selection. The graph checks a catalog entry against services represented in that hypothesis's cited events and recognized deployment-change targets; merely searching a service does not make its runbooks applicable. The supplied catalog contains only IDs, titles, risks and service lists. It cannot establish approval status, environment applicability, execution preconditions or complete procedures; the engineer must assess these separately. The graph records a review decision and never executes remediation.

Before the Analyst receives a timeline, the graph sends the evidence content through OCI Guardrails in batches of at most 8,000 ASCII characters. Validated event timestamp fields are omitted from this detection input to avoid telephone-number false positives; the unmodified timestamps remain in state and in the Analyst payload. Messages, structured fields, IDs and source metadata remain in the checked input. An individual record that cannot fit in a batch is rejected; text split across different records or batches is not guaranteed to be detected as one attack.

`runtime.configured_investigator` builds the OCI clients, evidence store, shared retrieval processing and Oracle checkpointer for a trusted backend `AccessPolicy`. The caller keeps the context open while serving requests. The graph accepts its ranking and timeline implementation through `ProcessingPort`; the default `SharedProcessing` uses the merged retrieval module's grouping, OCI reranking and timeline helpers. Reasoning uses the OCI managed Agents endpoints; the separate assessment model in `RAG.retrieval.retrieve_evidence` is not invoked by this graph.

The evidence and processing ports return typed `EvidenceBatch`, `RankingBatch`, and `TimelineBatch` results. Ranking passes the selected evidence groups to the timeline builder directly; chunk-level scores are for display and do not determine which traces survive. Source coverage is recorded separately from per-service candidate, rerank shortlist, and timeline selection caps. Warnings accumulate in `retrieval_warnings` across rounds and are supplied to the Analyst, Skeptic and Scribe. The backend/UI should surface these warnings alongside the report rather than relying on the Scribe to repeat them.

The HTTP API persists investigation lifecycle records and human decisions in Oracle; the graph checkpointer persists execution state. A checkpoint/application schema must permit the required table setup. Runbook suggestions and engineer decisions are recorded. Approved gap procedures are appended to `syntheticDataGenerator/data/runbooks.json` with the configured demo principal and approval time. The write is idempotent by runbook ID and protected by a process lock. The catalog entry is marked `risk: unassessed` so approval records permission to publish, not a safety assessment.

Report edits are reviewed against the original report ID. The graph checks cited event IDs against the timeline and source store, then pauses with the edited text and an explicit warning that the meaning of the edits has not been independently verified. The engineer can confirm the edit or cancel and return to review. A confirmed edit receives a new report ID; the review records both versions. The future API/UI must surface this additional confirmation and enforce the proposed HTTP-level revision and idempotency contract.

OCI endpoints with sessions enabled require session management permission. The agent adapter first attempts a stateless call; when OCI explicitly requires a session, it creates a fresh session for that call and attempts to delete it afterward. Graph checkpoints, rather than OCI sessions, retain workflow state. Failed session cleanup is logged without exposing session IDs.

Run the offline workflow, integration, retrieval and ingestion tests from the repository root:

```sh
python -m unittest Agents.test_runtime Agents.test_policy Agents.test_guardrails Agents.test_workflow Agents.test_integration Agents.test_oci_agents Agents.test_checkpoint_restart Agents.test_live_acceptance.AcceptanceDriverFixtureTest Agents.test_live_acceptance.AcceptanceDriverProcessTest RAG.retrieval.test_retrieval RAG.ingestion.pilot.test_pilot -v
```

These tests use fixture data and in-memory checkpoints. The optional restart test uses a temporary SQLite file and requires `langgraph-checkpoint-sqlite`; it is skipped when that package is absent. None verifies live OCI models, real Oracle SQL, network access or Oracle checkpoint persistence. To see node start/completion, pause, and error-type logs, configure Python's logging for the `Agents` namespace at `INFO` level. Log messages omit incident content, credentials and raw evidence.

Run the optional full-volume test separately:

```sh
PAYLOOM_VOLUME_TEST=1 python -m unittest Agents.test_volume_pipeline -v
```

It generates 300,000 JSONL records into a temporary directory, verifies the file layout, services, trace IDs and log-level distribution, then follows the incident evidence into a reviewed graph report and verifies the cited change against its source line. The test uses a local in-memory store and deterministic embedding, reranking and agent substitutes; it is not an OCI, Oracle SQL, retrieval-relevance or RCA-accuracy benchmark.

To test real OCI embedding, reranking and Guardrails together with a local evidence fixture and mock reasoning (billable OCI requests):

```sh
PAYLOOM_PARTIAL_LIVE_TEST=1 PAYLOOM_ENV_FILE=/secure/path/to/payloom.env \
  python -m unittest Agents.test_live_partial -v
```

This partial live test does not exercise the managed reasoning endpoint, Oracle SQL, or Oracle checkpoint persistence. Those require the separate live acceptance test and working connections.

Once all endpoints and both databases are reachable, set `PAYLOOM_DATASET_ID` to the verified READY pilot snapshot and run the opt-in P1 end-to-end acceptance test:

```sh
PAYLOOM_LIVE_ACCEPTANCE=1 PAYLOOM_ENV_FILE=/secure/path/to/payloom.env \
  python -m unittest Agents.test_live_acceptance.LiveAcceptanceTest -v
```

The test makes billable OCI calls and creates or migrates checkpointer tables in the configured checkpoint schema. Use a test schema. Four separate processes start the investigation, resume clarification, resume the remediation-review or runbook-gap pause, and approve the report. It verifies that the supported hypothesis cites the source 50-to-5 pool change. It records decisions only; it does not execute remediation. If the model finds a runbook gap, that run does not exercise remediation approval. This P1 test does not cover incidents outside the pilot's 01:45–02:15 IST snapshot.
