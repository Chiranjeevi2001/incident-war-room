# Investigator configuration

Keep credentials in a private environment file and never commit or paste them into chat. The OCI SDK profile and private key stay outside the repository. `.env.example` lists the supported variable names; it contains no credentials.

`configured_investigator` reads **process environment variables**. It does not automatically load a `.env` file. If an application chooses to use one, it can call `load_dotenv(path, override=False, interpolate=False)` before constructing the runtime, so existing environment variables take precedence and password text is not interpolated.

Configure one endpoint ID for each of the five roles and `PAYLOOM_AGENT_REGION`. IDs can refer to the same endpoint or distinct endpoints. Model selection is configured in OCI. For a session-enabled endpoint the adapter creates a fresh session per reasoning call and attempts to delete it afterward; the identity needs the corresponding session permissions. LangGraph checkpoints retain the investigation state.

Configure the Guardrails and embedding compartment IDs and regions independently. The same OCI identity must be authorized for `ApplyGuardrails`, query embeddings and reranking. The READY evidence account needs `SELECT` on `PLP1_DATASETS` and the four `PLP1_R_*` views.

Database connection variables use separate prefixes:

| Connection | User, password and DSN | Optional wallet directory and password |
| --- | --- | --- |
| Evidence | `PAYLOOM_DB_USER`, `PAYLOOM_DB_PASSWORD`, `PAYLOOM_DB_DSN` | `PAYLOOM_DB_WALLET_DIR`, `PAYLOOM_DB_WALLET_PASSWORD` |
| Checkpoints | `PAYLOOM_CHECKPOINT_DB_USER`, `PAYLOOM_CHECKPOINT_DB_PASSWORD`, `PAYLOOM_CHECKPOINT_DB_DSN` | `PAYLOOM_CHECKPOINT_WALLET_DIR`, `PAYLOOM_CHECKPOINT_WALLET_PASSWORD` |

The checkpoint adapter also accepts the older `PAYLOOM_CHECKPOINT_DB_WALLET_DIR` and `PAYLOOM_CHECKPOINT_DB_WALLET_PASSWORD` spellings. Conflicting values are rejected. When a wallet directory is configured, its password is required. A wallet-free TLS connection can omit both wallet variables if the database and network allow it. The checkpoint schema must permit `AsyncOracleSaver.setup()` to create and migrate its tables; keep the runtime context open while serving requests.

`PAYLOOM_DATASET_ID` is a deployment setting for the application/test driver; the graph receives the dataset ID in `IncidentState`, and the trusted `AccessPolicy` must authorize it. The retrieval team's [live-check driver](../RAG/retrieval/__main__.py) contains a pilot dataset ID, but it must be confirmed as READY in the actual database rather than assumed to exist in a different tenancy or schema.

Set `PAYLOOM_DB_SCHEMA` when the evidence tables and views belong to a different Oracle schema than the database login. Leave it blank to use the login's default schema. The login still needs SELECT privileges on that schema's evidence objects.

The application must construct the policy from authenticated identity and maintain the mapping of incident IDs to returned thread IDs. The current service restricts resume to the same principal that owns the investigation. The default `SharedProcessing` adapter integrates the repository's scoped search, ranking and timeline components; another implementation may be injected through `ProcessingPort`. API persistence, idempotency, report publication and separate runbook owner review remain application responsibilities.

See the [agent README](README.md) for offline, volume and opt-in partial live tests. Successful partial tests do not establish that the managed agent endpoint, Oracle evidence database or Oracle checkpoint database works. Validate those separately in the target environment.
