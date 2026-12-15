# Grouped incident retrieval

This is an internal Python component for the backend. It uses the existing Oracle
pilot views and OCI models. It creates no tables, changes no logs, and runs no
remediation. The HTTP API and Commander remain separate work.

## Flow and limits

1. Validate the principal's dataset, services and permitted time range.
2. Embed the search query with Cohere Embed 4 (`SEARCH_QUERY`, 1536 FLOAT32).
3. Filter Oracle by dataset, service and parent-window overlap before ranking.
   Exact Oracle/HTTP codes join cosine ranks through reciprocal rank fusion
   (`k=60`). Keep at most 15 source windows per service.
4. Expand authorized original events and WARN/ERROR traces in batches. Build
   request groups, separate change groups and unlinked observation groups.
5. OCI Rerank 4 Fast reads one compact document per group and returns the combined
   top 30. There are no reserved deployment/configuration slots.
6. Gemini 2.5 Flash assesses up to three leads. Code validates every citation and
   computes the score. Return one credible lead and up to 12 groups.
7. Fetch the selected original events and WARN/ERROR siblings with one SQL query.
   Return every scoped event, deduplicated and ordered. There is no 60-event cap.

Only the compact request text collapses identical repeated WARN/ERROR records.
All original IDs remain available. Different attempts, retry outcomes, numeric
measurements and requests remain separate. Shortened group displays are marked.
Known successful operations (including recovered ERROR/WARN stages) cannot serve
as failure impact or the primary failure mechanism. Original recovery records
remain available as counter-evidence. The assessor uses compact call-local
references; every returned citation is restored to its actual immutable ID.

The four assessed signals score 0/half/full points: specificity 30, affected match
25, corroboration 20 and timing 15. Unknown earns zero and remains visible. OCI
adds `10 * relevance_score`. The result is an investigation priority, not a
probability or a confirmed root cause. The RCA/Skeptic still verify the lead.

The combined top 30 can omit the initiating change. The component reports gaps and
suggests follow-ups; it does not run hidden investigative loops. The Commander
gets a targeted change-search suggestion when relevant retrieved changes miss
the combined shortlist. Those changes are not inserted into the assessor's input.
The Commander
owns the maximum two extra rounds. Pass the previous `EvidenceSelection` to reuse
its source evidence. It is re-read and authorized within the new active window.

## Use inside the backend

Create one runtime at backend startup, then a server-owned policy context for
each investigation. Reuse the runtime's connection pool and OCI client.

```python
from RAG.retrieval import (
    create_runtime, TimeWindow, RetrievalRequest, retrieve_evidence, build_timeline,
)

runtime = create_runtime("/run/secrets/retrieval.env")
window = TimeWindow(start="2026-12-15T01:45:00+05:30",
                    end="2026-12-15T02:15:00+05:30")
context = runtime.context(
    principal_id=authenticated_engineer_id,
    allowed_datasets=authorized_dataset_ids,
    allowed_services=authorized_service_ids,
    permitted_window=authorized_investigation_window,
)
request = RetrievalRequest(
    dataset_id=pinned_ready_dataset_id,
    question="Why did payments fail around 2 a.m.?",
    search_query=commander_plan.search_query,
    affected_services=["payments-svc"],
    services=commander_plan.services,
    window=window,
)
selection = retrieve_evidence(context, request, prior_evidence=None)
timeline = build_timeline(context, selection)
# runtime.close() at backend shutdown
```

`context` is trusted application policy, never client/model JSON. It carries the
permitted window, allowed dataset IDs and services. Every lookup enforces them.
Trace expansion can cross the Commander's selected services, but stays within
the authenticated allowlist and active time window. A wider follow-up requires a
new validated plan and, if necessary, a wider server-authorized context.

The synchronous functions can run in a backend worker/thread; do not block an
async event loop with them. No extra retrieval HTTP service is needed.

`EvidenceSelection` includes groups, lead, coverage, unknowns, follow-up suggestion,
search/group/rerank order, truncation metadata and stage timings. `TimelineResult`
contains exact events with original timestamp strings, structured fields and source
references. Event IDs are immutable hashes qualified by dataset. Source line
numbers are one-based within the frozen object; they are not global numeric IDs.

Low-level exports remain available:

```text
search_chunks(context, dataset_id, services, window, query, limit=15)
get_chunk_events(context, dataset_id, chunk_ids, services, window)
get_trace_events(context, dataset_id, trace_id, services, window, limit=None)
resolve_events(context, dataset_id, event_ids)
```

`search_chunks` includes the clipped original events used to render its windows.
`resolve_events` uses the context's permitted window. RRF scores sort descending;
cosine distance sorts ascending. OCI relevance sorts descending. No vector leaves
the adapter. Lookup and model failures raise `RetrievalError` with a safe `code`;
they are not an insufficient-evidence conclusion.

## Local configuration

Use a private env file outside the checkout. The loader reads it explicitly with
interpolation disabled; process environment values override file values. Keep file
permissions `600` and the containing directory/wallet `700`.

```dotenv
PAYLOOM_DB_USER=YOUR_READER
PAYLOOM_DB_PASSWORD='YOUR_PASSWORD'
PAYLOOM_DB_DSN=YOUR_WALLET_ALIAS_OR_TLS_DESCRIPTOR
PAYLOOM_DB_WALLET_DIR=/absolute/path/to/wallet
PAYLOOM_DB_WALLET_PASSWORD='YOUR_WALLET_PASSWORD'
OCI_CLI_CONFIG_FILE=/absolute/path/to/.oci/config
OCI_PROFILE=AIHackathon
OCI_REGION=us-ashburn-1
PAYLOOM_COMPARTMENT_OCID=ocid1.compartment.oc1..YOUR_VALUE
```

Wallet settings are optional for an already enabled wallet-free TLS connection.
`PAYLOOM_DB_SCHEMA` can name a different owner of the pilot objects. Optional
`PAYLOOM_OCI_KEY_FILE` overrides a profile's key path, which is useful for mounted
container secrets. All SQL data values are bound; a schema name is validated.

The runtime database account should have CREATE SESSION and SELECT on
`PLP1_DATASETS`, `PLP1_R_SOURCES`, `PLP1_R_EVENTS`, `PLP1_R_CHUNKS` and
`PLP1_R_CHUNK_EVENTS`. Provision grants as the database owner; the component never
creates users or changes privileges. The current local owner credentials are used
only for SELECT-based acceptance checks.

## Test locally first

From the repository root:

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r RAG/retrieval/requirements.txt
.venv/bin/python -m unittest RAG.retrieval.test_retrieval RAG.ingestion.pilot.test_pilot
.venv/bin/python -m RAG.retrieval --live-check \
  --env-file "$HOME/.config/payloom/retrieval.env" \
  --output .local/retrieval-validation-local.json
```

The live check is opt-in and makes billable OCI calls. It uses the documented P1
snapshot by default (`--dataset-id` overrides it), executes up to two explicit
test follow-ups, checks the cause-to-impact chain, verifies HTTP-code retrieval
and clips a narrow boundary window. It saves search, OCI and investigation order
for comparison. Its fixed follow-up plans are acceptance fixtures, not a production
Commander. The evaluation answer key is never read by runtime or model code.

The current larger snapshot covers six services, 01:45–02:15 IST on 15 December
2026. The other incidents and 05:00 case have offline source fixtures. Their full
live retrieval/accuracy checks require broader ingestion. Missing coverage is
reported as partial/unknown, never as a healthy service.

## Docker and Compute

Build from the repository root after local checks:

```sh
docker build -f RAG/retrieval/Dockerfile -t payloom-retrieval:local .
docker run --rm payloom-retrieval:local
```

If the local corporate proxy cannot verify Docker Hub's download CDN, the same
build can use Google's [Docker Hub cache](https://docs.cloud.google.com/artifact-registry/docs/pull-cached-dockerhub-images)
while keeping TLS verification enabled:

```sh
docker build --build-arg PYTHON_IMAGE=mirror.gcr.io/library/python:3.13-slim \
  -f RAG/retrieval/Dockerfile -t payloom-retrieval:local .
```

The default command runs offline component tests. This is a component image/test
target; the backend owner adds the application startup command when integrating.
The test image selects OpenSSL's portable ARM path (`OPENSSL_armcap=0`) because
the local ARM VM crashes during native CPU-feature detection. TLS verification
and cipher policy remain enabled. See [OpenSSL's capability override](https://docs.openssl.org/master/man3/OPENSSL_armcap/).
Native Compute images can use automatic capability detection after validating
their own CPU/runtime combination. Build for the Compute instance's CPU platform.
The root `.dockerignore` is an allowlist for this image. Extend it deliberately
when adding backend application paths.

For a local live container check, mount the env file, wallet, OCI config and key as
read-only files. Override their host paths for the container. Replace the key path:

```sh
docker run --rm --user "$(id -u):$(id -g)" \
  --mount "type=bind,src=$HOME/.config/payloom/retrieval.env,dst=/run/secrets/retrieval.env,readonly" \
  --mount "type=bind,src=$HOME/.config/payloom/wallet,dst=/run/secrets/wallet,readonly" \
  --mount "type=bind,src=$HOME/.oci/config,dst=/run/secrets/oci-config,readonly" \
  --mount "type=bind,src=/absolute/path/to/api-key.pem,dst=/run/secrets/oci-key,readonly" \
  -e OCI_CLI_CONFIG_FILE=/run/secrets/oci-config \
  -e PAYLOOM_OCI_KEY_FILE=/run/secrets/oci-key \
  -e PAYLOOM_DB_WALLET_DIR=/run/secrets/wallet \
  payloom-retrieval:local python -m RAG.retrieval --live-check \
    --env-file /run/secrets/retrieval.env
```

On Compute set `PAYLOOM_OCI_AUTH=instance_principal`. Give its instance dynamic
group permission to invoke the configured embedding, rerank and chat models.
Mount only database configuration/wallet secrets there; a local OCI profile/key
is unnecessary with instance principals. Ensure the container service user can
read its mounted secrets and that the VM can reach the database and OCI endpoint.
An instance principal authorizes OCI inference; database authentication is separate.

Keep credentials and wallets outside the image/build context. The provided image
contains component code, the shared redactor/service map and tests, not raw logs
or the evaluation answer key. Local and container checks precede Compute rollout.
