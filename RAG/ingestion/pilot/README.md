# PayLoom incident ingestion

Load the INC-001 payment failure window for a selected daily partition. The importer reads the six services from the incident plan — API gateway, payments, fraud, ledger, database proxy and deployments — from `synthetic/payloom/<service>/YYYY-MM-DD_log.jsonl`. It selects original events from 01:45 inclusive to 02:15 exclusive in Asia/Kolkata.

## Setup

From the repository root, create a private Python environment. The pilot was exercised with Python 3.13.

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r RAG/ingestion/pilot/requirements.txt
```

Download the [WordPiece tokenizer file](https://huggingface.co/BAAI/bge-base-en-v1.5/resolve/a5beb1e3e6/tokenizer.json) to a local path. The importer verifies the pinned SHA-256. This tokenizer estimates chunk sizes. OCI Cohere Embed 4 computes the document vectors in Ashburn.

Set environment variables in your shell or local secret manager.

| Environment variable | Value to supply |
| --- | --- |
| `OCI_REGION` | `us-ashburn-1` |
| `OCI_CLI_CONFIG_FILE`, `OCI_PROFILE` | OCI configuration path and profile. Defaults are `~/.oci/config` and `DEFAULT`. Refresh an expired browser session before running. |
| `OCI_NAMESPACE`, `OCI_BUCKET_NAME` | Object Storage namespace and source bucket |
| `PAYLOOM_TENANCY_OCID`, `PAYLOOM_COMPARTMENT_OCID`, `PAYLOOM_BUCKET_OCID` | Expected source identities. The OCI profile, bucket and compartment must match. |
| `PAYLOOM_DB_USER`, `PAYLOOM_DB_DSN` | Dedicated Oracle loader account and DSN or wallet alias |
| `PAYLOOM_DB_PASSWORD` | Loader password. An interactive run prompts if omitted. |
| `PAYLOOM_DB_WALLET_DIR`, `PAYLOOM_DB_WALLET_PASSWORD` | Supply both when connecting with an mTLS wallet. |
| `PAYLOOM_TOKENIZER_PATH` | Path to the downloaded tokenizer JSON |
| `PAYLOOM_PILOT_WORK` | Private checkpoint directory outside the checkout, owned by the loader user with permissions `0700` |

The OCI identity needs source bucket metadata and object read access and permission to call the embedding model. The database loader needs table, index and view creation privileges and quota in its schema.

## Run and repeat

```sh
python -m RAG.ingestion.pilot.pilot --date 2026-12-15
```

For an isolated evaluation loader schema, add `--evaluation` to import all eight services in five exact slices around the four planted incidents and a normal-traffic control. The snapshot records each covered interval separately; requests spanning a gap are reported as partial coverage. This mode can incur substantial embedding charges and must use a dedicated test schema.

Choose a date with all six complete daily objects. The command verifies source sizes, ETags and checksums, redacts events using the generator's serializer, and keeps their original one-based line numbers. It groups events by service and clock-aligned two-minute window. Busy windows split around 800 estimated tokens with up to two events carried into the next chunk. An oversized single event stays whole. The embedding request uses `SEARCH_DOCUMENT`, 1,536 FLOAT32 dimensions and truncation disabled.

Successful embedding batches are cached in the private work directory. The database publishes a reconciled dataset in one transaction and the importer reads it back through the published views. The receipt prints the dataset ID, event and chunk counts and verification results. Run the same command again using the same work directory and immutable inputs. Expect `reused: true`, the same dataset ID and counts, and zero new document vectors. A new local cache can incur embedding calls even for an existing database dataset.

## Evidence and scope

The verified December 15 pilot produced **2,585 events, 404 embedded chunks and 3,201 chunk-event links**. Every event had a source citation. Two imports produced identical counts and the second reused the published dataset. These counts apply to that specific snapshot. The bounded importer accepts up to 5,000 selected events and 2,000 chunks per run. The full eight-service, 48-hour import is separate work.

| READY-only view | Data |
| --- | --- |
| `PLP1_R_SOURCES` | Object identity, checksum and selected event count |
| `PLP1_R_EVENTS` | Original redacted event, service, trace ID, timestamp and source line |
| `PLP1_R_CHUNKS` | Chunk text, parent window, token estimate and embedding |
| `PLP1_R_CHUNK_EVENTS` | Ordered chunk-to-event membership, including deliberate overlap |

Join using the dataset ID as well as the relevant source, chunk or event ID. Database timestamps are UTC. The sample SQL returns the cited original records in time order. [Trace query](trace.sql)

Run the offline pilot tests from the repository root after installing dependencies.

```sh
python -m unittest RAG.ingestion.pilot.test_pilot
```
