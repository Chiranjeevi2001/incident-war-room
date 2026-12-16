"""Serve the local INC-001 investigation workspace on loopback."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, closing, contextmanager
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import secrets
import sqlite3
from time import monotonic
from typing import Annotated
from uuid import uuid4

from fastapi import Cookie, FastAPI, Header, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

from Application.investigation_evidence import evidence_source
from Integrations import chat_models
from syntheticDataGenerator.payloom.json_logs import _redact_text

ROOM = "INC-001"
ROOT = Path(__file__).resolve().parents[1]
COOKIE = "payloom_local_owner"
logger = logging.getLogger(__name__)
SENSITIVE_QUESTION = re.compile(
    r"\b(?:api[ _-]?keys?|passwords?|passphrases?|credentials?|(?:bearer|access|refresh)[ _-]?tokens?|"
    r"(?:credit[ -]?card|card|social security) numbers?)\b", re.I,
)


def now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class Question(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    question: str = Field(min_length=1, max_length=2000)
    model: str = Field(min_length=1, max_length=80)


def owner_key(token):
    return hashlib.sha256((token or "").encode()).hexdigest()


class Chats:
    def __init__(self, folder):
        self.path = Path(folder) / "sessions.sqlite3"
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)

    @contextmanager
    def db(self):
        with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            yield db

    def initialize(self):
        with self.db() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS sessions(
                    id TEXT PRIMARY KEY, owner TEXT NOT NULL, dataset TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS turns(
                    id TEXT PRIMARY KEY, session_id TEXT NOT NULL REFERENCES sessions(id),
                    request_key TEXT NOT NULL, fingerprint TEXT NOT NULL, state TEXT NOT NULL,
                    payload TEXT NOT NULL, UNIQUE(session_id,request_key));
            """)
            for row in db.execute("SELECT id,payload FROM turns WHERE state IN ('queued','running')").fetchall():
                item = json.loads(row["payload"])
                item.update(status="failed", error="The local server restarted. Submit again to retry.")
                db.execute("UPDATE turns SET state='failed',payload=? WHERE id=?", (json.dumps(item),row["id"]))

    def create(self, owner, dataset):
        sid = str(uuid4())
        with self.db() as db:
            db.execute("INSERT INTO sessions VALUES (?,?,?)", (sid, owner, dataset))
        return {"id": sid, "room_id": ROOM}

    @staticmethod
    def authorize(db, sid, owner, dataset):
        if not db.execute("SELECT 1 FROM sessions WHERE id=? AND owner=? AND dataset=?",
                          (sid, owner, dataset)).fetchone():
            raise HTTPException(404, "Session unavailable.")

    def session(self, sid, owner, dataset):
        with self.db() as db:
            self.authorize(db, sid, owner, dataset)
            rows = db.execute("SELECT payload FROM turns WHERE session_id=? ORDER BY rowid", (sid,))
            return {"id":sid,"room_id":ROOM,"turns":[json.loads(r[0]) for r in rows]}

    def start(self, sid, owner, dataset, key, question, model, offered):
        fingerprint = hashlib.sha256(json.dumps([question,model]).encode()).hexdigest()
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            self.authorize(db, sid, owner, dataset)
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
            turn = dict(id=str(uuid4()), question=question, requested_model=model, status="queued", model_label=None,
                        created_at=now(), activity=[], answer="", timeline=[], model_ms=None, elapsed_ms=None, error=None)
            db.execute("INSERT INTO turns VALUES (?,?,?,?,?,?)",
                       (turn["id"],sid,key,fingerprint,"queued",json.dumps(turn)))
            return turn, True

    def previous_evidence(self, tid):
        with self.db() as db:
            row = db.execute("""
                SELECT prior.payload FROM turns current JOIN turns prior
                  ON prior.session_id = current.session_id AND prior.rowid < current.rowid
                WHERE current.id = ? AND prior.state = 'completed'
                ORDER BY prior.rowid DESC LIMIT 1
            """, (tid,)).fetchone()
        return json.loads(row[0])["timeline"] if row else []

    def update(self, tid, *, step=None, **values):
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT payload FROM turns WHERE id=?", (tid,)).fetchone()
            turn = json.loads(row[0])
            if step:
                turn["activity"].append(dict(name=step[0], detail=step[1], at=now()))
            turn.update(values)
            db.execute("UPDATE turns SET state=?, payload=? WHERE id=?",(turn["status"],json.dumps(turn),tid))


def investigate(chats, evidence, tid, question, model, started, team=None):
    last_step = None

    def emit(name, detail):
        nonlocal last_step
        last_step = (name, detail)
        chats.update(tid, step=last_step)

    chats.update(tid, status="running")
    try:
        prior = chats.previous_evidence(tid)
        if team is not None:
            result = team.assess(question, emit, prior_events=prior)
            events = result["timeline"]
            answer, label, model_ms = result["answer"], result["model_label"], result["model_ms"]
        else:
            events = evidence.investigate(question, emit, prior_events=prior)
            if events:
                chats.update(tid, timeline=events)
                emit("Answer composer", "Preparing a cited answer from the resolved records.")
                answer, label, model_ms = chat_models.generate(model, question, events)
            else:
                answer = (last_step[1] if last_step and last_step[0] == "Incident Commander"
                          else "There is insufficient evidence for that question in the INC-001 payment window.")
                label, model_ms = None, None
        known = {event["id"] for event in events}
        citations = set(re.findall(r"\[(E[0-9]+)\]", answer))
        if not citations <= known:
            raise ValueError("Invalid answer citation")
        if events:
            emit("Citation check", f"Checked {len(citations)} answer references against this timeline.")
        chats.update(tid, status="completed", answer=answer, timeline=events, model_label=label, model_ms=model_ms,
                     elapsed_ms=round((monotonic()-started)*1000))
    except Exception as exc:
        logger.warning("Investigation %s stopped (%s)", tid, type(exc).__name__)
        error = str(exc) if isinstance(exc, chat_models.ChatUnavailable) else "Could not complete the investigation."
        chats.update(tid, status="failed", error=error, elapsed_ms=round((monotonic()-started)*1000))


def create_app(*, data_dir=None, evidence=None, ui_dir=None, team=None):
    folder = Path(data_dir or os.environ.get("PAYLOOM_CHAT_DATA", ROOT/".local"/"inc001-chat"))
    chats = Chats(folder)
    if team is None and evidence is None and os.environ.get("PAYLOOM_TEAM_DATASET_ID"):
        from Application.team_retrieval import TeamRetrieval
        team = TeamRetrieval.from_settings(os.environ)
    evidence = team if team is not None else (evidence or evidence_source())
    dataset = f"{evidence.dataset_id}/{evidence.label}"

    def offered_profiles():
        hosted = {"id": "team-gemini", "label": "OCI · Gemini 2.5 Flash",
                  "available": team is not None, "detail": "Cohere retrieval and Gemini evidence assessment on the team dataset."}
        if team is not None:
            return [{"id":"auto", "label":"Auto", "available":True, "detail":"Team OCI retrieval and assessment."}, hosted]
        hosted["detail"] = "Available when this server is connected to a READY Oracle dataset."
        return [*chat_models.profiles(), hosted]

    @asynccontextmanager
    async def lifetime(app):
        with (folder/"server.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise RuntimeError("Another local server is using this chat directory.") from None
            chats.initialize()
            try:
                with ThreadPoolExecutor(max_workers=2, thread_name_prefix="inc001") as pool:
                    app.state.pool = pool
                    yield
            finally:
                if team is not None:
                    team.close()

    app = FastAPI(title="PayLoom War Rooms", lifespan=lifetime, docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1","localhost"])

    @app.exception_handler(RequestValidationError)
    async def invalid_input(request, exc):
        return JSONResponse({"detail": "Check the question, selected model and submission key."},
                            status_code=422)

    @app.middleware("http")
    async def browser_boundary(request: Request, call_next):
        if request.method not in ("GET","HEAD"):
            origin = request.headers.get("origin")
            if (origin and origin != f"{request.url.scheme}://{request.headers.get('host','')}") or request.headers.get("sec-fetch-site") == "cross-site":
                return JSONResponse({"detail":"Same-origin request required."},status_code=403)
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Frame-Options"] = "DENY"
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/api/v1/rooms")
    def rooms():
        return {"rooms":[dict(id=ROOM,title="Night payment failures",summary="Investigate the 2 a.m. checkout failures across the PayLoom payment path.",
                              status="Open",dataset_label=evidence.label,window_label="15 Dec 2026 · 01:45–02:15 IST",services=evidence.services)]}

    @app.get("/api/v1/model-profiles")
    def models():
        available = offered_profiles()
        return {"profiles":available,"default":"auto" if available[0]["available"] else "evidence-only"}

    @app.post("/api/v1/rooms/{room}/sessions",status_code=201)
    def launch(room: str, response: Response, token: Annotated[str | None, Cookie(alias=COOKIE)] = None):
        if room != ROOM:
            raise HTTPException(404, "Room unavailable.")
        if not token or not re.fullmatch("[A-Za-z0-9_-]{43}", token):
            token = secrets.token_urlsafe(32)
            response.set_cookie(COOKIE,token,httponly=True,samesite="strict",max_age=30*86400)
        return chats.create(owner_key(token), dataset)

    @app.get("/api/v1/sessions/{sid}")
    def transcript(sid: str, token: Annotated[str | None, Cookie(alias=COOKIE)] = None):
        return chats.session(sid, owner_key(token), dataset)

    @app.post("/api/v1/sessions/{sid}/turns",status_code=202)
    def submit(sid:str, body: Question, request:Request,
               key: Annotated[str,Header(alias="Idempotency-Key",min_length=1,max_length=128)],
               token: Annotated[str | None, Cookie(alias=COOKIE)] = None):
        started = monotonic()
        question = ("Request for credentials withheld." if SENSITIVE_QUESTION.search(body.question)
                    else _redact_text(body.question))
        offered = {p["id"] for p in offered_profiles() if p["available"]}
        turn, new = chats.start(sid,owner_key(token),dataset,key,question,body.model,offered)
        if new:
            request.app.state.pool.submit(investigate,chats,evidence,turn["id"],question,body.model,started,team)
        return turn

    static = Path(ui_dir or ROOT/"UI"/"dist")
    if static.is_dir():
        app.mount("/", StaticFiles(directory=static, html=True), name="ui")
    return app


if __name__ == "__main__":
    import uvicorn
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    if not (ROOT/"UI"/"dist"/"index.html").is_file():
        parser.exit(1,"Build the UI first with npm ci and npm run build inside UI/.\n")
    os.umask(0o077)
    uvicorn.run(create_app(),host="127.0.0.1",port=args.port,access_log=False)
