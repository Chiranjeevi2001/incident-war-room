"""Local session transcripts, scoped navigation and immutable report versions."""
from __future__ import annotations

from collections import OrderedDict
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
from threading import Lock
from time import monotonic
from uuid import uuid4

from fastapi import HTTPException


ROOM = "INC-001"


def now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class Chats:
    def __init__(self, folder):
        self.path = Path(folder) / "sessions.sqlite3"
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._pages = OrderedDict()
        self._pages_lock = Lock()

    @contextmanager
    def db(self):
        with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            yield db

    def initialize(self):
        with self.db() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("BEGIN IMMEDIATE")
            db.execute("""CREATE TABLE IF NOT EXISTS sessions(
                id TEXT PRIMARY KEY, owner TEXT NOT NULL, dataset TEXT NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS turns(
                id TEXT PRIMARY KEY, session_id TEXT NOT NULL REFERENCES sessions(id),
                request_key TEXT NOT NULL, fingerprint TEXT NOT NULL, state TEXT NOT NULL,
                payload TEXT NOT NULL, UNIQUE(session_id,request_key))""")
            db.execute("""CREATE TABLE IF NOT EXISTS history_revision(
                singleton INTEGER PRIMARY KEY CHECK(singleton=1), revision INTEGER NOT NULL)""")
            db.execute("INSERT OR IGNORE INTO history_revision VALUES (1,0)")
            db.execute("""CREATE TABLE IF NOT EXISTS session_reports(
                session_id TEXT NOT NULL REFERENCES sessions(id), version INTEGER NOT NULL,
                source_turn_id TEXT NOT NULL UNIQUE REFERENCES turns(id), created_at TEXT,
                PRIMARY KEY(session_id,version))""")
            db.execute("""CREATE TABLE IF NOT EXISTS session_focus(
                session_id TEXT PRIMARY KEY REFERENCES sessions(id), turn_id TEXT NOT NULL REFERENCES turns(id),
                event_id TEXT NOT NULL, trace_id TEXT NOT NULL)""")
            if "position" not in {r["name"] for r in db.execute("PRAGMA table_info(turns)")}:
                self._migrate_history(db)
            db.execute("""CREATE INDEX IF NOT EXISTS scoped_sessions
                ON sessions(owner,dataset,room_id,updated_at DESC,id DESC)""")
            # Existing queued/running jobs cannot outlive the process that owned the worker pool.
            interrupted = db.execute("SELECT id,payload,session_id FROM turns WHERE state IN ('queued','running')").fetchall()
            for row in interrupted:
                item = json.loads(row["payload"])
                stamp = now()
                item.update(status="failed", finished_at=stamp, error="The local server restarted. Submit again to retry.")
                db.execute("UPDATE turns SET state='failed',payload=? WHERE id=?", (json.dumps(item),row["id"]))
                db.execute("UPDATE sessions SET updated_at=? WHERE id=?", (stamp,row["session_id"]))
            if interrupted:
                self._invalidate_pages(db)

    @staticmethod
    def _migrate_history(db):
        # The old transcript ordered turns by rowid. Persist that order before using report cutoffs.
        db.execute("ALTER TABLE turns ADD COLUMN position INTEGER")
        db.execute("ALTER TABLE sessions ADD COLUMN room_id TEXT NOT NULL DEFAULT 'INC-001'")
        db.execute("ALTER TABLE sessions ADD COLUMN title TEXT NOT NULL DEFAULT ''")
        db.execute("ALTER TABLE sessions ADD COLUMN updated_at TEXT")
        db.execute("ALTER TABLE sessions ADD COLUMN turn_count INTEGER NOT NULL DEFAULT 0")
        db.execute("""WITH numbered AS MATERIALIZED (
                SELECT id, ROW_NUMBER() OVER(PARTITION BY session_id ORDER BY rowid) AS seq FROM turns
            ) UPDATE turns SET position=(SELECT seq FROM numbered WHERE numbered.id=turns.id)""")
        db.execute("CREATE UNIQUE INDEX session_turn_position ON turns(session_id,position)")
        db.execute("""UPDATE sessions SET
            title=COALESCE((SELECT substr(json_extract(payload,'$.question'),1,100) FROM turns
                WHERE session_id=sessions.id AND position=1),''),
            turn_count=(SELECT COUNT(*) FROM turns WHERE session_id=sessions.id),
            updated_at=(SELECT COALESCE(json_extract(payload,'$.finished_at'),json_extract(payload,'$.activity[#-1].at'),
                json_extract(payload,'$.created_at')) FROM turns WHERE session_id=sessions.id
                ORDER BY position DESC LIMIT 1)""")
        # Legacy jobs did not record an exact finish timestamp. Keep only timestamps actually recorded.
        db.execute("""INSERT INTO session_reports(session_id,version,source_turn_id,created_at)
            SELECT session_id, ROW_NUMBER() OVER(PARTITION BY session_id ORDER BY position), id,
                COALESCE(json_extract(payload,'$.finished_at'),json_extract(payload,'$.activity[#-1].at'),
                         json_extract(payload,'$.created_at'))
            FROM turns WHERE state='completed' AND json_array_length(payload,'$.timeline')>0""")

    @staticmethod
    def _invalidate_pages(db):
        db.execute("UPDATE history_revision SET revision=revision+1 WHERE singleton=1")

    @staticmethod
    def authorize(db, sid, owner, dataset):
        row = db.execute("SELECT turn_count FROM sessions WHERE id=? AND owner=? AND dataset=? AND room_id=?",
                         (sid, owner, dataset, ROOM)).fetchone()
        if row is None:
            raise HTTPException(404, "Session unavailable.")
        return row

    def pinned(self, sid, owner, allowed):
        with self.db() as db:
            row = db.execute("SELECT dataset FROM sessions WHERE id=? AND owner=? AND room_id=?",
                             (sid, owner, ROOM)).fetchone()
            if not row or row["dataset"] not in allowed:
                raise HTTPException(404, "Session unavailable.")
            return row["dataset"]

    def decide(self, sid, owner, dataset, tid, action, selected, confirmation):
        """Append a decision and a new report version. Original answers stay immutable."""
        from Application.incident_signals import applicable

        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            session = self.authorize(db, sid, owner, dataset)
            source = db.execute("SELECT payload,position FROM turns WHERE session_id=? AND id=? AND state='completed'",
                                (sid, tid)).fetchone()
            proposal = json.loads(source["payload"]).get("proposal") if source else None
            if not proposal:
                raise HTTPException(404, "No recommendation on this answer.")
            key = "decision:" + tid
            old = db.execute("SELECT payload FROM turns WHERE session_id=? AND request_key=?", (sid, key)).fetchone()
            if old:
                saved = json.loads(old["payload"])
                if saved.get("review") == dict(turn_id=tid, action=action, runbook_id=selected):
                    return saved
                raise HTTPException(409, "A decision has already been recorded.")
            if db.execute("""SELECT 1 FROM turns WHERE session_id=? AND position>? AND
                    (state IN ('queued','running') OR json_array_length(payload,'$.hypotheses')>0)""",
                    (sid, source["position"])).fetchone():
                raise HTTPException(409, "Review the latest investigation before deciding.")
            items = {r["id"]: r for r in applicable(proposal["service"]) if r in proposal["options"]}
            item = items.get(selected)
            if not item or (action == "swap") == (selected == proposal["id"]):
                raise HTTPException(422, "Choose an applicable runbook for this action.")
            if action != "reject" and item["risk"] == "high" and confirmation != selected:
                raise HTTPException(422, "Type the exact high-risk runbook ID to confirm.")
            verb = {"approve": "Approved", "reject": "Rejected", "swap": "Approved alternative"}[action]
            decision = f"{verb} {selected} · {item['title']} ({item['risk']} risk) for {proposal['service']}."
            if action == "swap":
                decision += f" Replaces {proposal['id']}."
            decision += " No action was executed."
            stamp = now()
            position = session["turn_count"] + 1
            turn = dict(id=str(uuid4()), question="Runbook review", answer=decision, status="completed",
                        model_label=None, model_ms=None, elapsed_ms=None, error=None, timeline=[], activity=[],
                        review=dict(turn_id=tid, action=action, runbook_id=selected), remediation_decision=decision,
                        created_at=stamp, finished_at=stamp)
            db.execute("""INSERT INTO turns(id,session_id,request_key,fingerprint,state,payload,position)
                        VALUES (?,?,?,?,'completed',?,?)""", (turn["id"],sid,key,key,json.dumps(turn),position))
            db.execute("UPDATE sessions SET turn_count=?,updated_at=? WHERE id=?", (position,stamp,sid))
            db.execute("""INSERT INTO session_reports(session_id,version,source_turn_id,created_at)
                        SELECT ?,COALESCE(MAX(version),0)+1,?,? FROM session_reports WHERE session_id=?""",
                       (sid,turn["id"],stamp,sid))
            self._invalidate_pages(db)
            return turn

    def create(self, owner, dataset):
        sid = str(uuid4())
        with self.db() as db:
            db.execute("INSERT INTO sessions(id,owner,dataset,room_id,updated_at) VALUES (?,?,?,?,?)",
                       (sid, owner, dataset, ROOM, now()))
            self._invalidate_pages(db)
        return {"id": sid, "room_id": ROOM}

    def list_sessions(self, owner, dataset, offset, limit):
        with self.db() as db:
            # Page and revision are read from the same snapshot, including during concurrent writes.
            db.execute("BEGIN")
            revision = db.execute("SELECT revision FROM history_revision WHERE singleton=1").fetchone()[0]
            key = (owner, dataset, ROOM, revision, offset, limit)
            with self._pages_lock:
                entry = self._pages.get(key)
                if entry and monotonic() < entry[0]:
                    self._pages.move_to_end(key)
                    return entry[1]
            rows = db.execute("""SELECT s.id,COALESCE(NULLIF(s.title,''),'New session') AS title,
                    s.updated_at,s.turn_count,COALESCE(t.state,'empty') AS status,
                    CASE WHEN json_array_length(t.payload,'$.timeline')>0 THEN 1 ELSE 0 END AS has_evidence,
                    (SELECT MAX(version) FROM session_reports WHERE session_id=s.id) AS latest_report_version
                FROM sessions s LEFT JOIN turns t ON t.session_id=s.id AND t.position=s.turn_count
                WHERE s.owner=? AND s.dataset IN (SELECT value FROM json_each(?)) AND s.room_id=?
                ORDER BY s.updated_at DESC,s.id DESC LIMIT ? OFFSET ?""",
                (owner,json.dumps(dataset if isinstance(dataset, tuple) else [dataset]),ROOM,limit+1,offset)).fetchall()
        sessions = [dict(row, has_evidence=bool(row["has_evidence"])) for row in rows[:limit]]
        page = {"sessions":sessions,"has_more":len(rows)>limit}
        with self._pages_lock:
            self._pages[key] = (monotonic()+30,page)
            self._pages.move_to_end(key)
            if len(self._pages)>64:
                self._pages.popitem(last=False)
        return page

    @staticmethod
    def _focus(db, sid):
        row = db.execute("SELECT turn_id,event_id,trace_id FROM session_focus WHERE session_id=?",(sid,)).fetchone()
        return dict(row) if row else None

    @staticmethod
    def _trace_source(db, sid, dataset, turn_id, event_id):
        row = db.execute("SELECT payload FROM turns WHERE id=? AND session_id=? AND state='completed'",
                         (turn_id, sid)).fetchone()
        turn = json.loads(row["payload"]) if row else {}
        event = next((e for e in turn.get("timeline", []) if e.get("event_id") == event_id), None)
        if (not event or event.get("dataset_id") != dataset.partition("/")[0]
                or not isinstance(event.get("trace_id"), str) or not event["trace_id"]):
            raise HTTPException(404, "That source trace is unavailable in this session.")
        return event["trace_id"], turn

    def trace_source(self, sid, owner, dataset, turn_id, event_id):
        with self.db() as db:
            self.authorize(db, sid, owner, dataset)
            return self._trace_source(db, sid, dataset, turn_id, event_id)

    def set_focus(self, sid, owner, dataset, turn_id=None, event_id=None):
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            self.authorize(db, sid, owner, dataset)
            if turn_id is None:
                db.execute("DELETE FROM session_focus WHERE session_id=?", (sid,))
                return {"focus":None}
            trace_id, _ = self._trace_source(db, sid, dataset, turn_id, event_id)
            db.execute("""INSERT INTO session_focus(session_id,turn_id,event_id,trace_id) VALUES (?,?,?,?)
                ON CONFLICT(session_id) DO UPDATE SET turn_id=excluded.turn_id,event_id=excluded.event_id,
                trace_id=excluded.trace_id""", (sid,turn_id,event_id,trace_id))
            return {"focus":{"turn_id":turn_id,"event_id":event_id,"trace_id":trace_id}}

    def session(self, sid, owner, dataset):
        with self.db() as db:
            self.authorize(db, sid, owner, dataset)
            rows = db.execute("SELECT payload FROM turns WHERE session_id=? ORDER BY position", (sid,))
            return {"id":sid,"room_id":ROOM,"focus":self._focus(db,sid),"turns":[json.loads(r[0]) for r in rows]}

    def report_versions(self, sid, owner, dataset):
        with self.db() as db:
            self.authorize(db, sid, owner, dataset)
            rows = db.execute("""SELECT version,created_at,source_turn_id FROM session_reports
                WHERE session_id=? ORDER BY version DESC""", (sid,))
            return {"versions":[dict(r) for r in rows]}

    def report(self, sid, owner, dataset, version):
        with self.db() as db:
            self.authorize(db, sid, owner, dataset)
            header = db.execute("""SELECT r.version,r.created_at,r.source_turn_id,t.position
                FROM session_reports r JOIN turns t ON t.id=r.source_turn_id AND t.session_id=r.session_id
                WHERE r.session_id=? AND r.version=?""", (sid,version)).fetchone()
            if header is None:
                raise HTTPException(404, "Report version unavailable.")
            rows = db.execute("SELECT payload FROM turns WHERE session_id=? AND position<=? ORDER BY position",
                              (sid,header["position"]))
            turns = [json.loads(row[0]) for row in rows]
            decision = next((t["remediation_decision"] for t in reversed(turns)
                             if isinstance(t.get("remediation_decision"),str) and t["remediation_decision"]),None)
            return {"version":header["version"],"created_at":header["created_at"],
                    "source_turn_id":header["source_turn_id"],"turns":turns,"decision":decision}

    def start(self, sid, owner, dataset, key, question, model, offered):
        fingerprint = hashlib.sha256(json.dumps([question,model]).encode()).hexdigest()
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            session = self.authorize(db, sid, owner, dataset)
            old = db.execute("SELECT fingerprint,payload FROM turns WHERE session_id=? AND request_key=?",
                             (sid,key)).fetchone()
            if old:
                if old["fingerprint"] != fingerprint:
                    raise HTTPException(409, "That submission key already belongs to another question.")
                return json.loads(old["payload"]), False
            if model not in offered:
                raise HTTPException(422, "Choose an available model profile.")
            if db.execute("SELECT 1 FROM turns WHERE session_id=? AND state IN ('queued','running')",(sid,)).fetchone():
                raise HTTPException(409, "The current question is still running.")
            position = session["turn_count"] + 1
            stamp = now()
            turn = dict(id=str(uuid4()), question=question, requested_model=model, status="queued", model_label=None,
                        created_at=stamp, activity=[], answer="", timeline=[], model_ms=None, elapsed_ms=None, error=None,
                        focus=self._focus(db, sid))
            db.execute("""INSERT INTO turns(id,session_id,request_key,fingerprint,state,payload,position)
                VALUES (?,?,?,?,?,?,?)""", (turn["id"],sid,key,fingerprint,"queued",json.dumps(turn),position))
            db.execute("""UPDATE sessions SET turn_count=?,updated_at=?,title=CASE WHEN turn_count=0 THEN ? ELSE title END
                WHERE id=?""", (position,stamp,question[:100],sid))
            self._invalidate_pages(db)
            return turn, True

    @staticmethod
    def _prior_rows(payload):
        turn = json.loads(payload)
        events = turn["timeline"]
        if turn.get("scope"):
            for event in events:
                event["_scope"] = turn["scope"]
        return events

    def last_investigation(self, tid):
        """Keep the last diagnosis available across shorter metric and trace replies."""
        with self.db() as db:
            row = db.execute("""SELECT prior.payload FROM turns current JOIN turns prior
                ON prior.session_id=current.session_id AND prior.position<current.position
                WHERE current.id=? AND prior.state='completed'
                    AND json_array_length(prior.payload,'$.hypotheses')>0
                ORDER BY prior.position DESC LIMIT 1""", (tid,)).fetchone()
        return self._prior_rows(row[0]) if row else []

    def previous_evidence(self, tid, *, use_focus=False):
        with self.db() as db:
            if use_focus:
                current = db.execute("SELECT session_id,payload FROM turns WHERE id=?", (tid,)).fetchone()
                focus = json.loads(current["payload"]).get("focus")
                if focus:
                    source = db.execute("SELECT payload FROM turns WHERE session_id=? AND id=? AND state='completed'",
                                        (current["session_id"],focus["turn_id"])).fetchone()
                    events = self._prior_rows(source["payload"]) if source else []
                    return [e for e in events if e.get("event_id")==focus["event_id"] and e.get("trace_id")==focus["trace_id"]]
            row = db.execute("""SELECT prior.payload FROM turns current JOIN turns prior
                ON prior.session_id=current.session_id AND prior.position<current.position
                WHERE current.id=? AND prior.state='completed' AND json_array_length(prior.payload,'$.timeline')>0
                ORDER BY prior.position DESC LIMIT 1""", (tid,)).fetchone()
        return self._prior_rows(row[0]) if row else []

    def update(self, tid, *, step=None, **values):
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT session_id,state,payload FROM turns WHERE id=?", (tid,)).fetchone()
            if row["state"] in {"completed","failed"}:
                # Report versions reference terminal turns, so worker retries must leave them intact.
                return
            turn = json.loads(row["payload"])
            stamp = now()
            if step:
                turn["activity"].append(dict(name=step[0], detail=step[1], at=stamp))
            turn.update(values)
            if turn["status"] in {"completed","failed"}:
                turn["finished_at"] = stamp
            db.execute("UPDATE turns SET state=?,payload=? WHERE id=?", (turn["status"],json.dumps(turn),tid))
            if turn["status"]=="completed" and turn["timeline"]:
                db.execute("""INSERT INTO session_reports(session_id,version,source_turn_id,created_at)
                    SELECT ?,COALESCE(MAX(version),0)+1,?,? FROM session_reports WHERE session_id=?""",
                    (row["session_id"],tid,stamp,row["session_id"]))
            if row["state"]!=turn["status"] or "timeline" in values:
                db.execute("UPDATE sessions SET updated_at=? WHERE id=?", (stamp,row["session_id"]))
                self._invalidate_pages(db)
