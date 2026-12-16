"""HTTP API for the PayLoom incident investigation graph."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from uuid import uuid4

import oracledb
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import AwareDatetime, BaseModel, Field

from Agents.models import IncidentState, Window
from Agents.ports import AccessPolicy
from Agents.runtime import configured_investigator, pool_options
from .store import OracleStore, StoreError

logger = logging.getLogger("payloom.api")
STAGES = {"guard":"Validating the request", "commander":"Planning the investigation", "retrieve":"Searching authorized evidence", "rank":"Ranking evidence", "timeline":"Building the incident timeline", "analyst":"Analyzing evidence", "skeptic":"Reviewing findings", "retry":"Planning a follow-up search", "runbook":"Checking applicable runbooks", "review":"Waiting for engineer review", "gap":"Preparing a solution review", "draft":"Requesting runbook publication approval", "scribe":"Preparing the report", "report_review":"Waiting for report review", "clarify":"Waiting for incident details"}
INTERRUPT_STATUS = {"clarification":"awaiting_clarification", "remediation_review":"awaiting_remediation_review", "runbook_gap":"awaiting_solution", "report_review":"awaiting_report_review", "confirm_report_edit":"awaiting_edit_confirmation", "runbook_publication":"awaiting_runbook_approval"}


class StartRequest(BaseModel):
    question: str = Field(min_length=1, max_length=8000)
    dataset_id: str = Field(min_length=1, max_length=256)
    incident_time: AwareDatetime | None = None
    timezone: str | None = None
    service_hint: str | None = None
    environment: str | None = None

class RevisionBody(BaseModel):
    expected_revision: int = Field(ge=1)

class ClarificationBody(RevisionBody):
    response: str = Field(min_length=1, max_length=8000)

class RemediationBody(RevisionBody):
    proposal_id: str
    decision: str
    comment: str | None = None

class SolutionBody(RevisionBody):
    action: str
    text: str | None = None

class ReportReviewBody(RevisionBody):
    report_id: str
    decision: str
    edited_text: str | None = None
    cited_event_ids: list[str] | None = None
    comment: str | None = None

class ConfirmationBody(RevisionBody):
    report_id: str
    decision: str

class PublicationBody(RevisionBody):
    decision: str


def jsonable(value):
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    if isinstance(value, dict):
        return {str(k): jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [jsonable(v) for v in value]
    if isinstance(value, datetime):
        return value.isoformat()
    return value


def safe_state(state):
    data = jsonable(state or {})
    events = data.get("timeline") or []
    return {"status":data.get("status", "queued"), "clarification":data.get("clarification_question"),
            "requested_scope":{k:data.get(k) for k in ("incident_time", "timezone", "service_hint")},
            "effective_scope":jsonable(data.get("retrieval_plan")),
            "coverage":{"status":data.get("coverage", "unknown"), "warnings":data.get("retrieval_warnings", [])},
            "investigation_round":data.get("investigation_round", 0), "hypotheses":data.get("hypotheses", []),
            "skeptic_review":data.get("skeptic_review"), "remediation":data.get("runbook"),
            "review":data.get("review"), "solution":data.get("human_solution"),
            "runbook_draft":data.get("runbook_draft"), "report":data.get("report"),
            "report_id":data.get("report_id"), "report_review":data.get("report_review"),
            "timeline_event_ids":[event.get("event_id") for event in events]}


def make_policy(dataset_info):
    services = set(dataset_info.services)
    if os.getenv("PAYLOOM_ALLOWED_SERVICES"):
        services &= set(filter(None, (s.strip() for s in os.environ["PAYLOOM_ALLOWED_SERVICES"].split(","))))
    if not services or not dataset_info.window:
        raise ValueError("READY dataset must have permitted services and verified time bounds")
    return AccessPolicy(os.getenv("PAYLOOM_DEMO_PRINCIPAL", "local-demo"), frozenset({dataset_info.dataset_id}),
        frozenset(services), frozenset({os.getenv("PAYLOOM_DEMO_ENVIRONMENT", "demo")}),
        Window(start=dataset_info.window.start, end=dataset_info.window.end), True)


def graph_status(snapshot):
    interrupts = getattr(snapshot, "interrupts", ()) or ()
    if interrupts:
        value = interrupts[0].value
        return INTERRUPT_STATUS.get(value.get("type") if isinstance(value, dict) else None, "investigating")
    status = snapshot.values.get("status", "investigating") if snapshot and snapshot.values else "investigating"
    return "completed" if status == "completed" else ("awaiting_clarification" if status == "clarification_needed" else status)


@asynccontextmanager
async def lifespan(app: FastAPI):
    dataset_id = os.environ.get("PAYLOOM_DATASET_ID")
    if not dataset_id:
        raise RuntimeError("PAYLOOM_DATASET_ID must identify a READY dataset")
    pool = oracledb.create_pool(**pool_options("PAYLOOM_CHECKPOINT_DB"))
    evidence_pool = oracledb.create_pool(**pool_options("PAYLOOM_DB"))
    store = OracleStore(pool, os.getenv("PAYLOOM_APP_SCHEMA") or None)
    store.initialize()
    info = store.dataset(dataset_id, os.getenv("PAYLOOM_DB_SCHEMA") or None, pool=evidence_pool)
    policy = make_policy(info)
    app.state.store, app.state.policy, app.state.tasks = store, policy, {}
    try:
        async with configured_investigator(policy=policy, on_progress=lambda node, status, state: progress(app, state.incident_id, node, status)) as investigator:
            app.state.investigator = investigator
            for row in store.recoverable():
                app.state.tasks[row["id"]] = asyncio.create_task(run_record(app, row["id"], recovering=True))
            yield
    finally:
        for task in app.state.tasks.values():
            task.cancel()
        if app.state.tasks:
            await asyncio.gather(*app.state.tasks.values(), return_exceptions=True)
        evidence_pool.close()
        pool.close()


app = FastAPI(title="PayLoom Investigation API", version="1.0.0", lifespan=lifespan)


def store(request):
    if not hasattr(request.app.state, "store"):
        raise HTTPException(503, detail="Service is not initialized")
    return request.app.state.store


def progress(app, investigation_id, node, status):
    stage = STAGES.get(node)
    if stage:
        item = {"stage":node, "status":status, "message":stage}
        app.state.store.set_progress(investigation_id, item)
        app.state.store.append_event(investigation_id, "stage", item)


async def run_record(app, investigation_id, recovering=False):
    st = app.state.store
    row = st.get(investigation_id)
    if not row:
        return
    try:
        pending = json.loads(row["pending"]) if isinstance(row.get("pending"), str) else row.get("pending")
        if recovering and pending and row["status"] == "investigating":
            # A resume may have reached the checkpoint even when this process
            # died before recording its result. Never submit it a second time.
            st.set_status(investigation_id, "recovery_required", error_code="ACTION_OUTCOME_UNKNOWN")
            st.append_event(investigation_id, "error", {"code":"ACTION_OUTCOME_UNKNOWN", "message":"Investigation requires recovery review"})
            return
        st.set_status(investigation_id, "investigating")
        st.append_event(investigation_id, "status", {"status":"investigating", "message":"Investigation started"})
        app.state.investigator.graph  # retain a clear dependency check before processing
        # The callback is attached per application graph; it emits only allowlisted stage labels.
        if pending:
            result = await app.state.investigator.resume(row["thread_id"], pending["answer"])
        elif recovering and row["status"] == "investigating":
            prior = await app.state.investigator.graph.aget_state({"configurable":{"thread_id":row["thread_id"]}})
            if prior.values:
                result = await app.state.investigator.continue_checkpoint(row["thread_id"])
            else:
                request_payload = json.loads(row["request"]) if isinstance(row["request"], str) else row["request"]
                request_payload.update({"incident_id":investigation_id, "owner_id":app.state.policy.principal_id})
                result = (await app.state.investigator.start(IncidentState.model_validate(request_payload), thread_id=row["thread_id"]))[1]
        else:
            request_payload = json.loads(row["request"]) if isinstance(row["request"], str) else row["request"]
            request_payload.update({"incident_id":investigation_id, "owner_id":app.state.policy.principal_id})
            request = IncidentState.model_validate(request_payload)
            result = await app.state.investigator.start(request, thread_id=row["thread_id"])
            result = result[1]
        snapshot = await app.state.investigator.graph.aget_state({"configurable":{"thread_id":row["thread_id"]}})
        state = jsonable(snapshot.values)
        status = graph_status(snapshot)
        if pending:
            st.finish_action(investigation_id, status, state)
        else:
            st.set_status(investigation_id, status, state)
        st.append_event(investigation_id, "status", {"status":status, "message":status.replace("_", " ").capitalize()})
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.error("investigation execution failed id=%s type=%s", investigation_id, type(exc).__name__)
        code = getattr(exc, "code", None)
        safe_code = code if code in {"DATABASE_UNAVAILABLE", "DATASET_UNAVAILABLE", "MODEL_UNAVAILABLE"} else "INVESTIGATION_FAILED"
        try:
            snapshot = await app.state.investigator.graph.aget_state({"configurable":{"thread_id":row["thread_id"]}})
            st.set_status(investigation_id, "failed", jsonable(snapshot.values), safe_code)
        except Exception:
            st.set_status(investigation_id, "failed", error_code=safe_code)
        st.append_event(investigation_id, "error", {"code":safe_code, "message":"Investigation could not be completed"})
    finally:
        app.state.tasks.pop(investigation_id, None)


@app.exception_handler(StoreError)
async def store_error_handler(request, exc):
    code = exc.code
    status = {"NOT_FOUND":404, "REVISION_CONFLICT":409, "INVALID_STATE":409, "IDEMPOTENCY_CONFLICT":409}.get(code, 400)
    return JSONResponse(status_code=status, content={"error":{"code":code, "message":exc.message, "request_id":getattr(request.state, "request_id", None)}})


@app.exception_handler(HTTPException)
async def http_error_handler(request, exc):
    detail = exc.detail if isinstance(exc.detail, dict) else {"message":str(exc.detail)}
    return JSONResponse(status_code=exc.status_code, content={"error":{"code":detail.get("code", "HTTP_ERROR"),
        "message":detail.get("message", "Request could not be completed"), "request_id":getattr(request.state, "request_id", None)}})


@app.exception_handler(RequestValidationError)
async def validation_error_handler(request, exc):
    fields = sorted({".".join(str(part) for part in item.get("loc", ())[1:]) for item in exc.errors()})
    return JSONResponse(status_code=422, content={"error":{"code":"INVALID_REQUEST", "message":"Request fields are invalid",
        "details":{"fields":fields}, "request_id":getattr(request.state, "request_id", None)}})


@app.exception_handler(Exception)
async def unexpected_error_handler(request, exc):
    logger.error("request failed id=%s type=%s", getattr(request.state, "request_id", None), type(exc).__name__)
    return JSONResponse(status_code=500, content={"error":{"code":"INTERNAL_ERROR", "message":"Request could not be completed",
        "request_id":getattr(request.state, "request_id", None)}})


@app.middleware("http")
async def request_id(request, call_next):
    request.state.request_id = str(uuid4())
    response = await call_next(request)
    response.headers["X-Request-ID"] = request.state.request_id
    return response


@app.get("/health")
async def health():
    return {"status":"ok"}


def public_record(row):
    if not row:
        return None
    state = json.loads(row["state"]) if isinstance(row.get("state"), str) else row.get("state") or {}
    req = json.loads(row["request"]) if isinstance(row.get("request"), str) else row.get("request") or {}
    skeptic = state.get("skeptic_review") or {}
    outcome = "failed" if row["status"] == "failed" else ("supported" if skeptic.get("verdict") == "supported" else "insufficient_evidence") if row["status"] == "completed" else None
    return {"investigation_id":row["id"], "dataset_id":row["dataset_id"], "status":row["status"],
            "outcome":outcome,
            "revision":int(row["revision"]), "created_at":row["created_at"].isoformat(),
            "updated_at":row["updated_at"].isoformat(), "stage":(json.loads(row["progress"]) if isinstance(row.get("progress"), str) else row.get("progress") or {}).get("stage"),
            "progress_message":(json.loads(row["progress"]) if isinstance(row.get("progress"), str) else row.get("progress") or {}).get("message"), "requested_scope":{k:req.get(k) for k in ("incident_time", "timezone", "service_hint")},
            "effective_scope":state.get("retrieval_plan"), "coverage":{"status":state.get("coverage", "unknown"), "warnings":state.get("retrieval_warnings", [])},
            "clarification":state.get("clarification_question"), "hypotheses":state.get("hypotheses", []),
            "skeptic_review":state.get("skeptic_review"), "remediation":state.get("runbook"),
            "solution":state.get("human_solution"), "runbook_draft":state.get("runbook_draft"),
            "report":state.get("report"), "report_id":state.get("report_id"), "error_code":row.get("error_code")}


@app.post("/api/v1/investigations", status_code=202)
async def create_investigation(body: StartRequest, request: Request, idempotency_key: str = Header(min_length=1, alias="Idempotency-Key")):
    if body.dataset_id not in request.app.state.policy.dataset_ids:
        raise HTTPException(404, detail={"code":"NOT_FOUND", "message":"Dataset is unavailable"})
    environment = body.environment or next(iter(request.app.state.policy.environments))
    if environment not in request.app.state.policy.environments:
        raise HTTPException(422, detail={"code":"INVALID_ENVIRONMENT", "message":"Unsupported environment"})
    if body.service_hint and body.service_hint not in request.app.state.policy.services:
        raise HTTPException(422, detail={"code":"INVALID_SERVICE", "message":"Service is outside the configured investigation scope"})
    if body.incident_time and not (request.app.state.policy.permitted_window.start <= body.incident_time < request.app.state.policy.permitted_window.end):
        raise HTTPException(422, detail={"code":"INVALID_TIMESTAMP", "message":"Incident time is outside the READY dataset coverage"})
    payload = body.model_dump(mode="json") | {"environment":environment}
    inv_id, thread_id = str(uuid4()), str(uuid4())
    result = store(request).create(investigation_id=inv_id, dataset_id=body.dataset_id, thread_id=thread_id,
        request_payload=payload, principal=request.app.state.policy.principal_id, idem_key=idempotency_key,
        body_hash=OracleStore.digest(payload))
    inv_id = result["investigation_id"]
    replay = result.pop("_replay", False)
    if result.get("status") == "queued" and not replay and inv_id not in request.app.state.tasks:
        request.app.state.tasks[inv_id] = asyncio.create_task(run_record(request.app, inv_id))
    return result


@app.get("/api/v1/investigations")
async def list_investigations(request: Request, limit: int = 50):
    return {"items":[public_record(row) for row in store(request).list(max(1, min(limit, 100)))]}


@app.get("/api/v1/investigations/{investigation_id}")
async def get_investigation(investigation_id: str, request: Request):
    row = store(request).get(investigation_id)
    if not row:
        raise StoreError("NOT_FOUND", "Investigation not found")
    return public_record(row)


@app.get("/api/v1/investigations/{investigation_id}/evidence")
async def evidence(investigation_id: str, request: Request, cursor: str | None = None, limit: int = 50):
    row = store(request).get(investigation_id)
    if not row:
        raise StoreError("NOT_FOUND", "Investigation not found")
    state = json.loads(row["state"]) if row and row.get("state") else {}
    items = state.get("timeline", [])
    try:
        start = int(cursor or 0)
    except ValueError:
        raise HTTPException(400, detail={"code":"INVALID_CURSOR", "message":"Cursor must be an integer"}) from None
    if start < 0:
        raise HTTPException(400, detail={"code":"INVALID_CURSOR", "message":"Cursor must be nonnegative"})
    size = max(1, min(limit, 100))
    page = items[start:start+size]
    return {"investigation_id":investigation_id, "dataset_id":row["dataset_id"], "items":page,
            "next_cursor":str(start+size) if start+size < len(items) else None, "truncated":start+size < len(items)}


@app.get("/api/v1/investigations/{investigation_id}/report")
async def get_report(investigation_id: str, request: Request):
    row = store(request).get(investigation_id)
    if not row:
        raise StoreError("NOT_FOUND", "Investigation not found")
    state = json.loads(row["state"]) if row and row.get("state") else {}
    return {"investigation_id":investigation_id, "report_id":state.get("report_id"),
            "status":state.get("report_review", {}).get("decision", "draft") if state.get("report") else "not_started",
            "report":state.get("report"), "review":state.get("report_review")}


@app.get("/api/v1/investigations/{investigation_id}/events")
async def events(investigation_id: str, request: Request, last_event_id: str | None = Header(None, alias="Last-Event-ID")):
    st = store(request)
    if not st.get(investigation_id):
        raise HTTPException(404, detail={"code":"NOT_FOUND", "message":"Investigation not found"})
    try:
        offset = max(0, int(last_event_id or 0))
    except ValueError:
        offset = 0
    async def stream():
        nonlocal offset
        last = time.monotonic()
        while not await request.is_disconnected():
            batch = st.events_after(investigation_id, offset)
            for item in batch:
                offset = item["id"]
                yield f"id: {offset}\nevent: {item['type']}\ndata: {json.dumps(item['data'], separators=(',', ':'))}\n\n"
                last = time.monotonic()
            if time.monotonic() - last >= 15:
                yield ": heartbeat\n\n"
                last = time.monotonic()
            await asyncio.sleep(1)
    return StreamingResponse(stream(), media_type="text/event-stream", headers={"Cache-Control":"no-cache", "X-Accel-Buffering":"no"})


def enqueue_action(request, investigation_id, route, body, answer, idem_key):
    payload = body.model_dump(mode="json")
    result = store(request).queue_action(investigation_id=investigation_id,
        expected_revision=body.expected_revision, route=route, answer=answer,
        principal=request.app.state.policy.principal_id, idem_key=idem_key,
        body_hash=OracleStore.digest(payload))
    if result is not None and not result.pop("_replay", False) and investigation_id not in request.app.state.tasks:
        request.app.state.tasks[investigation_id] = asyncio.create_task(run_record(request.app, investigation_id))
    return result


def idempotency_header(value: str = Header(min_length=1, alias="Idempotency-Key")):
    return value


@app.post("/api/v1/investigations/{investigation_id}/clarifications", status_code=202)
async def clarify(investigation_id: str, body: ClarificationBody, request: Request, idempotency_key: str = Header(min_length=1, alias="Idempotency-Key")):
    return enqueue_action(request, investigation_id, "clarification", body, body.response, idempotency_key)

@app.post("/api/v1/investigations/{investigation_id}/remediation-reviews", status_code=202)
async def remediation_review(investigation_id: str, body: RemediationBody, request: Request, idempotency_key: str = Header(min_length=1, alias="Idempotency-Key")):
    if body.decision not in {"approved", "rejected", "changes_requested"} or (body.decision == "changes_requested" and not (body.comment or "").strip()):
        raise HTTPException(422, detail={"code":"INVALID_REVIEW", "message":"Invalid remediation review"})
    return enqueue_action(request, investigation_id, "remediation_review", body, body.model_dump(exclude={"expected_revision"}), idempotency_key)

@app.post("/api/v1/investigations/{investigation_id}/solutions", status_code=202)
async def solution(investigation_id: str, body: SolutionBody, request: Request, idempotency_key: str = Header(min_length=1, alias="Idempotency-Key")):
    if body.action not in {"provide", "skip"} or (body.action == "provide" and not (body.text or "").strip()):
        raise HTTPException(422, detail={"code":"INVALID_SOLUTION", "message":"Invalid solution response"})
    return enqueue_action(request, investigation_id, "runbook_gap", body, body.model_dump(exclude={"expected_revision"}), idempotency_key)

@app.post("/api/v1/investigations/{investigation_id}/runbook-publications", status_code=202)
async def publish_runbook(investigation_id: str, body: PublicationBody, request: Request, idempotency_key: str = Header(min_length=1, alias="Idempotency-Key")):
    if body.decision not in {"approve", "reject"}:
        raise HTTPException(422, detail={"code":"INVALID_PUBLICATION_DECISION", "message":"Decision must be approve or reject"})
    return enqueue_action(request, investigation_id, "runbook_publication", body, {"decision":body.decision}, idempotency_key)

@app.post("/api/v1/investigations/{investigation_id}/report-reviews", status_code=202)
async def report_review(investigation_id: str, body: ReportReviewBody, request: Request, idempotency_key: str = Header(min_length=1, alias="Idempotency-Key")):
    if body.decision not in {"approve", "edit_and_approve", "reject"} or (body.decision == "edit_and_approve" and not (body.edited_text or "").strip()):
        raise HTTPException(422, detail={"code":"INVALID_REVIEW", "message":"Invalid report review"})
    return enqueue_action(request, investigation_id, "report_review", body, body.model_dump(exclude={"expected_revision"}), idempotency_key)

@app.post("/api/v1/investigations/{investigation_id}/report-confirmations", status_code=202)
async def report_confirmation(investigation_id: str, body: ConfirmationBody, request: Request, idempotency_key: str = Header(min_length=1, alias="Idempotency-Key")):
    if body.decision not in {"confirm", "cancel"}:
        raise HTTPException(422, detail={"code":"INVALID_CONFIRMATION", "message":"Decision must be confirm or cancel"})
    return enqueue_action(request, investigation_id, "confirm_report_edit", body, body.model_dump(exclude={"expected_revision"}), idempotency_key)


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("API.app:app", host="0.0.0.0", port=int(os.getenv("PORT", "8000")))
