# Investigation telemetry

This module will define separate measurements for retrieval, reranking, a chat-model call and the operator’s end-to-end wait. Keeping those times separate helps explain slow responses.

## Upload receipts

The daily upload receipt reports records, bytes, object keys and SHA-256 checksums. It also counts how many objects were created and how many already matched. [Publisher](../syntheticDataGenerator/payloom/upload.py) · [Generator guide](../syntheticDataGenerator/README.md)
