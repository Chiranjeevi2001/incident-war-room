"""Serve the local INC-001 investigation workspace on loopback."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
import fcntl
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import secrets
from time import monotonic
from typing import Annotated, Literal

from fastapi import Cookie, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

from API.session_history import Chats, ROOM
from RAG.retrieval import RetrievalError
from Application.investigation_evidence import CITATION, TRACE_ID, FIXTURE, RoomEvidence, evidence_source, _timeline_rows
from Integrations import fixture_gemini
from Integrations import chat_models
from syntheticDataGenerator.payloom.json_logs import _redact_text

ROOT = Path(__file__).resolve().parents[1]
COOKIE = "payloom_local_owner"
logger = logging.getLogger(__name__)
SENSITIVE_QUESTION = re.compile(
    r"\b(?:api[ _-]?keys?|passwords?|passphrases?|credentials?|(?:bearer|access|refresh)[ _-]?tokens?|"
    r"(?:credit[ -]?card|card|social security) numbers?)\b", re.I,
)


# A direct trace ID or turn-local citation always takes precedence over session focus.
IMPLICIT_TRACE = re.compile(
    r"\b(?:this|that|same|previous|last) trace(?:[ _-]id)?"
    r"(?=\s*(?:$|[?.,!]|(?:again|please|across|through|for|in)\b))", re.I,
)


class TraceFocus(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    turn_id: str = Field(min_length=1, max_length=128)
    event_id: str = Field(min_length=1, max_length=128)


class Question(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    question: str = Field(min_length=1, max_length=2000)
    model: str = Field(min_length=1, max_length=80)


class Review(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["approve", "reject", "swap"]
    runbook_id: str = Field(pattern=r"^RB-\d{2}$")
    confirmation: str = Field(default="", max_length=32)


def owner_key(token):
    return hashlib.sha256((token or "").encode()).hexdigest()


def investigate(chats, evidence, tid, question, model, started, team=None, fixture_model=None):
    last_step = None

    def emit(name, detail):
        nonlocal last_step
        last_step = (name, detail)
        chats.update(tid, step=last_step)

    chats.update(tid, status="running")
    try:
        implicit_trace = bool(IMPLICIT_TRACE.search(question) and not (TRACE_ID.search(question) or CITATION.search(question)))
        prior = chats.previous_evidence(tid, use_focus=implicit_trace)
        assessment = {}
        if team is not None:
            result = team.assess(question, emit, model=model, prior_events=prior,
                                 incident_events=chats.last_investigation(tid) if prior else [])
            assessment = {field:result[field] for field in ("hypotheses","unknowns","coverage","timings","proposal","scope","customer_draft")
                          if field in result}
            events = result["timeline"]
            answer, label, model_ms = result["answer"], result["model_label"], result["model_ms"]
        else:
            events = evidence.investigate(question, emit, prior_events=prior)
            if events:
                chats.update(tid, timeline=events)
                emit("Answer composer", "Preparing a cited answer from the resolved records.")
                if model == fixture_gemini.PROFILE and fixture_model is not None:
                    answer, label, model_ms = fixture_model.generate(question, events)
                else:
                    answer, label, model_ms = chat_models.generate(model, question, events)
            else:
                answer = (last_step[1] if last_step and last_step[0] == "Incident Commander"
                          else "There is insufficient evidence for that question in the INC-001 payment window.")
                label, model_ms = None, None
        known = {event["id"] for event in events}
        citations = set(re.findall(r"\[(E[0-9]+)\]", answer))
        if not citations <= known:
            raise ValueError("Invalid answer citation")
        if citations:
            emit("Citation check", f"Verified all {len(citations)} citations in the answer against the timeline.")
        chats.update(tid, status="completed", answer=answer, timeline=events, model_label=label, model_ms=model_ms,
                     elapsed_ms=round((monotonic()-started)*1000), **assessment)
    except Exception as exc:
        logger.warning("Investigation %s stopped (%s)", tid, type(exc).__name__)
        error = str(exc) if isinstance(exc, chat_models.ChatUnavailable) else "Could not complete the investigation."
        if isinstance(exc, RetrievalError):
            error = {
                "MODEL_UNAVAILABLE": "OCI inference is unavailable. Please retry the question.",
                "DEADLINE_EXCEEDED": "The investigation timed out. Please retry the question.",
                "DATABASE_UNAVAILABLE": "Oracle evidence is unavailable. Please retry the question.",
            }.get(exc.code, "The evidence could not be verified. Please retry the question.")
        chats.update(tid, status="failed", error=error, elapsed_ms=round((monotonic()-started)*1000))


def create_app(*, data_dir=None, evidence=None, ui_dir=None, team=None, gemini_fixture=False):
    folder = Path(data_dir or os.environ.get("PAYLOOM_CHAT_DATA", ROOT/".local"/"inc001-chat"))
    chats = Chats(folder)
    fixture_model = None
    if gemini_fixture:
        if team is not None or evidence is not None or os.environ.get("PAYLOOM_TEAM_DATASET_ID") or os.environ.get("PAYLOOM_ROOM_SNAPSHOT"):
            raise ValueError("Gemini fixture mode requires the checked-in synthetic excerpt.")
        evidence = RoomEvidence(json.loads(FIXTURE.read_text()), excerpt=True)
        fixture_model = fixture_gemini.FixtureGemini()
    if team is None and evidence is None and os.environ.get("PAYLOOM_TEAM_DATASET_ID"):
        from Application.team_retrieval import TeamRetrieval
        team = TeamRetrieval.from_settings(os.environ)
    evidence = team if team is not None else (evidence or evidence_source())
    dataset = f"{evidence.dataset_id}/{evidence.label}"

    adapters = {dataset: team}
    if team is not None and os.environ.get("PAYLOOM_PREVIOUS_DATASET_ID"):
        from Application.team_retrieval import TeamRetrieval
        old = TeamRetrieval(team.runtime, os.environ["PAYLOOM_PREVIOUS_DATASET_ID"])
        adapters[f"{old.dataset_id}/{old.label}"] = old

    def pinned(sid, token):
        return chats.pinned(sid, owner_key(token), adapters)

    def offered_profiles():
        if team is not None:
            from Application.team_retrieval import CHAT_PROFILES
            providers = {"google": "Google", "xai": "xAI"}
            return [{"id": "auto", "label": "Auto", "available": True, "detail": "Use Gemini 2.5 Flash by default."},
                    *[{"id": key, "label": label, "available": True,
                       "detail": f"Send redacted evidence to {providers[model.split('.')[0]]} via OCI."}
                      for key, (model, label) in CHAT_PROFILES.items()]]
        if fixture_model is not None:
            return [*chat_models.profiles(), {"id":fixture_gemini.PROFILE, "label":fixture_gemini.LABEL,
                    "available":True, "detail":"The suggested question and redacted fixture observations go through OCI Ashburn to Google us-east4."}]
        return [*chat_models.profiles(), {"id": "team-gemini", "label": "OCI · Gemini 2.5 Flash",
                "available": False, "detail": "Requires a READY Oracle dataset."}]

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
                if fixture_model is not None:
                    fixture_model.client.base_client.session.close()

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

    def room_info(team):
        if getattr(team, "continuous", False) is True:
            return {"rooms":[dict(id=ROOM,title="PayLoom service incidents",summary="Investigate requests across eight services.",
                                  status="Open",dataset_label=evidence.label,window_label="14–15 Dec 2026 · IST",
                                  services=(team or evidence).services)]}
        return {"rooms":[dict(id=ROOM,title="Night payment failures",summary="Investigate the 2 a.m. checkout failures across the PayLoom payment path.",
                              status="Open",dataset_label=evidence.label,window_label="15 Dec 2026 · 01:45–02:15 IST",services=(team or evidence).services)]}

    @app.get("/api/v1/proactive")
    def proactive_disabled():
        # The proactive Compose overlay routes this endpoint to the investigation service.
        return dict(available=False, mode="disabled", cases=[], windows=[], window_total=0,
                    rules_flagged=0, shadow_flagged=0)

    @app.get("/api/v1/rooms")
    def rooms():
        return room_info(team)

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

    @app.get("/api/v1/rooms/{room}/sessions")
    def list_sessions(room: str, token: Annotated[str | None, Cookie(alias=COOKIE)] = None,
                      offset: Annotated[int, Query(ge=0, le=2147483647)] = 0,
                      limit: Annotated[int, Query(ge=1, le=100)] = 40):
        if room != ROOM:
            raise HTTPException(404, "Room unavailable.")
        return chats.list_sessions(owner_key(token), tuple(adapters), offset, limit)

    @app.get("/api/v1/sessions/{sid}/reports")
    def reports(sid: str, token: Annotated[str | None, Cookie(alias=COOKIE)] = None):
        return chats.report_versions(sid, owner_key(token), pinned(sid, token))

    @app.get("/api/v1/sessions/{sid}/reports/{version}")
    def report(sid: str, version: int, token: Annotated[str | None, Cookie(alias=COOKIE)] = None):
        if not 1 <= version <= 9223372036854775807:
            raise HTTPException(404, "Report version unavailable.")
        return chats.report(sid, owner_key(token), pinned(sid, token), version)

    @app.put("/api/v1/sessions/{sid}/focus")
    def set_focus(sid: str, body: TraceFocus, token: Annotated[str | None, Cookie(alias=COOKIE)] = None):
        return chats.set_focus(sid,owner_key(token),pinned(sid, token),body.turn_id,body.event_id)

    @app.delete("/api/v1/sessions/{sid}/focus")
    def clear_focus(sid: str, token: Annotated[str | None, Cookie(alias=COOKIE)] = None):
        return chats.set_focus(sid,owner_key(token),pinned(sid, token))

    @app.get("/api/v1/sessions/{sid}")
    def transcript(sid: str, token: Annotated[str | None, Cookie(alias=COOKIE)] = None):
        source = pinned(sid, token)
        value = chats.session(sid, owner_key(token), source)
        value["room"] = room_info(adapters[source])["rooms"][0]
        return value

    @app.get("/api/v1/sessions/{sid}/turns/{tid}/trace")
    def request_trace(sid: str, tid: str, event_id: str,
                      token: Annotated[str | None, Cookie(alias=COOKIE)] = None):
        source = pinned(sid, token)
        trace_id, turn = chats.trace_source(sid, owner_key(token), source, tid, event_id)
        adapter = adapters[source] or evidence
        try:
            events = adapter.trace_events(trace_id, turn.get("scope"))
        except (RetrievalError, ValueError) as exc:
            raise HTTPException(503, "Could not load this request in the original time window.") from exc
        citations = {e["event_id"]: e["id"] for e in turn["timeline"] if e.get("trace_id") == trace_id}
        if (not citations.keys() <= {e.event_id for e in events}
                or any(e.trace_id != trace_id or e.dataset_id != adapter.dataset_id for e in events)):
            raise HTTPException(409, "The request could not be verified against this answer.")
        return {"events": _timeline_rows(events, citations=citations, relations={})}

    @app.post("/api/v1/sessions/{sid}/turns/{tid}/decision")
    def review(sid: str, tid: str, body: Review, token: Annotated[str | None, Cookie(alias=COOKIE)] = None):
        return chats.decide(sid, owner_key(token), pinned(sid, token), tid, body.action,
                            body.runbook_id, body.confirmation)

    @app.post("/api/v1/sessions/{sid}/turns",status_code=202)
    def submit(sid:str, body: Question, request:Request,
               key: Annotated[str,Header(alias="Idempotency-Key",min_length=1,max_length=128)],
               token: Annotated[str | None, Cookie(alias=COOKIE)] = None):
        started = monotonic()
        question = ("Request for credentials withheld." if SENSITIVE_QUESTION.search(body.question)
                    else _redact_text(body.question))
        offered = {p["id"] for p in offered_profiles() if p["available"]}
        active_dataset = pinned(sid, token)
        if key.startswith("decision:"):
            raise HTTPException(422, "Reserved submission key.")
        turn, new = chats.start(sid,owner_key(token),active_dataset,key,question,body.model,offered)
        if new:
            request.app.state.pool.submit(investigate,chats,evidence,turn["id"],question,body.model,started,adapters[active_dataset],fixture_model)
        return turn

    static = Path(ui_dir or ROOT/"UI"/"dist")
    if static.is_dir():
        app.mount("/", StaticFiles(directory=static, html=True), name="ui")
    return app


if __name__ == "__main__":
    import uvicorn
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--gemini-fixture", action="store_true", help="Enable Gemini for the suggested question on the checked-in synthetic excerpt")
    args = parser.parse_args()
    ui_dir = Path(os.environ.get("PAYLOOM_UI_DIR", ROOT/"UI"/"dist"))
    if not (ui_dir/"index.html").is_file():
        parser.exit(1,"Build the UI first with npm ci and npm run build inside UI/.\n")
    os.umask(0o077)
    uvicorn.run(create_app(gemini_fixture=args.gemini_fixture, ui_dir=ui_dir),host="127.0.0.1",port=args.port,access_log=False)
