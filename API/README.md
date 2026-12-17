# Investigation API

The backend exposes the graph through FastAPI under `/api/v1`. The API uses a configured demo principal, a READY dataset and the existing Oracle/OCI runtime. It is intended for controlled local use until the authentication team supplies a trusted principal and access policy.

## Run locally

Install the dependencies listed in `Agents/requirements.txt` and the retrieval and ingestion requirements. Configure the OCI and Oracle settings described in the [Agents guide](../Agents/README.md), set `PAYLOOM_DATASET_ID` to a READY dataset, and start the API from the project root:

```sh
python -m uvicorn API.app:app --host 127.0.0.1 --port 8000
```

The API is available on `http://localhost:8000`; OpenAPI docs are at `/docs`.

On startup, the API verifies that `PAYLOOM_DATASET_ID` is READY, derives permitted services and time bounds from its metadata, creates API metadata tables in the checkpoint database schema, and starts recovery for queued or interrupted graph work. The checkpoint schema therefore needs table creation privileges for both LangGraph and the four `PAYLOOM_API_*` tables. The evidence database identity remains read-only.

## API routes

- `POST /api/v1/investigations` starts an investigation; `GET /api/v1/investigations` lists them.
- `GET /api/v1/investigations/{id}` returns lifecycle state; `/evidence` returns paged timeline evidence; `/report` returns report and review state.
- `POST /api/v1/investigations/{id}/turns` submits a follow-up. When the graph requests another investigation, `POST /api/v1/investigations/{id}/followup-decisions` accepts `expected_revision` and a `yes` or `no` decision with an `Idempotency-Key`.
- `GET /api/v1/investigations/{id}/report.pdf?turn_id={turn_id}` downloads the selected investigation report with its authorized evidence. Omitting `turn_id` selects the latest investigation report.
- `GET /api/v1/investigations/{id}/events` streams SSE events. Each event has an increasing `id`, a named type, and JSON data. `Last-Event-ID` resumes delivery; comment heartbeats keep idle connections open.
- Clarifications, remediation reviews, runbook-gap solutions, runbook publication approval, report reviews and edited-report confirmation each have dedicated POST endpoints. Mutations require `Idempotency-Key` and `expected_revision`.

SSE `stage` data includes an allowlisted `stage`, `status` (`started`, `completed`, `paused`, or `failed`) and a short UI message. It contains no prompts or model reasoning. Fetch the investigation resource after reconnecting to refresh current state.

The API logs no event body or OCI response. Investigation state and SSE records can include user text and source evidence, so the Oracle application/checkpoint schema must be access controlled and retained appropriately. This demo has no authentication; do not expose its port to an untrusted network. Runbook recommendations and engineer decisions are recorded with the investigation. When an engineer supplies a procedure for a runbook gap, the graph pauses for an explicit publication approval. Approval appends the procedure to `syntheticDataGenerator/data/runbooks.json`; rejection leaves the catalog unchanged. The entry records the configured demo principal and UTC approval time, is marked `approved`, and has `risk: unassessed` until someone assesses it. Publication uses a file lock and atomic replacement. Keep a backup or version control for catalog changes.

The initial single-user demo trusts whoever can reach the API; its configured principal is an audit label, not authentication.

## INC-001 chat and session API

The React workspace uses this service for chat history, evidence and reports.

Run the INC-001 review workspace from the repository root with `python -m API.local_chat`. The server binds to `127.0.0.1:8765` and serves the built React client. Use `--port` to select another local port. [Setup and review steps](../UI/README.md)

| Method and path | Result |
| --- | --- |
| GET /api/v1/rooms | INC-001 and the current evidence source |
| GET /api/v1/model-profiles | Eligible model profiles, their availability and the default |
| POST /api/v1/rooms/INC-001/sessions | A fresh session owned by the local browser cookie |
| GET /api/v1/sessions/{id} | The owner’s turns, measured durations, agent activity and cited timeline |
| POST /api/v1/sessions/{id}/turns | Submit a question and model with an Idempotency-Key header. Returns a queued turn and HTTP 202. Poll the session for completion. |

Session state is stored in SQLite under `.local/inc001-chat` or the private directory specified by `PAYLOOM_CHAT_DATA`. The loopback service uses an HTTP-only, same-site browser cookie for access to its sessions. Refreshing the same tab restores its session. A new tab can start an independent chat. Incoming records and questions are redacted before the local model call. Network deployment requires a separately authenticated application service.

The default evidence source is a small redacted INC-001 excerpt included for the walkthrough. To review the full frozen local export, set `PAYLOOM_ROOM_SNAPSHOT` to the verified pilot export with `date`, `sources` and `events`. Both modes use local deterministic search and the shared exact timeline and citation-resolution functions. This path does not invoke cloud retrieval or reranking.

### Use the team retrieval and model pipeline

The snapshot is the default local review mode. To bind the room to an existing Oracle READY pilot, install the dependencies in `RAG/retrieval/requirements.txt` and set `PAYLOOM_TEAM_DATASET_ID` in the server environment. Use `PAYLOOM_ENV_FILE` for the private retrieval configuration. The server pins the dataset and allowed services. A continuous 48-hour snapshot lets the Commander choose a window of up to six hours. Dates default to the last imported IST day. See the retrieval guide for read-only database access and OCI GenAI configuration. [Team retrieval setup](../RAG/retrieval/README.md)

In this mode `auto` and `team-gemini` use Gemini 2.5 Flash. Other choices are `team-flash-lite` (Gemini 2.5 Flash-Lite) and `team-grok` (Grok 4.20). The selected model receives redacted questions and evidence via OCI for the current turn. Overnight investigations use Cohere embedding, Oracle search, Cohere reranking and the selected model for evidence assessment. When the model cites pool exhaustion, the Commander checks earlier settings and verifies a matching limit and failed trace. For certificate, ledger and saturation questions the API checks structured events directly in Oracle. Ledger counts use distinct payment IDs in the window. If OCI times out or is unavailable during a payment investigation, the Commander checks Oracle for a matching pool reduction, exhaustion, fraud timeout and gateway 504. It re-reads the trace before recommending a rollback. This path labels the service interruption and the use of direct Oracle evidence. Invalid model citations still stop the investigation. The model duration measures the assessment or planning call. End-to-end time includes retrieval and citation resolution. Each conversation is pinned to its evidence source.

On the two-day dataset, impact follow-ups use the last investigation even after a runbook review. The selected model chooses a measurement and up to two possible customer symptoms from a list for that incident. The server checks that choice and queries Oracle in the approved window. Sign-in failures count distinct request traces linking an expired certificate, a TLS failure and an HTTP 401. Several attempts may belong to one merchant. Other measurements cover ledger retries, checkout latency and payment rates. If the selected model is unavailable and only one measurement applies, the answer is labeled **Oracle · direct evidence**.

### Private Gemini fixture review

Run `python -m API.local_chat --gemini-fixture --port 8768` with the OCI SDK installed and a valid Ashburn security-token profile. Provide `OCI_CLI_CONFIG_FILE`, `OCI_PROFILE`, and `PAYLOOM_COMPARTMENT_OCID` in the server environment. Use a fresh `PAYLOOM_CHAT_DATA` directory for this review and clear the snapshot and team dataset overrides. Open the room, select **Gemini 2.5 Flash · synthetic excerpt** and submit the suggested 2 a.m. payment question.

Local retrieval resolves the checked-in evidence. Gemini receives the preset question and redacted candidate observations. Its selected citations must resolve to those records. Model call time measures the inference request. OCI Ashburn forwards this model to Google’s us-east4 endpoint with a US processing commitment. [Oracle Gemini routing](https://docs.oracle.com/en-us/iaas/Content/generative-ai/google-gemini-regions.htm)

### Local session history

SQLite binds a session to its browser owner, room and dataset. Startup migrates existing transcripts and indexes earlier completed evidence-bearing turns as report versions. A report version pins a terminal turn and its predecessors. Opening a conversation, report or original cited record reads persisted data. A 64-entry, revision-keyed cache holds session list pages for up to 30 seconds.

| Method | Local API path | Purpose |
| --- | --- | --- |
| GET | `/api/v1/rooms/{room}/sessions?offset=0&limit=40` | Browse the current owner's session titles and latest status |
| GET | `/api/v1/sessions/{sid}` | Restore the ordered transcript and the selected trace |
| GET | `/api/v1/sessions/{sid}/turns/{tid}/trace?event_id=…` | Load the request containing an original event in a completed answer. Uses the saved dataset and time window. Extra lines have an empty citation label and retain their source IDs. |
| PUT / DELETE | `/api/v1/sessions/{sid}/focus` | Pin an existing source using its turn ID and immutable event ID, or clear the pin |
| POST | `/api/v1/sessions/{sid}/turns/{tid}/decision` | Record an engineer review and create an immutable report version |
| GET | `/api/v1/sessions/{sid}/reports` | List saved versions |
| GET | `/api/v1/sessions/{sid}/reports/{version}` | Read that version's turns, evidence and recorded decision |

The CLI serves the compiled `UI/dist` by default. Set `PAYLOOM_UI_DIR` to use a separate local bundle when reviewing alongside an older server.

### Reviewing a session recommendation

A completed investigation can include a `proposal` with its catalog ID, service, title, reason, risk and allowed options. Post JSON such as `{"action":"approve","runbook_id":"RB-15","confirmation":"RB-15"}` to the decision endpoint. Use `reject` with the recommended ID or `swap` with an alternative. Approving a high-risk choice requires its exact ID in `confirmation`. The server validates the stored options against the current catalog. Reviews are scoped to the browser owner and source turn. An identical retry returns the original decision. A conflicting or superseded review returns HTTP 409. The session API records decisions only. It has no remediation execution tools.
