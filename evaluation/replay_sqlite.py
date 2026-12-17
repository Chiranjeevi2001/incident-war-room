"""Durable investigation metadata for a single-user, loopback graph API."""

from contextlib import closing, contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
from uuid import uuid4

from API.store import StoreError, validate_action_target


WAITING_FOR = {
    "followup_consent": "awaiting_followup_consent",
    "clarification": "awaiting_clarification",
    "remediation_review": "awaiting_remediation_review",
    "runbook_gap": "awaiting_solution",
    "report_review": "awaiting_report_review",
    "confirm_report_edit": "awaiting_edit_confirmation",
    "runbook_publication": "awaiting_runbook_approval",
}


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


class SQLiteStore:
    def __init__(self, path: Path | str):
        self.path = Path(path)

    def initialize(self):
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.close(os.open(self.path, os.O_CREAT | os.O_WRONLY, 0o600))
        with self._connection() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS investigations (
                    id TEXT PRIMARY KEY, dataset_id TEXT NOT NULL, thread_id TEXT NOT NULL,
                    status TEXT NOT NULL, revision INTEGER NOT NULL, request TEXT NOT NULL,
                    state TEXT, pending TEXT, progress TEXT, error_code TEXT,
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS turns (
                    turn_id TEXT PRIMARY KEY, investigation_id TEXT NOT NULL REFERENCES investigations(id),
                    sequence INTEGER NOT NULL, thread_id TEXT NOT NULL, status TEXT NOT NULL,
                    request TEXT NOT NULL, state TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                    UNIQUE (investigation_id, sequence), UNIQUE (investigation_id, thread_id)
                );
                INSERT INTO turns (turn_id,investigation_id,sequence,thread_id,status,request,state,created_at,updated_at)
                SELECT id,id,1,thread_id,status,request,state,created_at,updated_at FROM investigations i
                WHERE NOT EXISTS (SELECT 1 FROM turns t WHERE t.investigation_id=i.id);
                CREATE TABLE IF NOT EXISTS events (
                    investigation_id TEXT NOT NULL REFERENCES investigations(id),
                    id INTEGER NOT NULL, type TEXT NOT NULL, data TEXT NOT NULL,
                    created_at TEXT NOT NULL, PRIMARY KEY (investigation_id, id)
                );
                CREATE TABLE IF NOT EXISTS idempotency (
                    principal TEXT NOT NULL, route TEXT NOT NULL, key TEXT NOT NULL,
                    body_hash TEXT NOT NULL, response TEXT NOT NULL,
                    PRIMARY KEY (principal, route, key)
                );
                CREATE TABLE IF NOT EXISTS audit (
                    id INTEGER PRIMARY KEY, investigation_id TEXT NOT NULL REFERENCES investigations(id),
                    principal TEXT NOT NULL, action TEXT NOT NULL, details TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
            """)

    @contextmanager
    def _connection(self, *, write=False):
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            with db:
                if write:
                    # Take the write lock before testing a replay or assigning an event ID.
                    db.execute("BEGIN IMMEDIATE")
                yield db

    @staticmethod
    def _record(row):
        if row is None:
            return None
        result = dict(row)
        for key in ("created_at", "updated_at"):
            result[key] = datetime.fromisoformat(result[key])
        return result

    @staticmethod
    def _replay(db, principal, route, key, body_hash):
        row = db.execute(
            "SELECT body_hash,response FROM idempotency WHERE principal=? AND route=? AND key=?",
            (principal, route, key),
        ).fetchone()
        if row is None:
            return None
        if row["body_hash"] != body_hash:
            raise StoreError("IDEMPOTENCY_CONFLICT", "Idempotency key was used with a different request")
        return json.loads(row["response"]) | {"_replay": True}

    @staticmethod
    def _remember(db, principal, route, key, body_hash, response):
        db.execute("INSERT INTO idempotency (principal,route,key,body_hash,response) VALUES (?,?,?,?,?)",
                   (principal, route, key, body_hash, json.dumps(response)))

    def lookup_idempotent(self, principal, route, key, body_hash):
        with self._connection() as db:
            replay = self._replay(db, principal, route, key, body_hash)
            if replay is not None:
                replay.pop("_replay")
            return replay

    def create(self, *, investigation_id, dataset_id, thread_id, request_payload, principal, idem_key, body_hash):
        with self._connection(write=True) as db:
            replay = self._replay(db, principal, "create", idem_key, body_hash)
            if replay is not None:
                return replay
            now = utc_now()
            db.execute("""INSERT INTO investigations (id,dataset_id,thread_id,status,revision,request,created_at,updated_at)
                          VALUES (?,?,?,'queued',1,?,?,?)""",
                       (investigation_id, dataset_id, thread_id, json.dumps(request_payload), now, now))
            db.execute("""INSERT INTO turns (turn_id,investigation_id,sequence,thread_id,status,request,created_at,updated_at)
                          VALUES (?,?,1,?,'queued',?,?,?)""",
                       (investigation_id, investigation_id, thread_id, json.dumps(request_payload), now, now))
            result = {"investigation_id": investigation_id, "dataset_id": dataset_id,
                      "status": "queued", "revision": 1, "created_at": now}
            self._remember(db, principal, "create", idem_key, body_hash, result)
            db.execute("""INSERT INTO audit (investigation_id,principal,action,details,created_at)
                          VALUES (?,?,'investigation_created','{}',?)""", (investigation_id, principal, now))
            return result

    def get(self, investigation_id):
        with self._connection() as db:
            return self._record(db.execute("SELECT * FROM investigations WHERE id=?", (investigation_id,)).fetchone())

    def case_statuses(self, ids):
        if not ids:
            return {}
        with self._connection() as db:
            binds = ','.join('?' for _ in ids)
            records = db.execute(f'''SELECT i.id,i.dataset_id,i.status,i.created_at,
                (SELECT MIN(e.created_at) FROM events e WHERE e.investigation_id=i.id AND e.type='stage'
                    AND json_extract(e.data,'$.cited_finding')=1),
                (SELECT MIN(a.created_at) FROM audit a WHERE a.investigation_id=i.id
                    AND a.action IN ('remediation_review','report_review'))
                FROM investigations i WHERE i.id IN ({binds})''', tuple(ids))
            return {row[0]:tuple(row[1:]) for row in records}

    def list(self, limit=50):
        with self._connection() as db:
            return [self._record(row) for row in db.execute(
                "SELECT * FROM investigations ORDER BY created_at DESC, id DESC LIMIT ?", (limit,))]

    def turns(self, investigation_id, turn_id=None):
        with self._connection() as db:
            rows = db.execute("""SELECT turn_id,sequence,status,request,state,created_at,updated_at FROM turns
                                 WHERE investigation_id=? AND (? IS NULL OR turn_id=?) ORDER BY sequence""",
                              (investigation_id, turn_id, turn_id))
            return [dict(row) | {"request": json.loads(row["request"]), "state": json.loads(row["state"] or "{}")}
                    for row in rows]

    def create_turn(self, *, investigation_id, request_payload, principal, idem_key, body_hash):
        route = investigation_id + ":turn"
        with self._connection(write=True) as db:
            row = db.execute("SELECT status, revision FROM investigations WHERE id=?", (investigation_id,)).fetchone()
            if row is None:
                raise StoreError("NOT_FOUND", "Investigation not found")
            replay = self._replay(db, principal, route, idem_key, body_hash)
            if replay is not None:
                return replay
            if row["status"] != "completed":
                raise StoreError("INVALID_STATE", "Finish the current turn before asking a follow-up")
            sequence = db.execute("SELECT MAX(sequence)+1 FROM turns WHERE investigation_id=?", (investigation_id,)).fetchone()[0]
            turn_id, thread_id = str(uuid4()), str(uuid4())
            revision = row["revision"] + 1
            now, request = utc_now(), json.dumps(request_payload)
            db.execute("""INSERT INTO turns (turn_id,investigation_id,sequence,thread_id,status,request,created_at,updated_at)
                          VALUES (?,?,?,?,'queued',?,?,?)""",
                       (turn_id, investigation_id, sequence, thread_id, request, now, now))
            db.execute("""UPDATE investigations SET thread_id=?,status='queued',revision=?,request=?,state=NULL,
                          pending=NULL,progress=NULL,error_code=NULL,updated_at=? WHERE id=?""",
                       (thread_id, revision, request, now, investigation_id))
            result = {"investigation_id": investigation_id, "turn_id": turn_id, "sequence": sequence,
                      "status": "queued", "revision": revision}
            self._remember(db, principal, route, idem_key, body_hash, result)
            db.execute("""INSERT INTO audit (investigation_id,principal,action,details,created_at)
                          VALUES (?,?,'turn_created',?,?)""",
                       (investigation_id, principal, json.dumps({"turn_id": turn_id, "sequence": sequence}), now))
            return result

    @staticmethod
    def _update_turn(db, investigation_id, status, state, now):
        db.execute("""UPDATE turns SET status=?,state=COALESCE(?,state),updated_at=?
                      WHERE investigation_id=? AND thread_id=(SELECT thread_id FROM investigations WHERE id=?)""",
                   (status, state, now, investigation_id, investigation_id))

    def restore_action(self, investigation_id, revision, status, action):
        with self._connection(write=True) as db:
            row = db.execute("SELECT state FROM investigations WHERE id=? AND revision=? AND status=?",
                             (investigation_id, revision, status)).fetchone()
            if row is None:
                return False
            state = json.loads(row["state"] or "{}")
            current = state.get("current_action") or {}
            if ((current.get("checkpoint_id") and current.get("interrupt_id") and "resume_marker" in current)
                    or (current.get("type") and current["type"] != action.get("type"))):
                return False
            packed, now = json.dumps(state | {"current_action": action}), utc_now()
            db.execute("UPDATE investigations SET state=?,updated_at=? WHERE id=?", (packed, now, investigation_id))
            self._update_turn(db, investigation_id, status, packed, now)
            return True

    def recoverable(self):
        with self._connection() as db:
            return [self._record(row) for row in db.execute(
                "SELECT * FROM investigations WHERE status IN ('queued','investigating') ORDER BY created_at,id")]

    def set_status(self, investigation_id, status, state=None, error_code=None):
        with self._connection(write=True) as db:
            packed, now = json.dumps(state) if state is not None else None, utc_now()
            db.execute("""UPDATE investigations SET status=?, state=COALESCE(?,state), error_code=?, updated_at=?
                          WHERE id=?""", (status, packed, error_code, now, investigation_id))
            self._update_turn(db, investigation_id, status, packed, now)

    def set_progress(self, investigation_id, progress):
        with self._connection(write=True) as db:
            db.execute("UPDATE investigations SET progress=?,updated_at=? WHERE id=?",
                       (json.dumps(progress), utc_now(), investigation_id))

    def publish_progress(self, investigation_id, progress):
        with self._connection(write=True) as db:
            row = db.execute("SELECT revision FROM investigations WHERE id=? AND status='investigating'", (investigation_id,)).fetchone()
            if row:
                value, now = {**progress, 'revision': row['revision']}, utc_now()
                db.execute("UPDATE investigations SET progress=?,updated_at=? WHERE id=?", (json.dumps(value), now, investigation_id))
                self._append_event(db, investigation_id, 'stage', value, now)

    def queue_action(self, *, investigation_id, expected_revision, route, answer, principal, idem_key, body_hash):
        key_route = investigation_id + ":" + route
        with self._connection(write=True) as db:
            replay = self._replay(db, principal, key_route, idem_key, body_hash)
            if replay is not None:
                return replay
            row = db.execute("SELECT status,revision,state FROM investigations WHERE id=?", (investigation_id,)).fetchone()
            if row is None:
                raise StoreError("NOT_FOUND", "Investigation not found")
            if row["revision"] != expected_revision:
                raise StoreError("REVISION_CONFLICT", "Investigation has changed; refresh before submitting")
            if row["status"] != WAITING_FOR.get(route):
                raise StoreError("INVALID_STATE", "Investigation is not waiting for this action")
            now = utc_now()
            revision = expected_revision + 1
            state = json.loads(row["state"] or "{}")
            validate_action_target(route, answer, state)
            action = state.get("current_action") or {}
            decision = {"action_id": str(uuid4()), "revision": expected_revision, "route": route, "answer": answer,
                        "checkpoint_id": action.get("checkpoint_id"), "interrupt_id": action.get("interrupt_id")}
            if "resume_marker" in action:
                decision["resume_marker"] = action["resume_marker"]
            pending = json.dumps(decision)
            db.execute("UPDATE investigations SET status='queued',revision=?,pending=?,updated_at=? WHERE id=?",
                       (revision, pending, now, investigation_id))
            result = {"investigation_id": investigation_id, "status": "queued", "revision": revision}
            self._remember(db, principal, key_route, idem_key, body_hash, result)
            db.execute("INSERT INTO audit (investigation_id,principal,action,details,created_at) VALUES (?,?,?,?,?)",
                       (investigation_id, principal, route, json.dumps(answer), now))
            return result

    def clear_pending(self, investigation_id):
        with self._connection(write=True) as db:
            db.execute("UPDATE investigations SET pending=NULL,updated_at=? WHERE id=?", (utc_now(), investigation_id))

    def finish_action(self, investigation_id, status, state):
        with self._connection(write=True) as db:
            packed, now = json.dumps(state), utc_now()
            db.execute("UPDATE investigations SET status=?,state=?,pending=NULL,error_code=NULL,updated_at=? WHERE id=?",
                       (status, packed, now, investigation_id))
            self._update_turn(db, investigation_id, status, packed, now)
            self._append_event(db, investigation_id, "status", {"status": status, "message": status.replace("_", " ").capitalize()}, now)

    def append_event(self, investigation_id, event_type, payload):
        with self._connection(write=True) as db:
            return self._append_event(db, investigation_id, event_type, payload, utc_now())

    @staticmethod
    def _append_event(db, investigation_id, event_type, payload, now):
        next_id = db.execute("SELECT COALESCE(MAX(id),0)+1 FROM events WHERE investigation_id=?",
                             (investigation_id,)).fetchone()[0]
        db.execute("INSERT INTO events (investigation_id,id,type,data,created_at) VALUES (?,?,?,?,?)",
                   (investigation_id, next_id, event_type, json.dumps(payload), now))
        return next_id

    def events_after(self, investigation_id, event_id):
        with self._connection() as db:
            rows = db.execute("""SELECT id,type,data,created_at FROM events WHERE investigation_id=? AND id>?
                                 ORDER BY id LIMIT 100""", (investigation_id, event_id))
            return [dict(row) | {"data": json.loads(row["data"])} for row in rows]
