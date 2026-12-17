"""Verify PayLoom daily objects, build hybrid chunks and embed them in Ashburn."""

import base64
from collections import defaultdict
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import math
import sqlite3
import tempfile
import time

from syntheticDataGenerator.payloom.events import Event, IST, SERVICES as ALL_SERVICES
from syntheticDataGenerator.payloom.json_logs import event_record


SERVICES = ("api-gateway", "db-proxy", "deploy-svc", "fraud-svc", "ledger-svc", "payments-svc")
REGION = "us-ashburn-1"
MODEL = "cohere.embed-v4.0"
DIM = 1536
TARGET = 800
OVERLAP = 2
TOKENIZER_SHA256 = "d241a60d5e8f04cc1b2b3e9ef7a4921b27bf526d9f6050ab90f9267a1f9e5c66"
ENDPOINT = f"https://inference.generativeai.{REGION}.oci.oraclecloud.com"


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def validate_record(service, raw, day):
    record = json.loads(raw)
    stamp = datetime.fromisoformat(record["timestamp"])
    if (record["service"] != service or stamp.utcoffset() is None or stamp.astimezone(IST).date() != day
            or not isinstance(record["message"], str) or not isinstance(record["fields"], dict)):
        raise ValueError("Invalid service partition, timestamp, message or fields")
    sanitized = event_record(Event(stamp, record["level"], service, record["trace_id"],
                                   record["message"], record["fields"]))
    return stamp, sanitized


def read_object(storage, dest, item, day, start, end, windows=None):
    """Read a frozen daily object and preserve the original one-based line references."""
    key = item["key"]
    service = key.rsplit("/", 2)[-2]
    if service not in ALL_SERVICES or key != f"synthetic/payloom/{service}/{day.isoformat()}_log.jsonl":
        raise ValueError("Unexpected service or daily object key")
    namespace, bucket = dest["namespace"], dest["bucket"]
    if not item["etag"]:
        raise ValueError("Missing frozen ETag")
    response = storage.get_object(namespace, bucket, key, if_match=item["etag"])
    headers = {name.lower(): value for name, value in response.headers.items()}

    md5 = hashlib.md5(usedforsecurity=False)
    sha256 = hashlib.sha256()
    selected = []
    with tempfile.TemporaryFile() as stream:
        with closing(response.data) as body:
            if headers.get("etag", "").strip('"') != item["etag"].strip('"'):
                raise ValueError("Read ETag differs from the frozen ETag")
            for block in body.iter_content(chunk_size=65536):
                stream.write(block)
                md5.update(block)
                sha256.update(block)
        size = stream.tell()
        if size != item["size"] or size != int(headers["content-length"]):
            raise ValueError("Object size differs from the manifest or response")
        expected_md5 = [v for v in (item.get("md5"), headers.get("content-md5")) if v]
        observed_md5 = base64.b64encode(md5.digest()).decode("ascii")
        if not expected_md5 or any(v != observed_md5 for v in expected_md5):
            raise ValueError("Missing or mismatched source MD5")
        expected_sha = headers.get("opc-content-sha256")
        if expected_sha and base64.b64encode(sha256.digest()).decode("ascii") != expected_sha:
            raise ValueError("Source SHA-256 mismatch")

        stream.seek(0)
        for line_no, raw in enumerate(stream, 1):
            if not raw.strip():
                continue
            try:
                stamp, record = validate_record(service, raw, day)
            except (TypeError, ValueError, KeyError):
                raise ValueError(f"Invalid record at {key}:L{line_no}") from None
            if any(left <= stamp < right for left, right in (windows or [(start, end)])):
                selected.append({"key": key, "line": line_no, "record": record})
    if not selected:
        raise ValueError(f"No in-scope events at {key}")

    source = {
        "key": key, "namespace": namespace, "bucket": bucket, "etag": item["etag"],
        "version_id": headers.get("version-id") or headers.get("opc-version-id"),
        "sha256": sha256.hexdigest(), "size": size,
    }
    return source, selected


def build_chunks(events, count):
    """Split within each service's two-minute windows at complete event boundaries."""
    windows = defaultdict(list)
    for event in events:
        record = event["record"]
        stamp = datetime.fromisoformat(record["timestamp"]).astimezone(timezone.utc)
        parent = stamp.replace(minute=stamp.minute // 2 * 2, second=0, microsecond=0)
        windows[record["service"], parent, event["key"]].append((stamp, event["line"], record))

    chunks = []
    for (service, parent, key), records in sorted(windows.items()):
        header = f"{service} | {parent.isoformat()} | {key}"
        ordered = sorted(records, key=lambda r: (r[0], r[1]))
        lines = [f"L{line} {r['timestamp']} {r['level']} trace={r['trace_id']} "
                 f"{r['message']} {canonical(r['fields'])}" for _, line, r in ordered]
        first, last, part = 0, 0, 0
        while last < len(ordered):
            previous_last = last
            while last < len(ordered) and count("\n".join([header, *lines[first:last + 1]])) <= TARGET:
                last += 1
            if last == previous_last:
                # Keep a single oversized event whole. The provider enforces its limit with truncate=NONE.
                last += 1
            part += 1
            text = "\n".join([header, *lines[first:last]])
            chunks.append({
                "service": service, "parent_start": parent.isoformat(), "part": part, "text": text,
                "token_count": count(text), "refs": [[key, row[1]] for row in ordered[first:last]],
            })
            if last == len(lines):
                break
            first = max(first, last - OVERLAP)
            while first < last and count("\n".join([header, *lines[first:last + 1]])) > TARGET:
                first += 1

    covered = {tuple(ref) for chunk in chunks for ref in chunk["refs"]}
    if covered != {(event["key"], event["line"]) for event in events}:
        raise ValueError("Incomplete chunk membership")
    return chunks


def valid_vector(values):
    if (not isinstance(values, list) or len(values) != DIM or not any(values)
            or any(type(v) not in (float, int) or not math.isfinite(v) for v in values)):
        raise ValueError(f"Expected a finite, nonzero {DIM}-dimensional vector")
    return values


def embedding_config(tokenizer_path, start, end, *, services=SERVICES, windows=None):
    checksum = hashlib.sha256(tokenizer_path.read_bytes()).hexdigest()
    if checksum != TOKENIZER_SHA256:
        raise ValueError("Tokenizer SHA-256 differs from the pinned benchmark tokenizer")
    config = {
        "model": MODEL, "dimensions": DIM, "embedding_region": REGION, "truncate": "NONE",
        "embedding_types": ["float"], "modes": ["SEARCH_DOCUMENT"],
        "source_start": start.isoformat(), "source_end": end.isoformat(),
        "version": "payloom-inc001-ingest-v1", "redactor": "payloom.event_record",
        "target_tokens": TARGET, "overlap": OVERLAP, "tokenizer_sha256": checksum,
        "tokenizer": "WordPiece benchmark estimate; full text sent to OCI with silent truncation disabled",
        "services": list(services), "incident_id": "INC-001", "object_prefix": "synthetic/payloom",
        "selection": "exact slice before chunking",
    }
    if windows is not None:
        config.update(version="payloom-multiwindow-ingest-v1", incident_id=None,
                      coverage_windows=[{"start": left.isoformat(), "end": right.isoformat()} for left, right in windows],
                      selection="exact disjoint slices before chunking")
    return config


def _embed_batch(client, request):
    import oci

    for attempt in range(5):
        try:
            result = client.embed_text(request, retry_strategy=oci.retry.NoneRetryStrategy()).data
            return (result.embeddings_by_type or {}).get("float") or result.embeddings
        except oci.exceptions.RequestException:
            if attempt == 4:
                raise
            time.sleep(2 ** attempt)
        except oci.exceptions.ServiceError as exc:
            if attempt == 4 or exc.status not in {429, 500, 502, 503, 504}:
                raise
            time.sleep(min(30, 2 ** (attempt + 1)))


def embed_cached(work, discovery, config, chunks):
    """Attach document vectors, committing successful batches for exact-input reuse."""
    from oci.generative_ai_inference import GenerativeAiInferenceClient, models

    dest = discovery.dest
    region, model, dim = config["embedding_region"], config["model"], config["dimensions"]
    if (region, model, dim, config["modes"], config["truncate"]) != (
            REGION, MODEL, DIM, ["SEARCH_DOCUMENT"], "NONE"):
        raise ValueError("Unexpected document embedding configuration")
    scope = [model, dim, ENDPOINT, dest["tenancy_id"], dest["compartment_id"], "SEARCH_DOCUMENT", "NONE"]
    signer = {"signer": discovery.signer} if discovery.signer else {}
    client = GenerativeAiInferenceClient(discovery.config, service_endpoint=ENDPOINT, **signer)
    if config.get("version") == "payloom-continuous-v1":
        from RAG.retrieval.cloud import configure_uploads
        configure_uploads(client)
    new_vectors = 0

    with closing(sqlite3.connect(work / "inc001-vector-cache.sqlite")) as cache:
        cache.execute("CREATE TABLE IF NOT EXISTS doc_vectors (id TEXT PRIMARY KEY, vector TEXT NOT NULL)")
        for offset in range(0, len(chunks), 16):
            batch = chunks[offset:offset + 16]
            keys = [hashlib.sha256(canonical([scope, chunk["text"]]).encode()).hexdigest() for chunk in batch]
            vectors = {}
            missing = {}
            for key, chunk in zip(keys, batch):
                match = cache.execute("SELECT vector FROM doc_vectors WHERE id = ?", (key,)).fetchone()
                if match:
                    vectors[key] = valid_vector(json.loads(match[0]))
                else:
                    missing[key] = chunk["text"]
            if missing:
                request = models.EmbedTextDetails(
                    compartment_id=dest["compartment_id"], serving_mode=models.OnDemandServingMode(model_id=model),
                    inputs=list(missing.values()), input_type="SEARCH_DOCUMENT", truncate="NONE",
                    output_dimensions=dim, embedding_types=["float"], is_echo=False,
                )
                results = _embed_batch(client, request)
                if len(results) != len(missing):
                    raise ValueError("OCI document embedding count differs from the request")
                with cache:
                    for key, vector in zip(missing, results):
                        vectors[key] = valid_vector(vector)
                        cache.execute("INSERT OR IGNORE INTO doc_vectors VALUES (?, ?)", (key, canonical(vector)))
                new_vectors += len(missing)
            for key, chunk in zip(keys, batch):
                chunk["vector"] = vectors[key]
    return new_vectors
