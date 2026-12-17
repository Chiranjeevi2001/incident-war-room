# PayLoom Incident War Room

PayLoom generates logs for a payment platform with eight services. Each dataset includes incidents with known causes so investigators can follow a payment across services and check their conclusions against the original events.

The generator can generate a local corpus, stream events for a local consumer, look up a trace, or publish redacted daily partitions directly to a private OCI Object Storage bucket.

## Architecture guide

[Read the end-to-end architecture](ARCHITECTURE.md) for the data pipeline, investigation graph, follow-ups, HTTP APIs, and MCP integration.

The system overview shows where an engineer’s question and a new ingestion-triggered case enter the same investigation workflow. The remaining views cover LangGraph transitions, OCI model bindings, and the rules for opening or reusing a case. The five agent roles run as the graph reaches their nodes. [Open the diagram in Excalidraw](https://excalidraw.com/#json=vepM0jOqCuV7mROluq6d4,vz8jf15q_BKuGCqCigEG9w) · [Editable diagram source](docs/PayLoom.excalidraw)

## Open the local incident room

Enter INC-001, choose a local chat model, ask about the 2 a.m. payment failures and inspect the source lines in the resulting timeline. The workspace runs on loopback and keeps each browser’s session history on this machine. [Run and review the chat](UI/README.md)

## Proactive Warroom

Choose **Proactive Warroom** to see investigations opened when a log dataset becomes ready. Checkout availability and latency rules open a case with the measurements that triggered it. Open the investigation to follow the cited service timeline and review the proposed runbook. The comparison shows how Oracle One-Class SVM scored the same service windows. Human review and remediation decisions use the existing War Room graph. [Run the local replay or configure the ingestion feed](UI/README.md#proactive-warroom)

### Test the proactive Analyst with OCI Gemini

With an active `PAYLOOM` security-token profile in `us-ashburn-1`, set `OCI_CLI_CONFIG_FILE` to the local OCI config path and `PAYLOOM_COMPARTMENT_OCID` to the authorized inference compartment. Use the project's proactive replay environment. The following command generates the fixed October sample, projects four READY ingestions, and writes one receipt per ingestion to a new directory.

```sh
python -m evaluation.proactive_evidence --gemini-analyst --out ./.local/gemini-run-01
```

The rules open the night and sale investigations. Gemini 2.5 Flash receives a short list of synthetic observations at the Analyst node. The local skeptic checks its cited evidence before the human review gate. Quiet and overlapping snapshots exercise case suppression and reuse. Omit `--gemini-analyst` for a deterministic comparison. For a replay with recorded Oracle One-Class SVM scores, pass `--scores` with the matching local score receipt. `--state-dir` retains private graph checkpoints for UI review. The interactive synthetic replay also accepts `--gemini-analyst`.

Invocation uses OCI on-demand inference. The browser and generated files need no Google key. Oracle routes Ashburn Gemini requests to Google in the US. The live-feed graph uses its separately configured managed agent endpoints. [Oracle Gemini routing](https://docs.oracle.com/en-us/iaas/Content/generative-ai/google-gemini-regions.htm)

## Try a payment trace

Use Python 3.10 or newer. From the repository root:

```sh
python3 -m syntheticDataGenerator trace syntheticDataGenerator/examples/daily e0000000000014
```

This checked-in example includes five observations across the gateway, payments and fraud services. Each observation has a service, timestamp and source line. Follow the fraud pool exhaustion through the payment retry to the gateway’s HTTP 504.

## Generate and publish logs

```sh
cd syntheticDataGenerator
python3 -m payloom generate --run-id local-demo --lines 10000
```

A full run generates 300,000–500,000 records across eight services over 48 simulated hours. Local two-day runs use `synthetic/payloom/<run-id>/<service>/YYYY-MM-DD_log.jsonl`. The generator plants four incidents, retains shared payment trace IDs and redacts synthetic credential and customer fields during serialization.

For daily uploads, run `python3 -m payloom publish-day` from the component directory. It writes eight objects to `synthetic/payloom/<service>/YYYY-MM-DD_log.jsonl` and verifies their checksums. Use `--dry-run` to preview the same keys and checksums offline. The generator guide includes environment setup, backfills and the 09:00 IST cron entry. [Generator commands and OCI setup](syntheticDataGenerator/README.md) · [CLI entry point](syntheticDataGenerator/payloom/__main__.py) · [Blank environment template](syntheticDataGenerator/.env.example)

## Ingest incident logs into Oracle 26ai

The INC-001 importer reads six service partitions, filters the 01:45–02:15 IST window and stores the original events, source-line references and embedded chunks in Oracle. The ingestion guide covers credentials via environment variables, local setup, reruns and verification. [Run the ingestion pilot](RAG/ingestion/pilot/README.md)

## Project modules

| Module | Contents in this release |
| --- | --- |
| [syntheticDataGenerator](syntheticDataGenerator/README.md) | Working producer, OCI publisher, trace lookup, service catalog, evaluation data, sample logs and tests |
| [RAG](RAG/README.md) | Oracle ingestion pilot, embedded log chunks and read-only evidence views |
| [Agents](Agents/README.md) | Investigation roles and evidence handoffs |
| [Tools](Tools/README.md) | Evidence lookup and correlation operations |
| [Integrations](Integrations/README.md) | Provider adapters and the location of the working producer-side OCI integration |
| [Application](Application/README.md) | Investigation lifecycle and review state |
| [API](API/README.md) | Request, progress and result boundaries |
| [UI](UI/README.md) | On-call conversation and citation display |
| [Telemetry](Telemetry/README.md) | Retrieval, generation and end-to-end timing definitions |

The generator, Oracle ingestion pilot, investigation graph and backend API are executable. The [INC-001 chat UI](UI/README.md) runs against the session API in `API.local_chat`. The [investigation API](API/README.md) runs the LangGraph workflow.

## Run the generator tests

```sh
cd syntheticDataGenerator
PAYLOOM_FULL_TEST=1 python3 -m unittest discover -v
```

The suite checks the line budget, service and level mix, incident chains, trace joins and redaction. OCI tests use a simulated client to exercise uploads, integrity checks and interrupted-run recovery.
