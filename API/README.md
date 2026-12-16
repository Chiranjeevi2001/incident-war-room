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
- `GET /api/v1/investigations/{id}/events` streams SSE events. Each event has an increasing `id`, a named type, and JSON data. `Last-Event-ID` resumes delivery; comment heartbeats keep idle connections open.
- Clarifications, remediation reviews, runbook-gap solutions, runbook publication approval, report reviews and edited-report confirmation each have dedicated POST endpoints. Mutations require `Idempotency-Key` and `expected_revision`.

SSE `stage` data includes an allowlisted `stage`, `status` (`started`, `completed`, `paused`, or `failed`) and a short UI message. It contains no prompts or model reasoning. Fetch the investigation resource after reconnecting to refresh current state.

The API logs no event body or OCI response. Investigation state and SSE records can include user text and source evidence, so the Oracle application/checkpoint schema must be access controlled and retained appropriately. This demo has no authentication; do not expose its port to an untrusted network. Runbook recommendations and engineer decisions are recorded with the investigation. When an engineer supplies a procedure for a runbook gap, the graph pauses for an explicit publication approval. Approval appends the procedure to `syntheticDataGenerator/data/runbooks.json`; rejection leaves the catalog unchanged. The entry records the configured demo principal and UTC approval time, is marked `approved`, and has `risk: unassessed` until someone assesses it. Publication uses a file lock and atomic replacement. Keep a backup or version control for catalog changes.

The initial single-user demo trusts whoever can reach the API; its configured principal is an audit label, not authentication.
