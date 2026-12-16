# Local investigation API

Run the INC-001 review workspace from the repository root with `python -m API.local_chat`. The server binds to `127.0.0.1:8765` and serves the built React client. Use `--port` to select another local port. [Setup and review steps](../UI/README.md)

| Method and path | Result |
| --- | --- |
| GET /api/v1/rooms | INC-001 and the current evidence source |
| GET /api/v1/model-profiles | Eligible on-device profiles, their availability and the default |
| POST /api/v1/rooms/INC-001/sessions | A fresh session owned by the local browser cookie |
| GET /api/v1/sessions/{id} | The owner’s turns, measured durations, agent activity and cited timeline |
| POST /api/v1/sessions/{id}/turns | Submit a question and model with an Idempotency-Key header. Returns a queued turn and HTTP 202. Poll the session for completion. |

Session state is stored in SQLite under `.local/inc001-chat` or the private directory specified by `PAYLOOM_CHAT_DATA`. The loopback service uses an HTTP-only, same-site browser cookie for access to its sessions. Refreshing the same tab restores its session. A new tab can start an independent chat. Incoming records and questions are redacted before the local model call. Network deployment requires a separately authenticated application service.

The default evidence source is a small redacted INC-001 excerpt included for the walkthrough. To review the full frozen local export, set `PAYLOOM_ROOM_SNAPSHOT` to the verified pilot export with `date`, `sources` and `events`. Both modes use local deterministic search and the shared exact timeline and citation-resolution functions. This path does not invoke cloud retrieval or reranking.

## Use the team retrieval and model pipeline

The snapshot is the default local review mode. To bind the room to an existing Oracle READY pilot, install the dependencies in `RAG/retrieval/requirements.txt` and set `PAYLOOM_TEAM_DATASET_ID` in the server environment. Use `PAYLOOM_ENV_FILE` for the private retrieval configuration. The application's room, service and time scope is fixed server-side. See the retrieval guide for read-only database access and OCI GenAI configuration. [Team retrieval setup](../RAG/retrieval/README.md)

In this mode Auto and **OCI · Gemini 2.5 Flash** use the team's existing Cohere embedding, Oracle search, Cohere reranking, Gemini assessment and timeline resolution. The cited assessment supplies the response in the same turn. The model duration measures the assessment call. End-to-end time includes retrieval and citation resolution. Each conversation is pinned to its evidence source.
