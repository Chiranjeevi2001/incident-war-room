"""Admission and durable READY handoff for an explicitly configured ingestion feed."""
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
import re

from Application.proactive_rules import build_windows, instant


@dataclass(frozen=True)
class Feed:
    environment: str
    stream: str
    namespace: str
    bucket: str
    prefix: str
    services: tuple[str, ...]

    def __post_init__(self):
        for value in (self.environment, self.stream, self.namespace, self.bucket):
            if not isinstance(value, str) or not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}', value):
                raise ValueError('Invalid authorized feed identity')
        if not self.prefix or any(not re.fullmatch(r'[a-zA-Z0-9_-]+', part) for part in self.prefix.split('/')):
            raise ValueError('Expected a literal object prefix without a trailing slash')
        if not isinstance(self.services, (list, tuple)) or not 1 <= len(self.services) <= 16 or any(
                not isinstance(s, str) or not re.fullmatch(r'[a-z][a-z0-9-]{0,63}', s) for s in self.services):
            raise ValueError('Expected an explicit list of authorized services')
        object.__setattr__(self, 'services', tuple(sorted(set(self.services))))

    @property
    def feed_id(self):
        canonical = [self.environment, self.stream, self.namespace, self.bucket, self.prefix, self.services]
        return hashlib.sha256(json.dumps(canonical, separators=(',', ':')).encode()).hexdigest()


def configured_feed():
    value = os.environ.get('PAYLOOM_PROACTIVE_FEED_JSON')
    return Feed(**json.loads(value)) if value else None


def ensure_schema(conn):
    """Provision once on a dedicated loader connection, before any publication transaction."""
    with conn.cursor() as cur:
        cur.execute('''CREATE TABLE IF NOT EXISTS PLP1_PROACTIVE_READY (
            feed_id VARCHAR2(64) NOT NULL, dataset_id VARCHAR2(64) NOT NULL REFERENCES PLP1_DATASETS,
            manifest_sha256 VARCHAR2(64) NOT NULL, ingested_utc TIMESTAMP(6),
            payload_json JSON NOT NULL, consumed_utc TIMESTAMP(6), PRIMARY KEY(feed_id, dataset_id))''')
        cur.execute('''CREATE INDEX IF NOT EXISTS PLP1_PROACTIVE_QUEUE ON PLP1_PROACTIVE_READY
                       (feed_id,consumed_utc,ingested_utc)''')


def _coverage(config):
    left, right = instant(config['source_start']), instant(config['source_end'])
    if right <= left or (right - left).total_seconds() > 172800:
        raise ValueError('Invalid READY dataset coverage')
    intervals = config.get('coverage_windows', [dict(start=left.isoformat(), end=right.isoformat())])
    if not isinstance(intervals, list) or not 1 <= len(intervals) <= 1440:
        raise ValueError('Invalid number of READY coverage windows')
    result, prev = [], left
    for a, b in sorted((instant(i['start']), instant(i['end'])) for i in intervals):
        if a < prev or b <= a or b > right:
            raise ValueError('Unexpected disjoint READY coverage')
        result.append(dict(start=a.isoformat(), end=b.isoformat()))
        prev = b
    return result


def _admitted_sources(feed, config, srows):
    sources = {}
    allowed = set(feed.services)
    for sid, ns, bucket, key, *_ in srows:
        if ns != feed.namespace or bucket != feed.bucket:
            return None
        suffix = key.removeprefix(feed.prefix + '/')
        match = re.fullmatch(r'([a-z][a-z0-9-]*)/(\d{4}-\d{2}-\d{2})_log\.jsonl', suffix)
        if not key.startswith(feed.prefix + '/') or not match or match[1] not in allowed:
            return None
        sources[sid] = (key, match[1])
    declared = config.get('services')
    if not isinstance(declared, list) or not declared or set(declared) != {service for _, service in sources.values()}:
        return None
    return sources


def stage_receipt(conn, feed, dataset, manifest, config, srows, erows, ingested_at):
    """Enqueue on the loader's open transaction. Unauthorized source manifests are ignored in full."""
    sources = _admitted_sources(feed, config, srows)
    if not sources:
        return False
    intervals = _coverage(config)
    def events():
        for eid, sid, line, service, stamp, trace, severity, record in erows:
            object_key, source_service = sources[sid]
            if service != source_service or service != record['service']:
                raise ValueError('Source object service differs from the event service')
            yield dict(event_id=eid, source_id=sid, object_key=object_key, line=line, record=record)
    windows = build_windows(events(), coverage=intervals, services=config['services'])
    payload = dict(coverage=intervals, services=sorted(config['services']), windows=windows)
    import oracledb
    with conn.cursor() as cur:
        cur.setinputsizes(None, None, None, oracledb.DB_TYPE_TIMESTAMP, oracledb.DB_TYPE_JSON)
        cur.execute('''INSERT INTO PLP1_PROACTIVE_READY(feed_id,dataset_id,manifest_sha256,ingested_utc,payload_json)
                       VALUES (:1,:2,:3,:4,:5)''',
                    (feed.feed_id, dataset, manifest, ingested_at.astimezone(timezone.utc).replace(tzinfo=None) if ingested_at else None, payload))
    return True


def _read_json(value):
    return json.loads(value.read() if hasattr(value, 'read') else value)


def backfill_ready(conn, feed, dataset_id):
    """Explicitly enqueue a previously published snapshot on a dedicated loader connection."""
    if conn.autocommit or feed is None:
        raise ValueError('Backfill requires an authorized feed and a transaction')
    with conn.cursor() as cur:
        try:
            cur.execute("""SELECT manifest_sha256, JSON_SERIALIZE(config_json RETURNING CLOB)
                FROM PLP1_DATASETS WHERE dataset_id=:d AND state='READY' FOR UPDATE""", d=dataset_id)
            row = cur.fetchone()
            if row is None:
                raise ValueError('Eligible READY snapshot required')
            manifest, config = row[0], _read_json(row[1])
            cur.execute('SELECT 1 FROM PLP1_PROACTIVE_READY WHERE feed_id=:f AND dataset_id=:d',
                        f=feed.feed_id, d=dataset_id)
            if cur.fetchone():
                conn.rollback()
                return False
            cur.execute('''SELECT source_id,namespace_name,bucket_name,object_key FROM PLP1_R_SOURCES
                WHERE dataset_id=:d''', d=dataset_id)
            sources = cur.fetchall()
            if not _admitted_sources(feed, config, sources):
                raise ValueError('Eligible READY snapshot required')
            cur.execute('''SELECT event_id,source_id,line_no,service_name,event_utc,trace_id,severity,
                JSON_SERIALIZE(record_json RETURNING CLOB) FROM PLP1_R_EVENTS WHERE dataset_id=:d''', d=dataset_id)
            rows = ((*r[:-1], _read_json(r[-1])) for r in cur)
            # Older snapshots record READY time only. Preserve the unknown ingestion time.
            stage_receipt(conn, feed, dataset_id, manifest, config, sources, rows, None)
            conn.commit()
            return True
        except Exception:
            conn.rollback()
            raise


def _owner(schema):
    if schema is None:
        return ''
    if not re.fullmatch(r'[a-zA-Z][a-zA-Z0-9_]{0,127}', schema):
        raise ValueError('Expected a simple Oracle schema name')
    return schema + '.'


def _iso(timestamp):
    return timestamp.replace(tzinfo=timezone.utc).isoformat() if timestamp is not None else None


def read_pending(conn, feed, *, dataset_id=None, limit=1, schema=None):
    """Read committed receipts only. An untrusted notification cannot grant evidence access."""
    if feed is None:
        return []
    if type(limit) is not int or not 1 <= limit <= 16:
        raise ValueError('Read at most sixteen READY receipts at once')
    owner = _owner(schema)
    where_dataset = 'AND r.dataset_id=:dataset' if dataset_id is not None else ''
    binds = dict(feed=feed.feed_id, n=limit)
    if dataset_id is not None:
        binds['dataset'] = dataset_id
    with conn.cursor() as cur:
        cur.execute(f'''SELECT r.dataset_id,r.manifest_sha256,r.ingested_utc,d.published_utc,JSON_SERIALIZE(r.payload_json RETURNING CLOB)
            FROM {owner}PLP1_PROACTIVE_READY r JOIN {owner}PLP1_DATASETS d ON r.dataset_id=d.dataset_id
            AND d.manifest_sha256=r.manifest_sha256 WHERE d.state='READY' AND r.feed_id=:feed
            AND r.consumed_utc IS NULL {where_dataset} ORDER BY d.published_utc,r.dataset_id FETCH FIRST :n ROWS ONLY''', binds)
        return [dict(**_read_json(payload), feed_id=feed.feed_id, environment=feed.environment, stream=feed.stream,
                     dataset_id=dataset, manifest_sha256=manifest, ingested_at=_iso(arrived), ready_at=_iso(ready))
                for dataset, manifest, arrived, ready, payload in cur]


def acknowledge(conn, feed, dataset_id, *, schema=None):
    """Mark a receipt consumed only after the receiver's durable, idempotent local commit."""
    with conn.cursor() as cur:
        cur.execute(f'''UPDATE {_owner(schema)}PLP1_PROACTIVE_READY SET consumed_utc=SYS_EXTRACT_UTC(SYSTIMESTAMP)
                       WHERE feed_id=:feed AND dataset_id=:dataset AND consumed_utc IS NULL''',
                    feed=feed.feed_id, dataset=dataset_id)
    conn.commit()
