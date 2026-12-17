"""Load all 16 daily objects into a new, atomic 48-hour PayLoom snapshot."""
import argparse
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time, timedelta, timezone
import json
import os
from pathlib import Path
import re
from types import SimpleNamespace

from .pilot import pilot, pilot_db, sample
from RAG.retrieval.cloud import load_settings, profile_config
from syntheticDataGenerator.payloom.events import IST, SERVICES


def windows(events):
    """Embed distinct redacted observations. Exact records and repetitions stay in membership."""
    by_window = defaultdict(list)
    for e in events:
        r = e["record"]
        stamp = datetime.fromisoformat(r["timestamp"]).astimezone(timezone.utc)
        parent = stamp.replace(minute=stamp.minute // 2 * 2, second=0, microsecond=0)
        by_window[r["service"], parent].append(e)
    for (service, start), rows in sorted(by_window.items()):
        lines = set()
        refs = []
        for e in sorted(rows, key=lambda x: (x["record"]["timestamp"], x["line"])):
            r = e["record"]
            fields = {k: v for k, v in r["fields"].items() if k in {
                "event", "status", "reason", "target", "setting", "previous", "current", "attempt",
                "upstream", "pool_max", "outcome", "error_code", "baseline_pct", "observed_pct",
                "baseline_rps", "observed_rps", "p95_ms", "workers_busy", "workers_max"}}
            lines.add(f'{r["level"]} {r["message"]} {sample.canonical(fields)}')
            refs.append([e["key"], e["line"]])
        text = service + "\n" + "\n".join(sorted(lines))
        yield dict(service=service, parent_start=start.isoformat(), part=1, refs=refs,
                   text=text, token_count=len(re.findall(r"\w+|[^\w\s]", text)))


def run(day, bucket_id, work):
    import oci
    cfg = profile_config(os.environ)
    if cfg["region"] != sample.REGION or os.environ["OCI_REGION"] != sample.REGION:
        raise ValueError("Expected the Ashburn OCI profile")
    compartment = pilot.required("PAYLOOM_COMPARTMENT_OCID")
    storage = oci.object_storage.ObjectStorageClient(cfg, timeout=(10, 90))
    ns = storage.get_namespace().data
    available = oci.pagination.list_call_get_all_results(storage.list_buckets, ns, compartment).data
    bucket = next((b.name for b in available if storage.get_bucket(ns, b.name).data.id == bucket_id), None)
    if not bucket:
        raise ValueError("Bucket OCID not found in the configured compartment")
    dest = dict(tenancy_id=cfg["tenancy"], compartment_id=compartment, namespace=ns,
                bucket=bucket, bucket_id=bucket_id)
    region = SimpleNamespace(config=cfg, dest=dest, signer=None)
    start = datetime.combine(day, time.min, IST)
    end = start + timedelta(days=2)
    manifest = [(d, item) for d in (day, day + timedelta(days=1))
                for item in pilot.source_manifest(storage, dest, d, SERVICES)]
    def read(pair):
        d, item = pair
        return sample.read_object(storage, dest, item, d, start, end)
    sources, events = [], []
    with ThreadPoolExecutor(max_workers=4) as pool:
        for source, rows in pool.map(read, manifest):
            sources.append(source)
            events.extend(rows)
            print("Verified", source["key"], len(rows), flush=True)
    if not 300000 <= len(events) <= 500000:
        raise ValueError(f"Unexpected event count: {len(events)}")
    chunks = list(windows(events))
    config = dict(model=sample.MODEL, dimensions=sample.DIM, embedding_region=sample.REGION,
                  truncate="NONE", embedding_types=["float"], modes=["SEARCH_DOCUMENT"],
                  source_start=start.isoformat(), source_end=end.isoformat(), services=list(SERVICES),
                  version="payloom-continuous-v1", selection="complete two-day partitions",
                  tokenizer="word and punctuation estimate", window_minutes=2,
                  representation="distinct redacted messages and signal fields, ordered original memberships")
    unique = {c["text"]: c for c in chunks}
    print("Events, windows, distinct embedding inputs:", len(events), len(chunks), len(unique), flush=True)
    new = sample.embed_cached(work, region, config, list(unique.values()))
    for c in chunks:
        c["vector"] = unique[c["text"]]["vector"]
    print("New vectors:", new, flush=True)
    with pilot.connect() as conn:
        receipt = pilot_db.load_pilot(conn, config, sources, events, chunks)
        print(json.dumps(receipt), flush=True)
        with conn.cursor() as cur:
            cur.execute("""SELECT count(*),count(distinct service_name),sum(selected_events)
                FROM (SELECT regexp_substr(object_key, '[^/]+',1,3) service_name,selected_events
                      FROM PLP1_R_SOURCES WHERE dataset_id=:d)""", d=receipt["dataset_id"])
            if cur.fetchone() != (16, 8, len(events)):
                raise ValueError("Published source totals do not match")
        return receipt


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start", type=date.fromisoformat, required=True)
    parser.add_argument("--bucket-id", required=True)
    parser.add_argument("--env-file", required=True)
    parser.add_argument("--work", type=Path, required=True)
    args = parser.parse_args()
    os.umask(0o077)
    args.work.mkdir(mode=0o700, parents=True, exist_ok=True)
    if (args.work.stat().st_mode & 0o077 or args.work.stat().st_uid != os.getuid()
            or args.work.resolve().is_relative_to(Path(__file__).resolve().parents[2])):
        parser.error("Use a private loader-owned directory outside the repository")
    os.environ.update(load_settings(args.env_file))
    result = run(args.start, args.bucket_id, args.work)
    (args.work / (result["dataset_id"] + "-receipt.json")).write_text(json.dumps(result, indent=2))
