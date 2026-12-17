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


def validate_action_target(route, answer, state):
    """Reject stale or unsupported review data before it reaches durable storage."""
    action = state.get("current_action") or {}
    if action and action.get("type") != route:
        raise StoreError("INVALID_STATE", "Investigation is not waiting for this action")
    target = {"remediation_review": "proposal_id", "report_review": "report_id",
              "confirm_report_edit": "report_id"}.get(route)
    if target:
        expected = action.get(target) or state.get(target)
        if not expected or not isinstance(answer, dict) or answer.get(target) != expected:
            raise StoreError("INVALID_TARGET", "Review target is no longer current")
    if route == "remediation_review" and answer.get("decision") == "approved":
        runbook = action.get("runbook") or state.get("runbook") or {}
        if str(runbook.get("risk", "")).lower() == "high" and answer.get("confirmation_runbook_id") != runbook.get("id"):
            raise StoreError("CONFIRMATION_REQUIRED", "Enter the runbook ID to confirm this high-risk recommendation")
    if route == "report_review":
        ids = answer.get("cited_event_ids")
        edited = answer.get("edited_text")
        if answer.get("decision") != "edit_and_approve" and (ids is not None or edited is not None):
            raise StoreError("INVALID_REVIEW", "Edited content requires an edit decision")
        if ids is not None:
            evidence = {event.get("event_id") for event in state.get("timeline", [])}
            if not set(ids) <= evidence:
                raise StoreError("INVALID_CITATIONS", "Report cites unknown evidence")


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
            f"""CREATE TABLE {self.t('PAYLOOM_API_TURNS')} (
                turn_id VARCHAR2(36) PRIMARY KEY, investigation_id VARCHAR2(36) NOT NULL,
                sequence_no NUMBER(10) NOT NULL, thread_id VARCHAR2(36) NOT NULL,
                status VARCHAR2(40) NOT NULL, request_json CLOB NOT NULL, state_json CLOB,
                created_at TIMESTAMP WITH TIME ZONE NOT NULL, updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
                CONSTRAINT PAYLOOM_API_TURNS_SEQ_UK UNIQUE(investigation_id, sequence_no))""",
            f"""CREATE TABLE {self.t('PAYLOOM_API_WORKER_LOCK')} (
                lock_id NUMBER(1) PRIMARY KEY)""",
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
            # Existing thread IDs remain unchanged, so old checkpoints remain addressable.
            with conn.cursor() as cur:
                cur.execute(f"MERGE INTO {self.t('PAYLOOM_API_WORKER_LOCK')} t USING (SELECT 1 lock_id FROM dual) s ON (t.lock_id=s.lock_id) WHEN NOT MATCHED THEN INSERT (lock_id) VALUES (s.lock_id)")
                cur.execute(f"""INSERT INTO {self.t('PAYLOOM_API_TURNS')}
                    (turn_id,investigation_id,sequence_no,thread_id,status,request_json,state_json,created_at,updated_at)
                    SELECT i.investigation_id,i.investigation_id,1,i.thread_id,i.status,i.request_json,i.state_json,i.created_at,i.updated_at
                    FROM {self.t('PAYLOOM_API_INVESTIGATIONS')} i
                    WHERE NOT EXISTS (SELECT 1 FROM {self.t('PAYLOOM_API_TURNS')} t WHERE t.investigation_id=i.investigation_id)""")
            conn.commit()

    def acquire_worker_lock(self):
        """Hold a database row lock for the lifetime of the sole worker."""
        conn = self.pool.acquire()
        try:
            with conn.cursor() as cur:
                cur.execute(f"SELECT lock_id FROM {self.t('PAYLOOM_API_WORKER_LOCK')} WHERE lock_id=1 FOR UPDATE NOWAIT")
                if not cur.fetchone():
                    raise RuntimeError("Worker lock row is missing")
            return conn
        except Exception:
            conn.close()
            raise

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

    def lookup_idempotent(self, principal, route, key, body_hash):
        """Read a committed replay before depending on external guardrails."""
        with self.pool.acquire() as conn, conn.cursor() as cur:
            cur.execute(f"SELECT body_hash,response_json FROM {self.t('PAYLOOM_API_IDEMPOTENCY')} WHERE principal_id=:p AND route_key=:r AND idem_key=:k", {"p":principal, "r":route, "k":key})
            found = cur.fetchone()
            if not found:
                return None
            if found[0] != body_hash:
                raise StoreError("IDEMPOTENCY_CONFLICT", "Idempotency key was used with a different request")
            return json.loads(self._read(found[1])) if found[1] else None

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
                    cur.setinputsizes(r=oracledb.DB_TYPE_CLOB)
                    cur.execute(f"INSERT INTO {self.t('PAYLOOM_API_TURNS')} (turn_id,investigation_id,sequence_no,thread_id,status,request_json,created_at,updated_at) VALUES (:id,:id,1,:t,'queued',:r,:n,:n)", {"id": investigation_id, "t": thread_id, "r": json.dumps(request_payload), "n": now})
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

    def restore_action(self, investigation_id, revision, status, action):
        """Backfill an old pause only if its revision and lifecycle are unchanged."""
        import oracledb
        with self.pool.acquire() as conn, conn.cursor() as cur:
            row = self._fetch_record(cur, investigation_id, lock=True)
            if not row or int(row["revision"]) != revision or row["status"] != status:
                conn.rollback()
                return False
            state = json.loads(row["state"]) if isinstance(row.get("state"), str) else row.get("state") or {}
            existing = state.get("current_action") or {}
            if ((existing.get("checkpoint_id") and existing.get("interrupt_id") and "resume_marker" in existing)
                    or (existing.get("type") and existing.get("type") != action.get("type"))):
                conn.rollback()
                return False
            state["current_action"] = action
            now = datetime.now(timezone.utc)
            cur.setinputsizes(v=oracledb.DB_TYPE_CLOB)
            cur.execute(f"UPDATE {self.t('PAYLOOM_API_INVESTIGATIONS')} SET state_json=:v,updated_at=:n WHERE investigation_id=:i", {"v":json.dumps(state), "n":now, "i":investigation_id})
            cur.setinputsizes(v=oracledb.DB_TYPE_CLOB)
            cur.execute(f"UPDATE {self.t('PAYLOOM_API_TURNS')} SET state_json=:v,updated_at=:n WHERE investigation_id=:i AND thread_id=:t", {"v":json.dumps(state), "n":now, "i":investigation_id, "t":row["thread_id"]})
            conn.commit()
            return True

    def case_statuses(self, investigation_ids):
        binds = {f"id{i}": value for i,value in enumerate(investigation_ids)}
        if not binds:
            return {}
        placeholders = ",".join(":"+key for key in binds)
        with self.pool.acquire() as conn, conn.cursor() as cur:
            cur.execute(f"""SELECT i.investigation_id, i.dataset_id, i.status,
                   SYS_EXTRACT_UTC(i.created_at),
                   (SELECT MIN(SYS_EXTRACT_UTC(e.created_at)) FROM {self.t('PAYLOOM_API_EVENTS')} e
                    WHERE e.investigation_id=i.investigation_id AND e.event_type='stage'
                      AND JSON_VALUE(e.data_json,'$.cited_finding')='true'),
                   (SELECT MIN(SYS_EXTRACT_UTC(a.created_at)) FROM {self.t('PAYLOOM_API_AUDIT')} a
                    WHERE a.investigation_id=i.investigation_id AND a.action IN ('remediation_review','report_review'))
                FROM {self.t('PAYLOOM_API_INVESTIGATIONS')} i
                WHERE i.investigation_id IN ({placeholders})""", binds)
            return {
                case_id: (dataset, status, *(t.replace(tzinfo=timezone.utc).isoformat() if t else None for t in times))
                for case_id, dataset, status, *times in cur
            }

    def list(self, limit=50):
        with self.pool.acquire() as conn, conn.cursor() as cur:
            cur.execute(f"SELECT investigation_id,dataset_id,thread_id,status,revision,request_json,state_json,pending_json,progress_json,error_code,created_at,updated_at FROM {self.t('PAYLOOM_API_INVESTIGATIONS')} ORDER BY created_at DESC FETCH FIRST :n ROWS ONLY", {"n": limit})
            return [self._record(row) for row in cur.fetchall()]

    def turns(self, investigation_id, turn_id=None):
        with self.pool.acquire() as conn, conn.cursor() as cur:
            clause = " AND turn_id=:turn_id" if turn_id is not None else ""
            binds = {"i": investigation_id}
            if turn_id is not None:
                binds["turn_id"] = turn_id
            import oracledb
            def inline_lobs(cursor, metadata):
                if metadata.type_code == oracledb.DB_TYPE_CLOB:
                    return cursor.var(oracledb.DB_TYPE_LONG, arraysize=cursor.arraysize)
            cur.outputtypehandler = inline_lobs
            cur.execute(f"SELECT turn_id,sequence_no,status,request_json,state_json,created_at,updated_at FROM {self.t('PAYLOOM_API_TURNS')} WHERE investigation_id=:i{clause} ORDER BY sequence_no", binds)
            return [{"turn_id": r[0], "sequence": int(r[1]), "status": r[2],
                     "request": json.loads(self._read(r[3])), "state": json.loads(self._read(r[4])) if r[4] else {},
                     "created_at": r[5].isoformat(), "updated_at": r[6].isoformat()} for r in cur.fetchall()]

    def create_turn(self, *, investigation_id, request_payload, principal, idem_key, body_hash):
        """Append a turn and switch the active thread under the investigation lock."""
        import oracledb
        now = datetime.now(timezone.utc)
        route = investigation_id + ':turn'
        with self.pool.acquire() as conn:
            try:
                with conn.cursor() as cur:
                    record = self._fetch_record(cur, investigation_id, lock=True)
                    if not record:
                        raise StoreError("NOT_FOUND", "Investigation not found")
                    cur.execute(f"SELECT body_hash,response_json FROM {self.t('PAYLOOM_API_IDEMPOTENCY')} WHERE principal_id=:p AND route_key=:r AND idem_key=:k", {"p": principal, "r": route, "k": idem_key})
                    found = cur.fetchone()
                    if found:
                        if found[0] != body_hash:
                            raise StoreError("IDEMPOTENCY_CONFLICT", "Idempotency key was used with a different request")
                        return json.loads(self._read(found[1])) | {"_replay": True}
                    if record["status"] != "completed":
                        raise StoreError("INVALID_STATE", "Finish the current turn before asking a follow-up")
                    cur.execute(f"SELECT NVL(MAX(sequence_no),0)+1 FROM {self.t('PAYLOOM_API_TURNS')} WHERE investigation_id=:i", {"i": investigation_id})
                    sequence = int(cur.fetchone()[0])
                    turn_id, thread_id = str(uuid4()), str(uuid4())
                    revision = int(record["revision"]) + 1
                    result = {"investigation_id": investigation_id, "turn_id": turn_id, "sequence": sequence, "status": "queued", "revision": revision}
                    cur.setinputsizes(r=oracledb.DB_TYPE_CLOB)
                    cur.execute(f"INSERT INTO {self.t('PAYLOOM_API_TURNS')} (turn_id,investigation_id,sequence_no,thread_id,status,request_json,created_at,updated_at) VALUES (:t,:i,:s,:h,'queued',:r,:n,:n)", {"t": turn_id, "i": investigation_id, "s": sequence, "h": thread_id, "r": json.dumps(request_payload), "n": now})
                    cur.setinputsizes(r=oracledb.DB_TYPE_CLOB)
                    cur.execute(f"UPDATE {self.t('PAYLOOM_API_INVESTIGATIONS')} SET thread_id=:t,status='queued',revision=:v,request_json=:r,state_json=NULL,pending_json=NULL,progress_json=NULL,error_code=NULL,updated_at=:n WHERE investigation_id=:i", {"t": thread_id, "v": revision, "r": json.dumps(request_payload), "n": now, "i": investigation_id})
                    cur.setinputsizes(v=oracledb.DB_TYPE_CLOB)
                    cur.execute(f"INSERT INTO {self.t('PAYLOOM_API_IDEMPOTENCY')} VALUES (:p,:r,:k,:h,:v,:n)", {"p": principal, "r": route, "k": idem_key, "h": body_hash, "v": json.dumps(result), "n": now})
                    cur.setinputsizes(d=oracledb.DB_TYPE_CLOB)
                    cur.execute(f"INSERT INTO {self.t('PAYLOOM_API_AUDIT')} VALUES (:a,:i,:p,'turn_created',:d,:n)", {"a": str(uuid4()), "i": investigation_id, "p": principal, "d": json.dumps({"turn_id": turn_id, "sequence": sequence}), "n": now})
                conn.commit()
                return result
            except Exception:
                conn.rollback()
                raise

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
            cur.setinputsizes(v=oracledb.DB_TYPE_CLOB)
            cur.execute(f"UPDATE {self.t('PAYLOOM_API_TURNS')} SET status=:s,state_json=COALESCE(:v,state_json),updated_at=:n WHERE investigation_id=:i AND thread_id=(SELECT thread_id FROM {self.t('PAYLOOM_API_INVESTIGATIONS')} WHERE investigation_id=:i)", {"s": status, "v": json.dumps(state) if state is not None else None, "n": now, "i": investigation_id})
            conn.commit()

    def set_progress(self, investigation_id, progress):
        with self.pool.acquire() as conn, conn.cursor() as cur:
            import oracledb
            cur.setinputsizes(p=oracledb.DB_TYPE_CLOB)
            cur.execute(f"UPDATE {self.t('PAYLOOM_API_INVESTIGATIONS')} SET progress_json=:p,updated_at=:n WHERE investigation_id=:i", {"p": json.dumps(progress), "n": datetime.now(timezone.utc), "i": investigation_id})
            conn.commit()

    def publish_progress(self, investigation_id, progress):
        """Commit a progress snapshot and its ordered event together."""
        import oracledb
        now = datetime.now(timezone.utc)
        with self.pool.acquire() as conn, conn.cursor() as cur:
            cur.execute(f"SELECT status,revision FROM {self.t('PAYLOOM_API_INVESTIGATIONS')} WHERE investigation_id=:i FOR UPDATE", {"i": investigation_id})
            row = cur.fetchone()
            if not row or row[0] != 'investigating':
                return
            progress = {**progress, "revision":int(row[1])}
            cur.setinputsizes(p=oracledb.DB_TYPE_CLOB)
            cur.execute(f"UPDATE {self.t('PAYLOOM_API_INVESTIGATIONS')} SET progress_json=:p,updated_at=:n WHERE investigation_id=:i", {"p":json.dumps(progress), "n":now, "i":investigation_id})
            cur.execute(f"SELECT NVL(MAX(event_id),0)+1 FROM {self.t('PAYLOOM_API_EVENTS')} WHERE investigation_id=:i", {"i":investigation_id})
            event_id = int(cur.fetchone()[0])
            cur.setinputsizes(d=oracledb.DB_TYPE_CLOB)
            cur.execute(f"INSERT INTO {self.t('PAYLOOM_API_EVENTS')} VALUES (:i,:e,'stage',:d,:n)", {"i":investigation_id, "e":event_id, "d":json.dumps(progress), "n":now})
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
                    expected_status = {"clarification":"awaiting_clarification", "remediation_review":"awaiting_remediation_review", "runbook_gap":"awaiting_solution", "report_review":"awaiting_report_review", "confirm_report_edit":"awaiting_edit_confirmation", "runbook_publication":"awaiting_runbook_approval", "followup_consent":"awaiting_followup_consent"}.get(route)
                    if record["status"] != expected_status:
                        raise StoreError("INVALID_STATE", "Investigation is not waiting for this action")
                    state = json.loads(record["state"]) if isinstance(record.get("state"), str) else record.get("state") or {}
                    validate_action_target(route, answer, state)
                    revision = int(record["revision"]) + 1
                    result = {"investigation_id": investigation_id, "status": "queued", "revision": revision}
                    cur.setinputsizes(pending=oracledb.DB_TYPE_CLOB)
                    action = state.get("current_action") or {}
                    pending = {"action_id": str(uuid4()), "route": route, "answer": answer,
                               "revision": expected_revision, "checkpoint_id": action.get("checkpoint_id"),
                               "interrupt_id": action.get("interrupt_id")}
                    if "resume_marker" in action:
                        pending["resume_marker"] = action["resume_marker"]
                    cur.execute(f"UPDATE {self.t('PAYLOOM_API_INVESTIGATIONS')} SET status='queued',revision=:v,pending_json=:pending,updated_at=:n WHERE investigation_id=:i", {"v": revision, "pending": json.dumps(pending), "n": now, "i": investigation_id})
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
        """Publish graph state, clear the decision and emit status atomically."""
        import oracledb
        with self.pool.acquire() as conn, conn.cursor() as cur:
            cur.setinputsizes(v=oracledb.DB_TYPE_CLOB)
            cur.execute(f"UPDATE {self.t('PAYLOOM_API_INVESTIGATIONS')} SET status=:s,state_json=:v,pending_json=NULL,progress_json=NULL,error_code=NULL,updated_at=:n WHERE investigation_id=:i", {"s": status, "v": json.dumps(state), "n": datetime.now(timezone.utc), "i": investigation_id})
            cur.setinputsizes(v=oracledb.DB_TYPE_CLOB)
            cur.execute(f"UPDATE {self.t('PAYLOOM_API_TURNS')} SET status=:s,state_json=:v,updated_at=:n WHERE investigation_id=:i AND thread_id=(SELECT thread_id FROM {self.t('PAYLOOM_API_INVESTIGATIONS')} WHERE investigation_id=:i)", {"s": status, "v": json.dumps(state), "n": datetime.now(timezone.utc), "i": investigation_id})
            cur.execute(f"SELECT NVL(MAX(event_id),0)+1 FROM {self.t('PAYLOOM_API_EVENTS')} WHERE investigation_id=:i", {"i": investigation_id})
            event_id = int(cur.fetchone()[0])
            cur.setinputsizes(d=oracledb.DB_TYPE_CLOB)
            cur.execute(f"INSERT INTO {self.t('PAYLOOM_API_EVENTS')} VALUES (:i,:e,'status',:d,:n)", {"i": investigation_id, "e": event_id, "d": json.dumps({"status": status, "message": status.replace('_', ' ').capitalize()}), "n": datetime.now(timezone.utc)})
            conn.commit()

    def events_after(self, investigation_id, event_id):
        with self.pool.acquire() as conn, conn.cursor() as cur:
            cur.execute(f"SELECT event_id,event_type,data_json,created_at FROM {self.t('PAYLOOM_API_EVENTS')} WHERE investigation_id=:i AND event_id>:e ORDER BY event_id FETCH FIRST 100 ROWS ONLY", {"i": investigation_id, "e": event_id})
            return [{"id": int(r[0]), "type": r[1], "data": json.loads(self._read(r[2])), "created_at": r[3].isoformat()} for r in cur.fetchall()]

    @staticmethod
    def digest(payload):
        return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
