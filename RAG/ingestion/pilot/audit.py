"""Reconcile a bounded, published snapshot against the input to its loader."""
from collections import Counter
from datetime import timedelta
from decimal import Decimal

from .pilot_db import utc


def _same_json(source, stored):
    if isinstance(source, dict):
        return (isinstance(stored, dict) and source.keys() == stored.keys()
                and all(_same_json(value, stored[key]) for key, value in source.items()))
    if isinstance(source, list):
        return (isinstance(stored, list) and len(source) == len(stored)
                and all(_same_json(a, b) for a, b in zip(source, stored)))
    if type(source) in (int, float) and isinstance(stored, Decimal):
        return Decimal(str(source)) == stored
    return type(source) is type(stored) and source == stored


def verify(conn, dataset_id, sources, events, chunks, start, end, windows=None):
    """Read back source metadata, exact event citations and ordered chunk memberships."""
    lower, upper = utc(start), utc(end)
    if not lower < upper:
        raise ValueError("The audit requires an increasing time window")

    def check(ok, label):
        if not ok:
            raise ValueError(f"Published snapshot failed reconciliation: {label}")

    expected_events = {(e["key"], e["line"]): e["record"] for e in events}
    check(len(expected_events) == len(events), "input source lines are unique")
    per_source = Counter(key for key, _ in expected_events)
    expected_sources = {s["key"]: (s["etag"], s.get("version_id"), s["sha256"], s["size"], per_source[s["key"]])
                        for s in sources}
    check(len(expected_sources) == len(sources) and set(per_source) == set(expected_sources),
          "all input sources are unique and contribute events")
    expected_chunks = {(c["service"], utc(c["parent_start"]), c["part"]): c for c in chunks}
    check(len(expected_chunks) == len(chunks), "input chunk slots are unique")

    with conn.cursor() as cur:
        cur.arraysize = 512
        cur.prefetchrows = 512
        def fetch(sql):
            cur.execute(sql, {"dataset_id": dataset_id})
            return cur.fetchall()

        check(fetch("SELECT state FROM PLP1_DATASETS WHERE dataset_id=:dataset_id") == [("READY",)],
              "dataset is READY")
        source_rows = fetch("""
            SELECT source_id, object_key, etag, version_id, sha256, object_bytes, selected_events
              FROM PLP1_R_SOURCES WHERE dataset_id=:dataset_id""")
        source_by_id = {sid: key for sid, key, *_ in source_rows}
        check(len(source_rows) == len(source_by_id) == len(expected_sources) and
              {key: tuple(meta) for _, key, *meta in source_rows} == expected_sources,
              "source identity, checksum and counts")

        event_rows = fetch("""
            SELECT event_id, source_id, line_no, service_name, event_utc, trace_id, severity, record_json
              FROM PLP1_R_EVENTS WHERE dataset_id=:dataset_id""")
        event_by_id = {}
        event_counts = Counter()
        for eid, sid, line, service, timestamp, trace, level, stored_record in event_rows:
            ref = (source_by_id.get(sid), line)
            record = expected_events.get(ref)
            check(record is not None, "original source citation")
            check(_same_json(record, stored_record), "original source record")
            check(lower <= timestamp < upper and utc(record["timestamp"]) == timestamp, "event time and scope")
            if windows is not None:
                check(any(utc(left) <= timestamp < utc(right) for left, right in windows), "event is inside an imported slice")
            check((service, trace, level) == (record["service"], record["trace_id"], record["level"]),
                  "event service, trace and severity")
            event_by_id[eid] = ref
            event_counts[service] += 1
        check(len(event_rows) == len(event_by_id) == len(events) and
              set(event_by_id.values()) == set(expected_events), "unique events and citations")

        chunk_rows = fetch("""
            SELECT chunk_id, service_name, parent_start_utc, part_no, first_event_utc, last_event_utc,
                   VECTOR_DIMENSION_COUNT(embedding), VECTOR_DIMENSION_FORMAT(embedding)
              FROM PLP1_R_CHUNKS WHERE dataset_id=:dataset_id""")
        chunk_by_id = {}
        chunk_counts = Counter()
        for cid, service, parent, part, first, last, dims, fmt in chunk_rows:
            slot = (service, parent, part)
            check(slot in expected_chunks and (dims, fmt) == (1536, "FLOAT32"), "chunk slot and vector format")
            records = [expected_events[tuple(ref)] for ref in expected_chunks[slot]["refs"]]
            times = [utc(r["timestamp"]) for r in records]
            check(times and times == sorted(times) and (first, last) == (times[0], times[-1]) and
                  parent <= first <= last < parent + timedelta(minutes=2) and
                  all(r["service"] == service for r in records), "chunk service and time boundaries")
            chunk_by_id[cid] = slot
            chunk_counts[service] += 1
        check(len(chunk_rows) == len(chunk_by_id) == len(chunks) and
              set(chunk_by_id.values()) == set(expected_chunks), "unique chunk IDs and slots")

        link_rows = fetch("""
            SELECT chunk_id, event_id, ordinal_no
              FROM PLP1_R_CHUNK_EVENTS WHERE dataset_id=:dataset_id""")
        expected_links = {(slot, tuple(ref), ordinal) for slot, chunk in expected_chunks.items()
                          for ordinal, ref in enumerate(chunk["refs"], 1)}
        actual_links = {(chunk_by_id.get(cid), event_by_id.get(eid), ordinal)
                        for cid, eid, ordinal in link_rows}
        check(len({(cid, eid) for cid, eid, _ in link_rows}) == len(link_rows) == len(expected_links)
              and actual_links == expected_links, "unique and ordered chunk memberships")
        check({eid for _, eid, _ in link_rows} == set(event_by_id) and
              {cid for cid, _, _ in link_rows} == set(chunk_by_id), "complete membership coverage")

    return {"dataset_id": dataset_id, "state": "READY", "sources": len(sources),
            "events": len(events), "unique_source_lines": len(expected_events), "unique_event_ids": len(event_by_id),
            "out_of_scope_events": 0, "chunks": len(chunks), "unique_chunk_ids": len(chunk_by_id),
            "unique_chunk_slots": len(expected_chunks), "vectors_1536_float32": len(chunk_rows),
            "memberships": len(link_rows), "unique_memberships": len(actual_links),
            "events_with_membership": len(event_by_id), "chunks_with_membership": len(chunk_by_id),
            "events_per_service": dict(event_counts), "chunks_per_service": dict(chunk_counts)}
