"""Oracle 26ai schema and atomic ingestion of a bounded incident sample.

Call through a dedicated PayLoom loader connection with autocommit disabled.
All UTC columns are TIMESTAMP(6). Returned timestamps include the UTC offset.
The pilot is bounded and commits the entire small dataset in one transaction.
"""
from array import array
from collections import Counter
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
import re

from RAG.ingestion import proactive_feed


# Pilot schema deliberately avoids general-purpose names and never replaces objects.
TABLES = {
    "PLP1_DATASETS": """
        dataset_id VARCHAR2(64) PRIMARY KEY, config_json JSON NOT NULL,
        manifest_sha256 VARCHAR2(64) NOT NULL,
        state VARCHAR2(10) NOT NULL CHECK (state IN ('STAGING','READY')),
        published_utc TIMESTAMP(6)""",
    "PLP1_SOURCES": """
        dataset_id VARCHAR2(64) NOT NULL REFERENCES PLP1_DATASETS,
        source_id VARCHAR2(64) NOT NULL, namespace_name VARCHAR2(128) NOT NULL,
        bucket_name VARCHAR2(256) NOT NULL, object_key VARCHAR2(1024 BYTE) NOT NULL,
        version_id VARCHAR2(512), etag VARCHAR2(512) NOT NULL, sha256 VARCHAR2(64) NOT NULL,
        object_bytes NUMBER(19) NOT NULL, selected_events NUMBER(10) NOT NULL,
        PRIMARY KEY(dataset_id, source_id)""",
    "PLP1_EVENTS": """
        dataset_id VARCHAR2(64) NOT NULL, event_id VARCHAR2(64) NOT NULL,
        source_id VARCHAR2(64) NOT NULL, line_no NUMBER(12) NOT NULL CHECK (line_no >= 1),
        service_name VARCHAR2(128) NOT NULL, event_utc TIMESTAMP(6) NOT NULL,
        trace_id VARCHAR2(256) NOT NULL, severity VARCHAR2(16) NOT NULL,
        record_json JSON NOT NULL,
        PRIMARY KEY(dataset_id, event_id), UNIQUE(dataset_id, source_id, line_no),
        FOREIGN KEY(dataset_id, source_id) REFERENCES PLP1_SOURCES(dataset_id, source_id)""",
    "PLP1_CHUNKS": """
        dataset_id VARCHAR2(64) NOT NULL REFERENCES PLP1_DATASETS,
        chunk_id VARCHAR2(64) NOT NULL, service_name VARCHAR2(128) NOT NULL,
        parent_start_utc TIMESTAMP(6) NOT NULL, part_no NUMBER(10) NOT NULL,
        first_event_utc TIMESTAMP(6) NOT NULL, last_event_utc TIMESTAMP(6) NOT NULL,
        chunk_text CLOB NOT NULL, text_sha256 VARCHAR2(64) NOT NULL,
        token_count NUMBER(10) NOT NULL, embedding VECTOR(1536, FLOAT32) NOT NULL,
        PRIMARY KEY(dataset_id, chunk_id),
        UNIQUE(dataset_id, service_name, parent_start_utc, part_no)""",
    "PLP1_CHUNK_EVENTS": """
        dataset_id VARCHAR2(64) NOT NULL, chunk_id VARCHAR2(64) NOT NULL,
        event_id VARCHAR2(64) NOT NULL, ordinal_no NUMBER(10) NOT NULL,
        PRIMARY KEY(dataset_id, chunk_id, event_id), UNIQUE(dataset_id, chunk_id, ordinal_no),
        FOREIGN KEY(dataset_id, chunk_id) REFERENCES PLP1_CHUNKS(dataset_id, chunk_id),
        FOREIGN KEY(dataset_id, event_id) REFERENCES PLP1_EVENTS(dataset_id, event_id)""",
}


def ensure_schema(conn):
    """Create only versioned pilot objects; existing structures remain intact.

    DDL commits implicitly in Oracle. Pass a clean loader connection, outside any
    application transaction. A failed provisioning step can safely be retried.
    """
    with conn.cursor() as cur:
        for name, ddl in TABLES.items():
            cur.execute(f"CREATE TABLE IF NOT EXISTS {name} ({ddl})")
        for name, table, fields in [
            ("PLP1_C_SVC_TIME", "CHUNKS", "service_name, first_event_utc"),
            ("PLP1_E_SVC_TIME", "EVENTS", "service_name, event_utc"),
            ("PLP1_E_TRACE_TIME", "EVENTS", "trace_id, event_utc"),
        ]:
            cur.execute(f"CREATE INDEX IF NOT EXISTS {name} ON PLP1_{table} (dataset_id, {fields})")
        for table in ("CHUNKS", "EVENTS", "CHUNK_EVENTS", "SOURCES"):
            cur.execute(f"""CREATE VIEW IF NOT EXISTS PLP1_R_{table} AS
                SELECT t.* FROM PLP1_{table} t JOIN PLP1_DATASETS d
                  ON t.dataset_id=d.dataset_id WHERE d.state='READY' WITH READ ONLY""")

    if proactive_feed.configured_feed() is not None:
        proactive_feed.ensure_schema(conn)


def utc(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("Expected a timestamp with an explicit timezone")
    return value.astimezone(timezone.utc).replace(tzinfo=None)


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=False, allow_nan=False).encode()).hexdigest()


def vector(values):
    out = array("f", values)
    if len(out) != 1536 or any(not math.isfinite(x) for x in out) or not any(out):
        raise ValueError("Expected a finite, nonzero 1536-dimensional FLOAT32 embedding")
    return out


def prepare(config, sources, events, chunks):
    if config.get("version") == "payloom-continuous-v1":
        if len(sources) != 16 or not 300000 <= len(events) <= 500000 or not 1 <= len(chunks) <= 11520:
            raise ValueError("Expected two full days of eight services in two-minute windows")
    elif not 1 <= len(sources) <= 16 or not 1 <= len(events) <= 50000 or not 1 <= len(chunks) <= 10000:
        raise ValueError("Import bounds are 1–16 objects, 1–50000 selected events and 1–10000 chunks")
    source_ids = {}
    source_rows = []
    for s in sorted(sources, key=lambda v: v["key"]):
        key = s["key"]
        checksum = s["sha256"]
        if key in source_ids or not re.fullmatch("[0-9a-f]{64}", checksum) or not s["etag"]:
            raise ValueError("Expected one verified immutable source per object key")
        sid = digest([s["namespace"], s["bucket"], key, s.get("version_id"), s["etag"], checksum])
        source_ids[key] = sid
        source_rows.append((sid, s["namespace"], s["bucket"], key, s.get("version_id"), s["etag"],
                            checksum, int(s["size"])))
    manifest = digest(source_rows)
    erows, lookup, selected_by_source = [], {}, Counter()
    for e in sorted(events, key=lambda v: (v["key"], v["line"])):
        record, line, key = e["record"], e["line"], e["key"]
        ref = (key, line)
        if type(line) is not int or line < 1 or ref in lookup:
            raise ValueError("Invalid or repeated source line")
        sid = source_ids[key]
        eid = digest([sid, line])
        service, time = record["service"], utc(record["timestamp"])
        if record["level"] not in ("INFO", "WARN", "ERROR") or not isinstance(record["fields"], dict):
            raise ValueError("Unexpected severity or event field type")
        if not record["trace_id"] or not isinstance(record["message"], str):
            raise ValueError("Expected a trace identifier and message")
        lookup[ref] = (eid, service, time)
        selected_by_source[sid] += 1
        erows.append((eid, sid, line, service, time, record["trace_id"], record["level"], record))
    if len(selected_by_source) != len(source_ids):
        raise ValueError("Each pilot source must contribute at least one event")
    crows, links, covered, slots = [], [], set(), set()
    for chunk in chunks:
        service, parent, part = chunk["service"], utc(chunk["parent_start"]), chunk["part"]
        slot = (service, parent, part)
        if parent.minute % 2 or parent.second or parent.microsecond or type(part) is not int or part < 1 or slot in slots:
            raise ValueError("Invalid or repeated service window and part")
        slots.add(slot)
        refs = [tuple(v) for v in chunk["refs"]]
        if not refs or len(refs) != len(set(refs)):
            raise ValueError("Missing or duplicate event membership within a chunk")
        rows = [lookup[r] for r in refs]
        times = [t for _, _, t in rows]
        if times != sorted(times) or any(s != service or not parent <= t < parent + timedelta(minutes=2)
                                         for _, s, t in rows):
            raise ValueError("Chunk membership crosses a service/time boundary or is out of order")
        text = chunk["text"]
        token_count = int(chunk["token_count"])
        if not text.strip() or token_count <= 0:
            raise ValueError("Chunk text and token count must be present")
        text_hash = hashlib.sha256(text.encode()).hexdigest()
        cid = digest([service, parent.isoformat(), part, refs, text_hash, token_count])
        crows.append((cid, service, parent, part, times[0], times[-1], text, text_hash,
                      token_count, vector(chunk["vector"])))
        links.extend((cid, eid, i) for i, (eid, _, _) in enumerate(rows, 1))
        covered.update(refs)
    if covered != set(lookup):
        raise ValueError("Every selected event must belong to a chunk")
    dataset = digest(["payloom-pilot/v1", config, manifest,
                      [(e[0], digest(e[-1])) for e in erows], sorted(c[0] for c in crows)])
    source_rows = [row + (selected_by_source[row[0]],) for row in source_rows]
    return dataset, manifest, source_rows, erows, crows, links


def counts(cur, dataset):
    output = {}
    for name in ("SOURCES", "EVENTS", "CHUNKS", "CHUNK_EVENTS"):
        cur.execute(f"SELECT COUNT(*) FROM PLP1_{name} WHERE dataset_id=:d", d=dataset)
        output[name.lower()] = cur.fetchone()[0]
    return output


def load_pilot(conn, config, sources, events, chunks):
    """Load one bounded sample on one transaction. Reruns reuse the READY snapshot."""
    import oracledb
    if conn.autocommit:
        raise ValueError("Autocommit must be disabled for atomic dataset publication")
    feed = proactive_feed.configured_feed()
    ingested_at = datetime.now(timezone.utc)
    dataset, manifest, srows, erows, crows, links = prepare(config, sources, events, chunks)
    expected = dict(sources=len(srows), events=len(erows), chunks=len(crows), chunk_events=len(links))
    with conn.cursor() as cur:
        try:
            try:
                with conn.cursor() as header:
                    header.setinputsizes(None, oracledb.DB_TYPE_JSON, None)
                    header.execute("""INSERT INTO PLP1_DATASETS(dataset_id, config_json, manifest_sha256, state)
                                      VALUES (:1, :2, :3, 'STAGING')""", (dataset, config, manifest))
            except oracledb.IntegrityError as exc:
                if exc.args[0].code != 1:
                    raise
                cur.execute("SELECT state FROM PLP1_DATASETS WHERE dataset_id=:d", d=dataset)
                row = cur.fetchone()
                if row != ("READY",) or counts(cur, dataset) != expected:
                    raise ValueError("Existing pilot snapshot did not reconcile") from None
                return {"dataset_id": dataset, "reused": True, "state": "READY", **expected}
            for table, rows, sizes in (
                ("SOURCES", srows, None),
                ("EVENTS", erows, [None] * 5 + [oracledb.DB_TYPE_TIMESTAMP, None, None, oracledb.DB_TYPE_JSON]),
                ("CHUNKS", crows, [None, None, None, oracledb.DB_TYPE_TIMESTAMP, None,
                                   oracledb.DB_TYPE_TIMESTAMP, oracledb.DB_TYPE_TIMESTAMP,
                                   oracledb.DB_TYPE_LONG, None, None, oracledb.DB_TYPE_VECTOR]),
                ("CHUNK_EVENTS", links, None),
            ):
                # DB_TYPE_LONG binds strings directly into CLOB columns, avoiding
                # one temporary-LOB network round trip per chunk. The transaction
                # and the published CLOB data are unchanged.
                # Separate cursor per statement to avoid reusing unrelated bind definitions.
                with conn.cursor() as writer:
                    binds = ", ".join(f":{n}" for n in range(1, len(rows[0]) + 2))
                    if sizes:
                        writer.setinputsizes(*sizes)
                    batch_size = 512 if table == "CHUNKS" else 5000
                    for offset in range(0, len(rows), batch_size):
                        writer.executemany(f"INSERT INTO PLP1_{table} VALUES ({binds})",
                                           [(dataset, *r) for r in rows[offset:offset + batch_size]])
                        if config.get("version") == "payloom-continuous-v1" and offset % (batch_size * 10) == 0:
                            print("Staged", table, min(offset + batch_size, len(rows)), "of", len(rows), flush=True)
            if counts(cur, dataset) != expected:
                raise ValueError("Staged counts do not reconcile")
            cur.execute("""SELECT COUNT(*) FROM PLP1_EVENTS e WHERE e.dataset_id=:d
                           AND NOT EXISTS (SELECT 1 FROM PLP1_CHUNK_EVENTS m WHERE
                               m.dataset_id=e.dataset_id AND m.event_id=e.event_id)""", d=dataset)
            if cur.fetchone()[0]:
                raise ValueError("Staged events have incomplete membership")
            cur.execute("""UPDATE PLP1_DATASETS SET state='READY', published_utc=SYS_EXTRACT_UTC(SYSTIMESTAMP)
                           WHERE dataset_id=:d AND state='STAGING'""", d=dataset)
            if cur.rowcount != 1:
                raise ValueError("Pilot publication failed")
            if feed is not None:
                proactive_feed.stage_receipt(conn, feed, dataset, manifest, config, srows, erows, ingested_at)
            conn.commit()
            return {"dataset_id": dataset, "reused": False, "state": "READY", **expected}
        except Exception:
            conn.rollback()
            raise
