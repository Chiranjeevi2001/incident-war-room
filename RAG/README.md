# Retrieval-augmented generation

The ingestion pilot loads a six-service incident window into Oracle 26ai. Each embedded chunk links to its original events and each event has an object key and one-based source line for citation. Retrieval and timeline consumers can read the published dataset through four views. [Ingestion setup, schema and checks](ingestion/pilot/README.md)

## Retrieve a payment trace

Use a dataset ID and a trace ID to follow one request in the database. For an offline example, use the sample daily files and compare the events to the generator’s answer key. [Trace SQL](ingestion/pilot/trace.sql) · [Sample daily files](../syntheticDataGenerator/examples/daily) · [Evaluation key](../syntheticDataGenerator/evaluation/answer_key.json)

## Grouped incident retrieval

[Retrieval component](retrieval/README.md): scoped hybrid window search, exact-event
deduplication, request/change groups, OCI top-30 reranking, validated Gemini lead
assessment, and up to 12 groups with a full ordered source timeline. Includes
offline tests, an opt-in Oracle/OCI acceptance check and a Docker test target.
