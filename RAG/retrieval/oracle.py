"""Read-only Oracle adapter. All data values use binds; no runtime DDL."""
from __future__ import annotations

from datetime import timedelta, timezone
import json
import re

from syntheticDataGenerator.payloom.json_logs import _redact_text, _redact_value

from .models import DatasetInfo, EventEvidence, RetrievedChunk, RetrievalError, TimeWindow, event_order


def utc(value):
    return value.astimezone(timezone.utc).replace(tzinfo=None)


def code_pattern(query: str) -> str | None:
    """Match explicit diagnostic codes and event identifiers, never arbitrary text."""
    codes = sorted(set(re.findall(r"\bORA-\d{5}\b", query.upper())))
    http = sorted(set(re.findall(r"\bHTTP\s+([1-5]\d{2})\b", query.upper())))
    # Exact event names such as ledger_write_retry_exhausted are common in
    # incident follow-ups. Bound both count and length before building a regex.
    events = sorted(set(re.findall(r'\b[a-zA-Z][a-zA-Z0-9]*(?:_[a-zA-Z0-9]+){2,}\b', query)))[:8]
    events = [event for event in events if len(event) <= 80]
    # Map this documented incident vocabulary to its exact source event type.
    # This adds a lexical candidate path alongside vector similarity.
    normalized = re.sub(r'[^a-z0-9]+', ' ', query.lower())
    if 'ledger' in normalized and 'retr' in normalized and any(term in normalized for term in ('exhaust', 'fail', 'retry')):
        events.append('ledger_write_retry_exhausted')
    if re.search(r'\bfailover\b', normalized):
        events.extend(('primary_failover', 'primary_available'))
    parts = codes + [r'(HTTP[[:space:]]+|"status"[[:space:]]*:[[:space:]]*)' + n for n in http] + events
    if not parts:
        return None
    return "(^|[^[:alnum:]_])(" + "|".join(parts) + ")([^[:alnum:]_]|$)"


def event_from_row(row):
    eid, stamp, service, trace, severity, raw, sid, key, line, etag, version, sha, dataset = row
    record = json.loads(raw) if isinstance(raw, str) else raw
    event = EventEvidence(
        dataset_id=dataset, event_id=eid, timestamp=record["timestamp"],
        service=service, level=severity, trace_id=trace,
        message=_redact_text(record["message"]), fields=_redact_value(record["fields"]),
        source_ref=dict(source_id=sid, object_key=key, line_number=int(line),
                        etag=etag, version_id=version, sha256=sha),
    )
    if (event.when.replace(tzinfo=None) != stamp or record["service"] != service
            or record["level"] != severity or record.get("trace_id") != trace):
        raise RetrievalError("SOURCE_MISMATCH", "Stored event metadata does not match its source record")
    return event


class OracleEvidenceStore:
    def __init__(self, pool, schema: str | None = None, timeout_ms: int = 10000):
        if schema and not re.fullmatch(r"[A-Za-z][A-Za-z0-9_$#]{0,127}", schema):
            raise ValueError("Invalid Oracle schema identifier")
        self.pool = pool
        self.prefix = f'"{schema.upper()}".' if schema else ""
        self.timeout_ms = timeout_ms

    def table(self, name):
        return self.prefix + name

    def read(self, sql, binds):
        import oracledb

        def inline_lobs(cursor, metadata):
            if metadata.type_code == oracledb.DB_TYPE_CLOB:
                return cursor.var(oracledb.DB_TYPE_LONG, arraysize=cursor.arraysize)

        try:
            with self.pool.acquire() as conn, conn.cursor() as cur:
                conn.call_timeout = self.timeout_ms
                cur.arraysize = 256
                cur.prefetchrows = 256
                cur.outputtypehandler = inline_lobs
                # JSON_TABLE receives large ID arrays as CLOBs, not SQL literals.
                for key in ("ids", "traces"):
                    if key in binds:
                        cur.setinputsizes(**{key: oracledb.DB_TYPE_CLOB})
                cur.execute(sql, binds)
                return cur.fetchall()
        except oracledb.Error as exc:
            code = getattr(exc.args[0], "full_code", "ORACLE_ERROR")
            raise RetrievalError("DATABASE_UNAVAILABLE", f"Evidence query failed ({code})") from None

    def dataset(self, dataset_id):
        rows = self.read(f"SELECT config_json FROM {self.table('PLP1_DATASETS')} WHERE dataset_id=:d AND state='READY'", {"d": dataset_id})
        if not rows:
            raise RetrievalError("DATASET_UNAVAILABLE", "Dataset is unavailable")
        cfg = json.loads(rows[0][0]) if isinstance(rows[0][0], str) else rows[0][0]
        window = None
        if cfg.get("source_start") and cfg.get("source_end"):
            window = TimeWindow(start=cfg["source_start"], end=cfg["source_end"])
        return DatasetInfo(
            dataset_id=dataset_id, model=cfg.get("model", ""), dimensions=int(cfg.get("dimensions", 0)),
            region=cfg.get("embedding_region", ""), services=cfg.get("services", []), window=window,
            coverage_verified=((cfg.get("version"), cfg.get("selection")) in {
                ("payloom-inc001-ingest-v1", "exact slice before chunking"),
                ("payloom-continuous-v1", "complete two-day partitions"),
                ("payloom-multiwindow-ingest-v1", "exact disjoint slices before chunking")}
                and (cfg.get("version") != "payloom-multiwindow-ingest-v1" or bool(cfg.get("coverage_windows")))),
            coverage_windows=cfg.get("coverage_windows") or [],
        )

    @staticmethod
    def scope(dataset_id, services, window):
        return dict(d=dataset_id, services=json.dumps(sorted(set(services))),
                    start_utc=utc(window.start), end_utc=utc(window.end))

    @staticmethod
    def service_sql():
        return "SELECT service FROM JSON_TABLE(:services, '$[*]' COLUMNS(service VARCHAR2(128) PATH '$'))"

    @staticmethod
    def ids_sql(bind="ids"):
        return f"SELECT id FROM JSON_TABLE(:{bind}, '$[*]' COLUMNS(id VARCHAR2(256) PATH '$'))"

    def search(self, dataset_id, services, window, query, vector, limit):
        chunks, events, members = (self.table(f"PLP1_R_{x}") for x in ("CHUNKS", "EVENTS", "CHUNK_EVENTS"))
        # Filter BEFORE ranking. Membership predicates also exclude split parts
        # with no events in a narrow request window. Never rank leaked boundary text.
        sql = f"""
        WITH scored AS (
          SELECT c.dataset_id,c.chunk_id,c.service_name,c.parent_start_utc,c.part_no,
                 c.first_event_utc,c.last_event_utc,
                 VECTOR_DISTANCE(c.embedding,:q,COSINE) distance,
                 CASE WHEN :pattern IS NOT NULL AND EXISTS (
                   SELECT 1 FROM {members} m JOIN {events} e
                     ON e.dataset_id=m.dataset_id AND e.event_id=m.event_id
                    WHERE m.dataset_id=c.dataset_id AND m.chunk_id=c.chunk_id
                      AND e.event_utc>=:start_utc AND e.event_utc<:end_utc
                      AND REGEXP_LIKE(JSON_SERIALIZE(e.record_json RETURNING CLOB),:pattern,'i')
                 ) THEN 1 ELSE 0 END keyword_hit
            FROM {chunks} c
           WHERE c.dataset_id=:d AND c.service_name IN ({self.service_sql()})
             AND c.parent_start_utc<:end_utc
             AND c.parent_start_utc>=:parent_floor
             AND c.parent_start_utc+INTERVAL '2' MINUTE>:start_utc
             AND EXISTS (SELECT 1 FROM {members} m JOIN {events} e
                   ON e.dataset_id=m.dataset_id AND e.event_id=m.event_id
                  WHERE m.dataset_id=c.dataset_id AND m.chunk_id=c.chunk_id
                    AND e.event_utc>=:start_utc AND e.event_utc<:end_utc)
        ), vr AS (
          SELECT scored.*,ROW_NUMBER() OVER(PARTITION BY service_name ORDER BY distance,chunk_id) v_rank FROM scored
        ), kr AS (
          SELECT dataset_id,chunk_id,ROW_NUMBER() OVER(PARTITION BY service_name ORDER BY distance,chunk_id) k_rank
            FROM vr WHERE keyword_hit=1
        ), fused AS (
          SELECT vr.*,1/(60+v_rank)+CASE WHEN kr.k_rank IS NULL THEN 0 ELSE 1/(60+kr.k_rank) END rrf
            FROM vr LEFT JOIN kr ON kr.dataset_id=vr.dataset_id AND kr.chunk_id=vr.chunk_id
        ), ranked AS (
          SELECT fused.*,ROW_NUMBER() OVER(PARTITION BY service_name ORDER BY rrf DESC,distance,chunk_id) rn FROM fused
        )
        SELECT chunk_id,service_name,parent_start_utc,first_event_utc,last_event_utc,rrf,distance
          FROM ranked WHERE rn<=:k ORDER BY service_name,rn
        """
        binds = self.scope(dataset_id, services, window)
        floor=utc(window.start)
        floor=floor.replace(minute=floor.minute//2*2,second=0,microsecond=0)
        binds.update(q=vector, pattern=code_pattern(query), k=limit, parent_floor=floor)
        return [RetrievedChunk(
            dataset_id=dataset_id, chunk_id=cid, service=svc,
            parent_window=TimeWindow(start=parent.replace(tzinfo=timezone.utc),
                                     end=(parent+timedelta(minutes=2)).replace(tzinfo=timezone.utc)),
            first_event_at=first.replace(tzinfo=timezone.utc), last_event_at=last.replace(tzinfo=timezone.utc),
            retrieval_score=float(rrf), vector_distance=float(distance),
        ) for cid, svc, parent, first, last, rrf, distance in self.read(sql, binds)]

    def projection(self):
        return """e.event_id,e.event_utc,e.service_name,e.trace_id,e.severity,
                  JSON_SERIALIZE(e.record_json RETURNING CLOB),s.source_id,s.object_key,
                  e.line_no,s.etag,s.version_id,s.sha256,e.dataset_id"""

    def joins(self):
        return (f"FROM {self.table('PLP1_R_EVENTS')} e JOIN {self.table('PLP1_R_SOURCES')} s "
                "ON s.dataset_id=e.dataset_id AND s.source_id=e.source_id")

    @staticmethod
    def order_sql():
        return " ORDER BY e.event_utc,e.service_name,s.object_key,e.line_no,e.event_id"

    def chunk_events(self, dataset_id, chunk_ids, services, window):
        if not chunk_ids:
            return [], {}
        sql = f"""SELECT m.chunk_id,m.ordinal_no,{self.projection()}
          {self.joins()} JOIN {self.table('PLP1_R_CHUNK_EVENTS')} m
            ON m.dataset_id=e.dataset_id AND m.event_id=e.event_id
         WHERE m.dataset_id=:d AND m.chunk_id IN ({self.ids_sql()})
           AND e.service_name IN ({self.service_sql()})
           AND e.event_utc>=:start_utc AND e.event_utc<:end_utc
         ORDER BY m.chunk_id,m.ordinal_no"""
        rows = self.read(sql, dict(self.scope(dataset_id, services, window), ids=json.dumps(chunk_ids)))
        events, memberships = {}, {}
        for cid, _, *row in rows:
            event = event_from_row(row)
            events[event.event_id] = event
            memberships.setdefault(cid, []).append(event.event_id)
        return list(events.values()), memberships

    def event_samples(self, dataset_id, services, window, event_types, per_type=24):
        """Select bounded samples across the full time window by event type."""
        if not 1 <= per_type <= 32 or not 1 <= len(event_types) <= 8:
            raise ValueError("Invalid event sample limits")
        event_type = "json_value(e.record_json, '$.fields.event' returning varchar2(128))"
        sql = f"""
            SELECT event_id FROM (
                SELECT e.event_id,
                    row_number() over (partition by {event_type} order by e.event_utc, e.event_id) AS ordinal,
                    count(*) over (partition by {event_type}) AS total
                FROM {self.table('PLP1_R_EVENTS')} e
                WHERE e.dataset_id=:d AND e.service_name IN ({self.service_sql()})
                  AND e.event_utc>=:start_utc AND e.event_utc<:end_utc
                  AND {event_type} IN ({self.ids_sql('types')})
            )
            WHERE mod(ordinal - 1, greatest(1, ceil(total / :per_type))) = 0
        """
        bounds = dict(self.scope(dataset_id, services, window), types=json.dumps(event_types), per_type=per_type)
        ids = [row[0] for row in self.read(sql, bounds)]
        return self.events(dataset_id, ids, services, window)

    def events(self, dataset_id, event_ids, services, window):
        if not event_ids:
            return []
        sql = f"""SELECT {self.projection()} {self.joins()}
          WHERE e.dataset_id=:d AND e.event_id IN ({self.ids_sql()})
            AND e.service_name IN ({self.service_sql()})
            AND e.event_utc>=:start_utc AND e.event_utc<:end_utc""" + self.order_sql()
        # Keep JSON binds bounded: large CLOB binds can fail with ORA-01460 on
        # some Oracle/driver combinations. Preserve exact events and ordering.
        batches, batch, size = [], [], 2
        for event_id in dict.fromkeys(event_ids):
            encoded_size = len(json.dumps(event_id).encode("utf-8")) + 2
            if encoded_size > 8000:
                raise ValueError("Event ID exceeds the supported bind size")
            if batch and size + encoded_size > 8000:
                batches.append(batch)
                batch, size = [], 2
            batch.append(event_id)
            size += encoded_size
        if batch:
            batches.append(batch)
        events = []
        for batch in batches:
            rows = self.read(sql, dict(self.scope(dataset_id, services, window), ids=json.dumps(batch)))
            events.extend(event_from_row(row) for row in rows)
        return sorted(events, key=event_order)

    def room_events(self, dataset_id, services, window, event_types):
        """Exact structured observations inside the session's permitted services and time."""
        sql = f"""SELECT {self.projection()} {self.joins()}
          WHERE e.dataset_id=:d AND e.service_name IN ({self.service_sql()})
            AND e.event_utc>=:start_utc AND e.event_utc<:end_utc
            AND JSON_VALUE(e.record_json, '$.fields.event') IN ({self.ids_sql('types')})
          """ + self.order_sql()
        binds = dict(self.scope(dataset_id, services, window), types=json.dumps(event_types))
        return [event_from_row(row) for row in self.read(sql, binds)]

    def impact_measurements(self, dataset_id, services, window):
        """Resolve measured rates separately from the model's ranked hypotheses."""
        sql = f"""SELECT {self.projection()} {self.joins()}
          WHERE e.dataset_id=:d AND e.service_name IN ({self.service_sql()})
            AND e.event_utc>=:start_utc AND e.event_utc<:end_utc
            AND JSON_VALUE(e.record_json, '$.fields.observed_pct' RETURNING NUMBER) BETWEEN 0 AND 100
            AND JSON_VALUE(e.record_json, '$.fields.baseline_pct' RETURNING NUMBER) BETWEEN 0 AND 100
          """ + self.order_sql()
        return [event_from_row(row) for row in self.read(sql, self.scope(dataset_id, services, window))]

    def failed_checkout_trace(self, dataset_id, services, window):
        """Find an actual failed checkout with a gateway response and a payment hop."""
        events = self.table("PLP1_R_EVENTS")
        sql = f"""SELECT e.trace_id FROM {events} e
          WHERE e.dataset_id=:d AND e.service_name='api-gateway'
            AND e.service_name IN ({self.service_sql()})
            AND e.event_utc>=:start_utc AND e.event_utc<:end_utc
            AND JSON_VALUE(e.record_json, '$.fields.status' RETURNING NUMBER) >= 400
            AND EXISTS (SELECT 1 FROM {events} p
              WHERE p.dataset_id=e.dataset_id AND p.trace_id=e.trace_id
                AND p.service_name='payments-svc' AND p.service_name IN ({self.service_sql()})
                AND p.event_utc>=:start_utc AND p.event_utc<:end_utc)
          ORDER BY e.event_utc,e.event_id FETCH FIRST 1 ROW ONLY"""
        rows = self.read(sql, self.scope(dataset_id, services, window))
        return rows[0][0] if rows else None

    def trace_events(self, dataset_id, trace_ids, services, window):
        if not trace_ids:
            return []
        # Batched equality lookups use (dataset_id,trace_id,event_utc).
        sql = f"""SELECT {self.projection()} {self.joins()}
          WHERE e.dataset_id=:d AND e.trace_id IN ({self.ids_sql('traces')})
            AND e.service_name IN ({self.service_sql()})
            AND e.event_utc>=:start_utc AND e.event_utc<:end_utc""" + self.order_sql()
        return [event_from_row(r) for r in self.read(sql, dict(self.scope(dataset_id, services, window), traces=json.dumps(sorted(set(trace_ids)))))]

    def timeline(self, dataset_id, event_ids, services, window):
        if not event_ids:
            return []
        events = self.table("PLP1_R_EVENTS")
        sql = f"""WITH seed AS (
          SELECT event_id,trace_id,severity FROM {events}
           WHERE dataset_id=:d AND event_id IN ({self.ids_sql()})
             AND service_name IN ({self.service_sql()})
             AND event_utc>=:start_utc AND event_utc<:end_utc
        ), traces AS (
          SELECT DISTINCT trace_id FROM seed WHERE severity IN ('WARN','ERROR') AND trace_id IS NOT NULL
        ), ids AS (
          SELECT event_id FROM seed
          UNION
          SELECT e.event_id FROM {events} e JOIN traces t ON t.trace_id=e.trace_id
           WHERE e.dataset_id=:d AND e.service_name IN ({self.service_sql()})
             AND e.event_utc>=:start_utc AND e.event_utc<:end_utc
        )
        SELECT {self.projection()} {self.joins()}
          JOIN ids i ON i.event_id=e.event_id WHERE e.dataset_id=:d""" + self.order_sql()
        return [event_from_row(r) for r in self.read(sql, dict(self.scope(dataset_id, services, window), ids=json.dumps(event_ids)))]

    def close(self):
        self.pool.close()
