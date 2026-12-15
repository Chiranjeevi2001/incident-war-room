# Provider integrations

Future investigation adapters will handle storage reads, embeddings, reranking and chat model calls. Keeping provider access here will let the investigator use the same evidence contract across backends.

## OCI Object Storage

The generator publishes redacted service logs to OCI Object Storage. Its destination comes from the environment and each object is verified after writing. [OCI publisher](../syntheticDataGenerator/payloom/upload.py) · [Configuration](../syntheticDataGenerator/README.md#publish-directly-to-oci)
