# Retrieval-augmented generation

The ingestion pilot loads a six-service incident window into Oracle 26ai. Each embedded chunk links to its original events and each event has an object key and one-based source line for citation. Retrieval and timeline consumers can read the published dataset through four views. [Ingestion setup, schema and checks](ingestion/pilot/README.md)

## Retrieve a payment trace

Use a dataset ID and a trace ID to follow one request in the database. For an offline example, use the sample daily files and compare the events to the generator’s answer key. [Trace SQL](ingestion/pilot/trace.sql) · [Sample daily files](../syntheticDataGenerator/examples/daily) · [Evaluation key](../syntheticDataGenerator/evaluation/answer_key.json)

## Grouped incident retrieval

[Retrieval component](retrieval/README.md): scoped hybrid window search, exact-event
deduplication, request/change groups, OCI top-30 reranking, validated Gemini lead
assessment, and up to 12 groups with a full ordered source timeline. Includes
offline tests, an opt-in Oracle/OCI acceptance check and a Docker test target.

## Continuous 48-hour import

Use the [pilot prerequisites](ingestion/pilot/README.md) for the OCI profile, compartment and non-admin loader account. This importer reads all eight service partitions on two consecutive IST dates. It needs permission to list buckets in that compartment and read the specified source. Use a private loader env file and a private checkpoint directory outside the repository. The existing pilot tables and views must already be provisioned.

```sh
python -m RAG.ingestion.full --start 2026-12-14 --bucket-id "$PAYLOOM_BUCKET_OCID" \
  --env-file "$HOME/.config/payloom/loader.env" --work "$HOME/.cache/payloom/full"
```

Each service has one document per two-minute window. For embedding, each document contains distinct redacted messages, levels and signal fields. Equal text reuses a Cohere Embed 4 vector. Original event IDs, trace IDs, timestamps, counts and one-based source lines remain in Oracle. The membership table links each event to its window. Counts and membership are checked before publication. Existing READY snapshots are preserved. To repeat an import, use the same inputs and cache directory.

Use the receipt's dataset ID as `PAYLOOM_TEAM_DATASET_ID` for new chats. Keep the loader credentials separate from the application's read-only account on Compute.
