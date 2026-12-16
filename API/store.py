"""Oracle persistence for API-owned investigation metadata and progress."""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from uuid import uuid4


class StoreError(Exception):
    def __init__(self, code, message):
        self.code, self.message = code, message
        super().__init__(message)


class OracleStore:
    def __init__(self, pool, schema=None):
        if schema and not re.fullmatch(r"[A-Za-z][A-Za-z0-9_$#]{0,127}", schema):
            raise ValueError("Invalid application schema")
        self.pool = pool
        self.prefix = f'"{schema.upper()}".' if schema else ""

    def t(self, name):
        return self.prefix + name

    def initialize(self):
        ddl = [
            f"""CREATE TABLE {self.t('PAYLOOM_API_INVESTIGATIONS')} (
                investigation_id VARCHAR2(36) PRIMARY KEY, dataset_id VARCHAR2(256) NOT NULL,
                thread_id VARCHAR2(36) NOT NULL, status VARCHAR2(40) NOT NULL,
                revision NUMBER(10) NOT NULL, request_json CLOB NOT NULL,
                state_json CLOB, pending_json CLOB, progress_json CLOB, error_code VARCHAR2(64),
                created_at TIMESTAMP WITH TIME ZONE NOT NULL,
                updated_at TIMESTAMP WITH TIME ZONE NOT NULL)""",
            f"""CREATE TABLE {self.t('PAYLOOM_API_EVENTS')} (
                investigation_id VARCHAR2(36) NOT NULL, event_id NUMBER(12) NOT NULL,
                event_type VARCHAR2(40) NOT NULL, data_json CLOB NOT NULL,
                created_at TIMESTAMP WITH TIME ZONE NOT NULL,
                CONSTRAINT PAYLOOM_API_EVENTS_PK PRIMARY KEY(investigation_id,event_id))""",
            f"""CREATE TABLE {self.t('PAYLOOM_API_IDEMPOTENCY')} (
                principal_id VARCHAR2(256) NOT NULL, route_key VARCHAR2(256) NOT NULL,
                idem_key VARCHAR2(256) NOT NULL, body_hash VARCHAR2(64) NOT NULL,
                response_json CLOB, created_at TIMESTAMP WITH TIME ZONE NOT NULL,
                CONSTRAINT PAYLOOM_API_IDEMPOTENCY_PK PRIMARY KEY(principal_id,route_key,idem_key))""",
            f"""CREATE TABLE {self.t('PAYLOOM_API_AUDIT')} (
                audit_id VARCHAR2(36) PRIMARY KEY, investigation_id VARCHAR2(36) NOT NULL,
                principal_id VARCHAR2(256) NOT NULL, action VARCHAR2(80) NOT NULL,
                details_json CLOB NOT NULL, created_at TIMESTAMP WITH TIME ZONE NOT NULL)""",
        ]
        import oracledb
        with self.pool.acquire() as conn:
            for statement in ddl:
                try:
                    with conn.cursor() as cur:
                        cur.execute(statement)
                except oracledb.DatabaseError as exc:
                    err = exc.args[0]
                    if getattr(err, "code", None) != 955:
                        raise
            conn.commit()

    @staticmethod
    def _read(value):
        return value.read() if hasattr(value, "read") else value

    @classmethod
    def _record(cls, row):
        if not row:
            return None
        keys = ("id", "dataset_id", "thread_id", "status", "revision", "request", "state", "pending", "progress", "error_code", "created_at", "updated_at")
        return dict(zip(keys, [*row[:5], *(cls._read(v) for v in row[5:9]), *row[9:]]))

    def _fetch_record(self, cur, investigation_id, lock=False):
        cur.execute(f"SELECT investigation_id,dataset_id,thread_id,status,revision,request_json,state_json,pending_json,progress_json,error_code,created_at,updated_at FROM {self.t('PAYLOOM_API_INVESTIGATIONS')} WHERE investigation_id=:id" + (" FOR UPDATE" if lock else ""), {"id": investigation_id})
        return self._record(cur.fetchone())

    def dataset(self, dataset_id, schema=None, pool=None):
        from RAG.retrieval.oracle import OracleEvidenceStore
        return OracleEvidenceStore(pool or self.pool, schema=schema).dataset(dataset_id)

    def create(self, *, investigation_id, dataset_id, thread_id, request_payload, principal, idem_key, body_hash):
        now = datetime.now(timezone.utc)
        import oracledb
        with self.pool.acquire() as conn:
            try:
                with conn.cursor() as cur:
                    cur.execute(f"SELECT body_hash,response_json FROM {self.t('PAYLOOM_API_IDEMPOTENCY')} WHERE principal_id=:p AND route_key='create' AND idem_key=:k", {"p": principal, "k": idem_key})
                    found = cur.fetchone()
                    if found:
                        if found[0] != body_hash:
                            raise StoreError("IDEMPOTENCY_CONFLICT", "Idempotency key was used with a different request")
                        return json.loads(self._read(found[1])) | {"_replay":True}
                    cur.setinputsizes(r=oracledb.DB_TYPE_CLOB)
                    cur.execute(f"INSERT INTO {self.t('PAYLOOM_API_INVESTIGATIONS')} (investigation_id,dataset_id,thread_id,status,revision,request_json,created_at,updated_at) VALUES (:id,:d,:t,'queued',1,:r,:n,:n)", {"id": investigation_id, "d": dataset_id, "t": thread_id, "r": json.dumps(request_payload), "n": now})
                    result = {"investigation_id": investigation_id, "dataset_id": dataset_id, "status": "queued", "revision": 1, "created_at": now.isoformat()}
                    cur.setinputsizes(r=oracledb.DB_TYPE_CLOB)
                    cur.execute(f"INSERT INTO {self.t('PAYLOOM_API_IDEMPOTENCY')} VALUES (:p,'create',:k,:h,:r,:n)", {"p": principal, "k": idem_key, "h": body_hash, "r": json.dumps(result), "n": now})
                    cur.setinputsizes(d=oracledb.DB_TYPE_CLOB)
                    cur.execute(f"INSERT INTO {self.t('PAYLOOM_API_AUDIT')} VALUES (:a,:i,:p,'investigation_created',:d,:n)", {"a": str(uuid4()), "i": investigation_id, "p": principal, "d": "{}", "n": now})
                conn.commit()
                return result
            except oracledb.DatabaseError as exc:
                conn.rollback()
                err = exc.args[0]
                if getattr(err, "code", None) == 1:
                    with conn.cursor() as cur:
                        cur.execute(f"SELECT body_hash,response_json FROM {self.t('PAYLOOM_API_IDEMPOTENCY')} WHERE principal_id=:p AND route_key='create' AND idem_key=:k", {"p": principal, "k": idem_key})
                        found = cur.fetchone()
                    if found and found[0] == body_hash:
                        return json.loads(self._read(found[1])) | {"_replay":True}
                    raise StoreError("IDEMPOTENCY_CONFLICT", "Idempotency key conflicts with an earlier request") from None
                raise

    def get(self, investigation_id):
        with self.pool.acquire() as conn, conn.cursor() as cur:
            row = self._fetch_record(cur, investigation_id)
            return row

    def list(self, limit=50):
        with self.pool.acquire() as conn, conn.cursor() as cur:
            cur.execute(f"SELECT investigation_id,dataset_id,thread_id,status,revision,request_json,state_json,pending_json,progress_json,error_code,created_at,updated_at FROM {self.t('PAYLOOM_API_INVESTIGATIONS')} ORDER BY created_at DESC FETCH FIRST :n ROWS ONLY", {"n": limit})
            return [self._record(row) for row in cur.fetchall()]

    def recoverable(self):
        with self.pool.acquire() as conn, conn.cursor() as cur:
            cur.execute(f"SELECT investigation_id,dataset_id,thread_id,status,revision,request_json,state_json,pending_json,progress_json,error_code,created_at,updated_at FROM {self.t('PAYLOOM_API_INVESTIGATIONS')} WHERE status IN ('queued','investigating')")
            return [self._record(row) for row in cur.fetchall()]

    def set_status(self, investigation_id, status, state=None, error_code=None):
        now = datetime.now(timezone.utc)
        with self.pool.acquire() as conn, conn.cursor() as cur:
            import oracledb
            cur.setinputsizes(v=oracledb.DB_TYPE_CLOB)
            cur.execute(f"UPDATE {self.t('PAYLOOM_API_INVESTIGATIONS')} SET status=:s,state_json=COALESCE(:v,state_json),error_code=:e,updated_at=:n WHERE investigation_id=:i", {"s": status, "v": json.dumps(state) if state is not None else None, "e": error_code, "n": now, "i": investigation_id})
            conn.commit()

    def set_progress(self, investigation_id, progress):
        with self.pool.acquire() as conn, conn.cursor() as cur:
            import oracledb
            cur.setinputsizes(p=oracledb.DB_TYPE_CLOB)
            cur.execute(f"UPDATE {self.t('PAYLOOM_API_INVESTIGATIONS')} SET progress_json=:p,updated_at=:n WHERE investigation_id=:i", {"p": json.dumps(progress), "n": datetime.now(timezone.utc), "i": investigation_id})
            conn.commit()

    def queue_action(self, *, investigation_id, expected_revision, route, answer, principal, idem_key, body_hash):
        now = datetime.now(timezone.utc)
        import oracledb
        with self.pool.acquire() as conn:
            try:
                with conn.cursor() as cur:
                    cur.execute(f"SELECT body_hash,response_json FROM {self.t('PAYLOOM_API_IDEMPOTENCY')} WHERE principal_id=:p AND route_key=:r AND idem_key=:k", {"p": principal, "r": investigation_id + ':' + route, "k": idem_key})
                    found = cur.fetchone()
                    if found:
                        if found[0] != body_hash:
                            raise StoreError("IDEMPOTENCY_CONFLICT", "Idempotency key was used with a different request")
                        return (json.loads(self._read(found[1])) | {"_replay":True}) if found[1] else {"_replay":True}
                    record = self._fetch_record(cur, investigation_id, lock=True)
                    if not record:
                        raise StoreError("NOT_FOUND", "Investigation not found")
                    # Recheck after acquiring the investigation lock so simultaneous retries
                    # with the same idempotency key return the first committed result.
                    cur.execute(f"SELECT body_hash,response_json FROM {self.t('PAYLOOM_API_IDEMPOTENCY')} WHERE principal_id=:p AND route_key=:r AND idem_key=:k", {"p": principal, "r": investigation_id + ':' + route, "k": idem_key})
                    found = cur.fetchone()
                    if found:
                        if found[0] != body_hash:
                            raise StoreError("IDEMPOTENCY_CONFLICT", "Idempotency key was used with a different request")
                        return (json.loads(self._read(found[1])) | {"_replay":True}) if found[1] else {"_replay":True}
                    if int(record["revision"]) != expected_revision:
                        raise StoreError("REVISION_CONFLICT", "Investigation has changed; refresh before submitting")
                    expected_status = {"clarification":"awaiting_clarification", "remediation_review":"awaiting_remediation_review", "runbook_gap":"awaiting_solution", "report_review":"awaiting_report_review", "confirm_report_edit":"awaiting_edit_confirmation", "runbook_publication":"awaiting_runbook_approval"}.get(route)
                    if record["status"] != expected_status:
                        raise StoreError("INVALID_STATE", "Investigation is not waiting for this action")
                    revision = int(record["revision"]) + 1
                    result = {"investigation_id": investigation_id, "status": "queued", "revision": revision}
                    cur.setinputsizes(pending=oracledb.DB_TYPE_CLOB)
                    cur.execute(f"UPDATE {self.t('PAYLOOM_API_INVESTIGATIONS')} SET status='queued',revision=:v,pending_json=:pending,updated_at=:n WHERE investigation_id=:i", {"v": revision, "pending": json.dumps({"route": route, "answer": answer}), "n": now, "i": investigation_id})
                    cur.setinputsizes(v=oracledb.DB_TYPE_CLOB)
                    cur.execute(f"INSERT INTO {self.t('PAYLOOM_API_IDEMPOTENCY')} VALUES (:p,:r,:k,:h,:v,:n)", {"p": principal, "r": investigation_id + ':' + route, "k": idem_key, "h": body_hash, "v": json.dumps(result), "n": now})
                    cur.setinputsizes(d=oracledb.DB_TYPE_CLOB)
                    cur.execute(f"INSERT INTO {self.t('PAYLOOM_API_AUDIT')} VALUES (:a,:i,:p,:r,:d,:n)", {"a": str(uuid4()), "i": investigation_id, "p": principal, "r": route, "d": json.dumps(answer), "n": now})
                conn.commit()
                return result
            except oracledb.DatabaseError:
                conn.rollback()
                raise

    def append_event(self, investigation_id, event_type, payload):
        now = datetime.now(timezone.utc)
        with self.pool.acquire() as conn, conn.cursor() as cur:
            cur.execute(f"SELECT investigation_id FROM {self.t('PAYLOOM_API_INVESTIGATIONS')} WHERE investigation_id=:i FOR UPDATE", {"i": investigation_id})
            cur.execute(f"SELECT NVL(MAX(event_id),0)+1 FROM {self.t('PAYLOOM_API_EVENTS')} WHERE investigation_id=:i", {"i": investigation_id})
            event_id = int(cur.fetchone()[0])
            import oracledb
            cur.setinputsizes(d=oracledb.DB_TYPE_CLOB)
            cur.execute(f"INSERT INTO {self.t('PAYLOOM_API_EVENTS')} VALUES (:i,:e,:t,:d,:n)", {"i": investigation_id, "e": event_id, "t": event_type, "d": json.dumps(payload), "n": now})
            conn.commit()
        return event_id

    def clear_pending(self, investigation_id):
        with self.pool.acquire() as conn, conn.cursor() as cur:
            cur.execute(f"UPDATE {self.t('PAYLOOM_API_INVESTIGATIONS')} SET pending_json=NULL,updated_at=:n WHERE investigation_id=:i", {"n": datetime.now(timezone.utc), "i": investigation_id})
            conn.commit()

    def finish_action(self, investigation_id, status, state):
        """Publish graph state and clear the accepted decision in one transaction."""
        import oracledb
        with self.pool.acquire() as conn, conn.cursor() as cur:
            cur.setinputsizes(v=oracledb.DB_TYPE_CLOB)
            cur.execute(f"UPDATE {self.t('PAYLOOM_API_INVESTIGATIONS')} SET status=:s,state_json=:v,pending_json=NULL,error_code=NULL,updated_at=:n WHERE investigation_id=:i", {"s": status, "v": json.dumps(state), "n": datetime.now(timezone.utc), "i": investigation_id})
            conn.commit()

    def events_after(self, investigation_id, event_id):
        with self.pool.acquire() as conn, conn.cursor() as cur:
            cur.execute(f"SELECT event_id,event_type,data_json,created_at FROM {self.t('PAYLOOM_API_EVENTS')} WHERE investigation_id=:i AND event_id>:e ORDER BY event_id FETCH FIRST 100 ROWS ONLY", {"i": investigation_id, "e": event_id})
            return [{"id": int(r[0]), "type": r[1], "data": json.loads(self._read(r[2])), "created_at": r[3].isoformat()} for r in cur.fetchall()]

    @staticmethod
    def digest(payload):
        return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
