"""HTTP API for the PayLoom incident investigation graph."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
import traceback
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal
from uuid import uuid4

import oracledb
import httpx
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from langsmith.run_helpers import tracing_context
from pydantic import AwareDatetime, BaseModel, Field, field_validator

from Agents.models import IncidentState, Plan, Window
from Agents.oci_agents import AgentOutputError
from Agents.guardrails import GuardrailRejected, evidence_batches, reject_secret_exfiltration
from Agents.ports import AccessPolicy
from Agents.runtime import configured_investigator, pool_options
from Agents.stage_timing import stage_timings, time_stage
from RAG.retrieval.models import RetrievalError
from .monitoring import Monitoring
from .store import OracleStore, StoreError
from . import proactive

logger = logging.getLogger("payloom.api")
STAGES = {"guard":"Validating the request", "commander":"Planning the investigation", "retrieve":"Searching authorized evidence", "rank":"Ranking evidence", "timeline":"Building the incident timeline", "analyst":"Analyzing evidence", "skeptic":"Reviewing findings", "retry":"Planning a follow-up search", "runbook":"Checking applicable runbooks", "review":"Waiting for engineer review", "gap":"Preparing a solution review", "draft":"Requesting runbook publication approval", "scribe":"Preparing the report", "report_review":"Waiting for report review", "clarify":"Waiting for incident details"}
STAGES.update({'followup_route':'Checking the previous investigation', 'followup_consent':'Waiting for your decision', 'followup_answer':'Answering from previous findings'})
INTERRUPT_STATUS = {"clarification":"awaiting_clarification", "remediation_review":"awaiting_remediation_review", "runbook_gap":"awaiting_solution", "report_review":"awaiting_report_review", "confirm_report_edit":"awaiting_edit_confirmation", "runbook_publication":"awaiting_runbook_approval", "followup_consent":"awaiting_followup_consent"}


class StartRequest(BaseModel):
    question: str = Field(min_length=1, max_length=8000)
    dataset_id: str = Field(min_length=1, max_length=256)
    incident_time: AwareDatetime | None = None
    timezone: str | None = None
    service_hint: str | None = None
    environment: str | None = None

    @field_validator('question')
    @classmethod
    def nonblank_question(cls, value):
        if not value.strip():
            raise ValueError('Question must not be blank')
        return value

class FollowupRequest(BaseModel):
    question: str = Field(min_length=1, max_length=8000)
    incident_time: AwareDatetime | None = None
    timezone: str | None = None
    service_hint: str | None = None

    @field_validator('question')
    @classmethod
    def nonblank_question(cls, value):
        if not value.strip():
            raise ValueError('Question must not be blank')
        return value

class RevisionBody(BaseModel):
    expected_revision: int = Field(ge=1)

class ClarificationBody(RevisionBody):
    response: str = Field(min_length=1, max_length=8000)

class RemediationBody(RevisionBody):
    proposal_id: str
    decision: str
    comment: str | None = None
    confirmation_runbook_id: str | None = None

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
            "report_id":data.get("report_id"), "report_review":data.get("report_review"), "aggregate":data.get("aggregate"), "answer_kind":data.get("answer_kind"),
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


def execution_error_code(exc):
    if isinstance(exc, AgentOutputError):
        return 'MODEL_INVALID_OUTPUT'
    if type(exc).__module__.startswith('oci.') and isinstance(getattr(exc, 'status', None), int):
        return 'MODEL_UNAVAILABLE'
    code = getattr(exc, 'code', None)
    return code if code in {'DATABASE_UNAVAILABLE', 'DATASET_UNAVAILABLE', 'MODEL_UNAVAILABLE'} else 'INVESTIGATION_FAILED'


def current_action(snapshot):
    interrupts = getattr(snapshot, "interrupts", ()) or ()
    if not interrupts or not isinstance(interrupts[0].value, dict):
        return None
    prompt = interrupts[0].value
    fields = {
        "clarification": {"type", "question"},
        "remediation_review": {"type", "proposal_id", "runbook", "supporting_services"},
        "runbook_gap": {"type", "message", "supporting_services"},
        "runbook_publication": {"type", "runbook_id", "title", "procedure", "services", "message"},
        "report_review": {"type", "report_id", "report"},
        "confirm_report_edit": {"type", "report_id", "edited_text", "cited_event_ids", "warning"},
        "followup_consent": {"type", "question", "reason"},
    }
    allowed = fields.get(prompt.get("type"))
    if not allowed:
        return None
    action = jsonable({key: value for key, value in prompt.items() if key in allowed})
    action["interrupt_id"] = getattr(interrupts[0], "id", None)
    action["checkpoint_id"] = (getattr(snapshot, "config", {}) or {}).get("configurable", {}).get("checkpoint_id")
    return action


async def capture_action(investigator, thread_id, snapshot):
    action = current_action(snapshot)
    if not action or not action.get("checkpoint_id"):
        return action
    config = {"configurable":{"thread_id":thread_id, "checkpoint_id":action["checkpoint_id"]}}
    checkpoint = await investigator.graph.checkpointer.aget_tuple(config)
    if checkpoint is None:
        raise RuntimeError("Paused checkpoint is unavailable")
    writes = [jsonable(value) for task, channel, value in checkpoint.pending_writes or []
              if task == "00000000-0000-0000-0000-000000000000" and channel == "__resume__"]
    if len(writes) > 1:
        raise RuntimeError("Unexpected checkpoint resume writes")
    action["resume_marker"] = OracleStore.digest(writes) if writes else None
    return action


@asynccontextmanager
async def lifespan(app: FastAPI):
    for name in ('payloom.api', 'Agents.graph', 'Agents.oci_agents'):
        timing_logger = logging.getLogger(name)
        timing_logger.setLevel(logging.INFO)
        if not timing_logger.handlers:
            timing_logger.addHandler(logging.StreamHandler())
        timing_logger.propagate = False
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
    app.state.evidence_pool = evidence_pool
    lock_connection = None
    try:
        lock_connection = store.acquire_worker_lock()
        async with configured_investigator(policy=policy, on_progress=lambda node, status, state: progress(app, state.incident_id, node, status, state)) as investigator:
            app.state.investigator = investigator
            app.state.worker_wake = asyncio.Event()
            async with investigation_worker(app), proactive.oracle_consumer(app):
                yield
    finally:
        if lock_connection:
            lock_connection.rollback()
            lock_connection.close()
        evidence_pool.close()
        pool.close()


app = FastAPI(title="PayLoom Investigation API", version="1.0.0", lifespan=lifespan)
app.include_router(proactive.router)


def case_app(request):
    return getattr(request.state, "case_app", request.app)


def store(request):
    if not hasattr(request.app.state, "store"):
        raise HTTPException(503, detail="Service is not initialized")
    return request.app.state.store


def progress(app, investigation_id, node, status, state=None):
    stage = STAGES.get(node)
    if stage:
        item = {"stage":node, "status":status, "message":stage}
        if node == "skeptic" and status == "started" and state is not None:
            if any(h.supporting_event_ids for h in state.hypotheses):
                item["cited_finding"] = True
        app.state.store.publish_progress(investigation_id, item)


async def worker_db_call(fn, *args, **kwargs):
    """Keep the worker lock until an in-flight database operation finishes."""
    task = asyncio.create_task(asyncio.to_thread(fn, *args, **kwargs))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await task
        raise


@asynccontextmanager
async def investigation_worker(app, *, enable_monitoring=True):
    monitoring = app.state.monitoring = Monitoring.from_env() if enable_monitoring else None
    worker = asyncio.create_task(queue_worker(app))
    try:
        yield
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
        active = list(app.state.tasks.values())
        for task in active:
            task.cancel()
        await asyncio.gather(*active, return_exceptions=True)
        if monitoring:
            await monitoring.close()


async def queue_worker(app):
    """Run one investigation and one follow-up concurrently under the worker lock."""
    while True:
        app.state.worker_wake.clear()
        try:
            rows = await worker_db_call(app.state.store.recoverable)
            active_lanes = {getattr(task, 'payloom_lane', None) for task in app.state.tasks.values()}
            for row in rows:
                if row['id'] in app.state.tasks:
                    continue
                payload = json.loads(row['request']) if isinstance(row['request'], str) else row['request']
                lane = 'followup' if 'followup_explicit_time' in payload else 'investigation'
                if lane in active_lanes:
                    continue
                with tracing_context(enabled=False):
                    task = asyncio.create_task(run_record(app, row['id'], recovering=True))
                task.payloom_lane = lane
                app.state.tasks[row['id']] = task
                active_lanes.add(lane)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error("queue drain failed type=%s", type(exc).__name__)
        try:
            await asyncio.wait_for(app.state.worker_wake.wait(), timeout=5)
        except asyncio.TimeoutError:
            pass


def start_payload(st, row, investigation_id, principal):
    payload = json.loads(row["request"]) if isinstance(row["request"], str) else dict(row["request"])
    history = st.turns(investigation_id)
    previous = history[-2].get("state", {}) if len(history) > 1 else {}
    ids = [e.get("event_id") for e in previous.get("timeline", []) if isinstance(e, dict) and isinstance(e.get("event_id"), str)]
    decisions = []
    for turn in history[-4:-1]:
        state = turn.get('state') or {}
        review = state.get('review') or {}
        decision = review.get('decision')
        if decision in {'approved','rejected','changes_requested'}:
            runbook_id = (review.get('proposal_snapshot') or {}).get('id')
            if not isinstance(runbook_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', runbook_id):
                runbook_id = None
            decisions.append({'kind':'remediation', 'decision':decision, 'runbook_id':runbook_id})
        report_review = state.get('report_review') or {}
        decision = report_review.get('decision')
        if decision in {'approve','reject','edit_and_approve','confirm','cancel'}:
            decisions.append({'kind':'report', 'decision':decision, 'runbook_id':None})
    payload.update({"incident_id": investigation_id, "owner_id": principal,
                    "prior_questions": [turn["request"].get("question", "")[:1000] for turn in history[-4:-1]],
                    "prior_answers": [((turn.get('state') or {}).get('report') or {}).get('text', '')[:1200] for turn in history[-4:-1]],
                    "prior_context_event_ids": list(dict.fromkeys(ids))[:30], 'prior_human_decisions':decisions[-6:]})
    for turn in reversed(history[:-1]):
        state = turn.get('state') or {}
        if (turn.get('status') == 'completed' and state.get('retrieval_plan') and state.get('report')
                and state.get('answer_kind') != 'context' and not turn.get('request', {}).get('citation_lookup_id')):
            payload['incident_memory'] = {key: state.get(key) for key in
                ('retrieval_plan', 'timeline', 'report', 'report_review', 'hypotheses', 'skeptic_review', 'runbook', 'review', 'coverage', 'retrieval_warnings')}
            break
    return payload


def citation_target(question, state):
    """Recognize only explicit requests for one canonical source in the prior turn."""
    if not re.search(r'\b(citation|source|evidence|explain|show)\b', question, re.IGNORECASE):
        return None
    matches = set(re.findall(r'(?<![a-fA-F0-9])[a-fA-F0-9]{64}(?![a-fA-F0-9])', question))
    known = {item.get('event_id') for item in state.get('timeline', []) if isinstance(item, dict)}
    selected = matches & known
    return next(iter(selected)) if len(selected) == 1 and len(matches) == 1 and state.get('retrieval_plan') else None


async def resolve_citation_turn(app, row, request_payload):
    """Resolve the original record under the current dataset and authorized scope."""
    event_id = request_payload['citation_lookup_id']
    plan = Plan.model_validate(request_payload['citation_lookup_plan'])
    await worker_db_call(app.state.store.dataset, row['dataset_id'], os.getenv('PAYLOOM_DB_SCHEMA') or None,
                         pool=app.state.evidence_pool)
    events = await app.state.investigator.evidence.resolve(row['dataset_id'], [event_id], plan, app.state.policy)
    if len(events) != 1 or events[0].event_id != event_id or events[0].dataset_id != row['dataset_id']:
        raise ValueError('Citation is unavailable in scope')
    event = events[0]
    if event.service not in app.state.policy.services or not plan.window.start <= event.timestamp < plan.window.end:
        raise PermissionError('Citation is outside scope')
    for batch in evidence_batches(events):
        await app.state.investigator.guardrails.check(batch)
    text = f"Original record from {event.service} at {event.timestamp.isoformat()}: {event.message}"
    return {'status':'completed', 'retrieval_plan':plan.model_dump(mode='json'), 'timeline':[event.model_dump(mode='json')],
            'coverage':'unknown', 'retrieval_warnings':['This turn resolves one source record; it does not assess the full incident.'],
            'report':{'text':text, 'cited_event_ids':[event_id]}, 'report_id':str(uuid4()), 'answer_kind':'context', 'current_action':None}


async def recovery_decision(investigator, thread_id, pending):
    """Only replay when the original interrupt has no durable resume write."""
    checkpoint_id, interrupt_id = pending.get("checkpoint_id"), pending.get("interrupt_id")
    if not checkpoint_id or not interrupt_id:
        return "ambiguous", None
    config = {"configurable": {"thread_id": thread_id}}
    snapshot = await investigator.graph.aget_state(config)
    interrupts = getattr(snapshot, "interrupts", ()) or ()
    if interrupts:
        current_id = getattr(interrupts[0], "id", None)
        if current_id and current_id != interrupt_id:
            return "advanced", snapshot
    elif not getattr(snapshot, "next", ()) and (snapshot.values or {}).get("status") == "completed":
        return "advanced", snapshot
    current_checkpoint = (snapshot.config or {}).get("configurable", {}).get("checkpoint_id")
    if not interrupts or getattr(interrupts[0], "id", None) != interrupt_id or current_checkpoint != checkpoint_id:
        return "ambiguous", snapshot
    target = {"configurable": {"thread_id": thread_id, "checkpoint_id": checkpoint_id}}
    checkpoint = await investigator.graph.checkpointer.aget_tuple(target)
    if not checkpoint or "resume_marker" not in pending:
        return "ambiguous", snapshot
    writes = [jsonable(value) for task, channel, value in checkpoint.pending_writes or []
              if task == "00000000-0000-0000-0000-000000000000" and channel == "__resume__"]
    if len(writes) > 1:
        return "ambiguous", snapshot
    marker = OracleStore.digest(writes) if writes else None
    if marker == pending["resume_marker"]:
        return ("replay" if marker is None else "ambiguous"), snapshot
    if writes and writes[0] == jsonable(pending.get("answer")):
        return "continue", snapshot
    return "ambiguous", snapshot


async def run_record(app, investigation_id, recovering=False):
    st = app.state.store
    row = await worker_db_call(st.get, investigation_id)
    if not row or row["status"] not in {"queued", "investigating"}:
        app.state.tasks.pop(investigation_id, None)
        return
    monitoring = getattr(app.state, "monitoring", None)
    timings = [] if monitoring else None
    timing_token = stage_timings.set(timings)
    started = datetime.now(timezone.utc)
    outcome = None
    kind = "investigation"
    try:
        if getattr(app.state, "proactive", None):
            app = await asyncio.to_thread(proactive.runtime_for, app, row["dataset_id"])
        pending = json.loads(row["pending"]) if isinstance(row.get("pending"), str) else row.get("pending")
        if pending:
            kind = "resume"
        else:
            request_payload = json.loads(row['request']) if isinstance(row['request'], str) else row['request']
            if request_payload.get('citation_lookup_id'):
                kind = "source"
            elif 'followup_explicit_time' in request_payload:
                kind = "followup"
        decision = None
        if recovering and pending and row["status"] == "investigating":
            decision, prior = await recovery_decision(app.state.investigator, row["thread_id"], pending)
            if decision == "advanced":
                state = jsonable(prior.values)
                state["current_action"] = await capture_action(app.state.investigator, row["thread_id"], prior)
                outcome = graph_status(prior)
                await worker_db_call(st.finish_action, investigation_id, outcome, state)
                return
            if decision == "ambiguous":
                await worker_db_call(st.set_status, investigation_id, "recovery_required", error_code="ACTION_OUTCOME_UNKNOWN")
                await worker_db_call(st.append_event, investigation_id, "error", {"code":"ACTION_OUTCOME_UNKNOWN", "message":"Investigation requires recovery review"})
                outcome = "recovery_required"
                return
        await worker_db_call(st.set_status, investigation_id, "investigating")
        await worker_db_call(st.append_event, investigation_id, "status", {
            "status":"investigating", "message":"Applying decision" if pending else "Investigation started"
        })
        app.state.investigator.graph  # retain a clear dependency check before processing
        # The callback is attached per application graph; it emits only allowlisted stage labels.
        if pending:
            result = await app.state.investigator.continue_checkpoint(row["thread_id"]) if decision == "continue" else await app.state.investigator.resume(row["thread_id"], pending["answer"])
        elif kind == "source":
            with time_stage("source"):
                state = await resolve_citation_turn(app, row, request_payload)
            await worker_db_call(st.set_status, investigation_id, 'completed', state)
            await worker_db_call(st.append_event, investigation_id, 'status', {'status':'completed','message':'Source record resolved'})
            outcome = "completed"
            return
        elif recovering and row["status"] == "investigating":
            prior = await app.state.investigator.graph.aget_state({"configurable":{"thread_id":row["thread_id"]}})
            if prior.values:
                result = await app.state.investigator.continue_checkpoint(row["thread_id"])
            else:
                request_payload = await worker_db_call(start_payload, st, row, investigation_id, app.state.policy.principal_id)
                result = (await app.state.investigator.start(IncidentState.model_validate(request_payload), thread_id=row["thread_id"]))[1]
        else:
            request_payload = await worker_db_call(start_payload, st, row, investigation_id, app.state.policy.principal_id)
            request = IncidentState.model_validate(request_payload)
            result = await app.state.investigator.start(request, thread_id=row["thread_id"])
            result = result[1]
        snapshot = await app.state.investigator.graph.aget_state({"configurable":{"thread_id":row["thread_id"]}})
        state = jsonable(snapshot.values)
        state["current_action"] = await capture_action(app.state.investigator, row["thread_id"], snapshot)
        status = graph_status(snapshot)
        if pending:
            await worker_db_call(st.finish_action, investigation_id, status, state)
        else:
            await worker_db_call(st.set_status, investigation_id, status, state)
        if not pending:
            await worker_db_call(st.append_event, investigation_id, "status", {"status":status, "message":status.replace("_", " ").capitalize()})
        outcome = status
    except asyncio.CancelledError:
        outcome = None
        raise
    except Exception as exc:
        outcome = "failed"
        frames = traceback.extract_tb(exc.__traceback__)
        site = frames[-1] if frames else None
        logger.error("investigation execution failed id=%s type=%s function=%s line=%s", investigation_id,
                     type(exc).__name__, site.name if site else None, site.lineno if site else None)
        safe_code = execution_error_code(exc)
        try:
            snapshot = await app.state.investigator.graph.aget_state({"configurable":{"thread_id":row["thread_id"]}})
            await worker_db_call(st.set_status, investigation_id, "failed", jsonable(snapshot.values), safe_code)
        except Exception:
            await worker_db_call(st.set_status, investigation_id, "failed", error_code=safe_code)
        await worker_db_call(st.append_event, investigation_id, "error", {"code":safe_code, "message":"Investigation could not be completed"})
    finally:
        stage_timings.reset(timing_token)
        if monitoring and outcome in {"completed", "failed", "recovery_required", *INTERRUPT_STATUS.values()}:
            monitoring.record(kind, "paused" if outcome.startswith("awaiting_") else outcome, started, timings)
        app.state.tasks.pop(investigation_id, None)
        if hasattr(app.state, 'worker_wake'):
            app.state.worker_wake.set()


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
    started = time.monotonic()
    if request.method not in ("GET","HEAD","OPTIONS"):
        origin = request.headers.get("origin")
        if request.headers.get("sec-fetch-site") == "cross-site" or (origin and origin != f"{request.url.scheme}://{request.headers.get('host','')}"):
            return JSONResponse({"detail":"Same-origin request required"},status_code=403)
    path = request.url.path.split("/")
    if path[1:4] == ["api", "v1", "investigations"] and len(path) >= 5 and path[4]:
        record = await asyncio.to_thread(store(request).get, path[4])
        scoped = await asyncio.to_thread(visible_case_runtime, request.app, record, {}) if record else None
        if scoped is None:
            return JSONResponse({"detail": "Investigation unavailable"}, status_code=404)
        request.state.case_app = scoped
    response = await call_next(request)
    response.headers["X-Request-ID"] = request.state.request_id
    route = request.scope.get('route')
    logger.info('request id=%s method=%s route=%s status=%s elapsed_ms=%d', request.state.request_id,
                request.method, getattr(route, 'path', 'unknown'), response.status_code, (time.monotonic() - started) * 1000)
    return response


@app.get("/health")
async def health():
    return {"status":"ok"}


@app.get("/api/v1/monitoring/recent")
async def recent_monitoring(request: Request, hours: Literal["24", "168"] = "24"):
    monitoring = getattr(request.app.state, "monitoring", None)
    if monitoring is None:
        return {"configured": False, "runs": []}
    try:
        return {"configured": True, "runs": await monitoring.recent(int(hours))}
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        logger.warning("LangSmith monitoring query failed (%s)", type(exc).__name__)
        raise HTTPException(503, detail={"code": "MONITORING_UNAVAILABLE", "message": "Could not load runs from LangSmith. Try again shortly."}) from None


@app.get("/api/v1/investigation-config")
async def investigation_config(request: Request):
    policy = request.app.state.policy
    return {"dataset_id": next(iter(policy.dataset_ids)),
            "services": sorted(policy.services),
            "environment": next(iter(policy.environments)),
            "window": policy.permitted_window.model_dump(mode="json")}


def public_record(row):
    if not row:
        return None
    state = json.loads(row["state"]) if isinstance(row.get("state"), str) else row.get("state") or {}
    req = json.loads(row["request"]) if isinstance(row.get("request"), str) else row.get("request") or {}
    skeptic = state.get("skeptic_review") or {}
    action = state.get("current_action") or None
    if action and INTERRUPT_STATUS.get(action.get('type')) != row['status']:
        action = None
    outcome = "failed" if row["status"] == "failed" else ("supported" if skeptic.get("verdict") == "supported" else "insufficient_evidence") if row["status"] == "completed" else None
    return {"investigation_id":row["id"], "dataset_id":row["dataset_id"], "status":row["status"],
            "question":req.get("question", ""),
            "outcome":outcome,
            "revision":int(row["revision"]), "created_at":row["created_at"].isoformat(),
            "updated_at":row["updated_at"].isoformat(), "stage":(json.loads(row["progress"]) if isinstance(row.get("progress"), str) else row.get("progress") or {}).get("stage"),
            "progress_message":(json.loads(row["progress"]) if isinstance(row.get("progress"), str) else row.get("progress") or {}).get("message"), "requested_scope":{k:req.get(k) for k in ("incident_time", "timezone", "service_hint")},
            "effective_scope":state.get("retrieval_plan"), "coverage":{"status":state.get("coverage", "unknown"), "warnings":state.get("retrieval_warnings", [])},
            "clarification":state.get("clarification_question"), "hypotheses":state.get("hypotheses", []),
            "skeptic_review":state.get("skeptic_review"), "remediation":state.get("runbook"),
            "solution":state.get("human_solution"), "runbook_draft":state.get("runbook_draft"),
            "report":state.get("report"), "report_id":state.get("report_id"), "aggregate":state.get("aggregate"), "current_action":action, "error_code":row.get("error_code")}


@app.post("/api/v1/investigations", status_code=202)
async def create_investigation(body: StartRequest, request: Request, idempotency_key: str = Header(min_length=1, alias="Idempotency-Key")):
    if idempotency_key.startswith("auto:"):
        raise HTTPException(422, detail="Reserved idempotency key")
    return await enqueue_start(request.app, body, idempotency_key)


async def enqueue_start(app, body, idempotency_key, *, proactive=False):
    if body.dataset_id not in app.state.policy.dataset_ids:
        raise HTTPException(404, detail={"code":"NOT_FOUND", "message":"Dataset is unavailable"})
    environment = body.environment or next(iter(app.state.policy.environments))
    if environment not in app.state.policy.environments:
        raise HTTPException(422, detail={"code":"INVALID_ENVIRONMENT", "message":"Unsupported environment"})
    if body.service_hint and body.service_hint not in app.state.policy.services:
        raise HTTPException(422, detail={"code":"INVALID_SERVICE", "message":"Service is outside the configured investigation scope"})
    if body.incident_time and not (app.state.policy.permitted_window.start <= body.incident_time < app.state.policy.permitted_window.end):
        raise HTTPException(422, detail={"code":"INVALID_TIMESTAMP", "message":"Incident time is outside the READY dataset coverage"})
    payload = body.model_dump(mode="json") | {"environment":environment}
    if proactive:
        payload["ingestion_triggered"] = True
    st = app.state.store
    digest = OracleStore.digest(payload)
    replay = await asyncio.to_thread(st.lookup_idempotent, app.state.policy.principal_id, "create", idempotency_key, digest)
    if replay is not None:
        return replay
    await check_human_text_on(app, [body.question])
    inv_id, thread_id = str(uuid4()), str(uuid4())
    result = await asyncio.to_thread(st.create, investigation_id=inv_id, dataset_id=body.dataset_id, thread_id=thread_id,
        request_payload=payload, principal=app.state.policy.principal_id, idem_key=idempotency_key,
        body_hash=digest)
    inv_id = result["investigation_id"]
    replay = result.pop("_replay", False)
    if result.get("status") == "queued" and not replay and hasattr(app.state, "worker_wake"):
        app.state.worker_wake.set()
    return result


def _turn_within_policy(row, policy):
    """Historical reports and follow-ups may have used a wider operator scope."""
    body = row.get("request") or {}
    state = row.get("state") or {}
    if isinstance(body, str):
        body = json.loads(body)
    if isinstance(state, str):
        state = json.loads(state)
    for source in (body, state):
        if source.get("environment") and source["environment"] not in policy.environments:
            return False
        if source.get("service_hint") and source["service_hint"] not in policy.services:
            return False
        if source.get("owner_id") and source["owner_id"] != policy.principal_id:
            return False
        if stamp := source.get("incident_time"):
            stamp = datetime.fromisoformat(stamp)
            if stamp.utcoffset() is None or not policy.permitted_window.start <= stamp < policy.permitted_window.end:
                return False
    plan = state.get("retrieval_plan") or {}
    if not set(plan.get("services", [])) <= policy.services:
        return False
    if bounds := plan.get("window"):
        window = Window.model_validate(bounds)
        if window.start < policy.permitted_window.start or window.end > policy.permitted_window.end:
            return False
    return True


def visible_case_runtime(app, row, scopes):
    # Resolve each dataset once per list response. A configured default is valid
    # even with ingestion disabled. Additional snapshots require current feed membership.
    dataset = row["dataset_id"]
    if dataset not in scopes:
        try:
            scopes[dataset] = proactive.runtime_for(app, dataset)
        except (LookupError, ValueError):
            scopes[dataset] = None
        except RetrievalError as exc:
            if exc.code != "DATASET_UNAVAILABLE":
                raise
            scopes[dataset] = None
    scoped = scopes[dataset]
    if scoped is None:
        return None
    policy = scoped.state.policy
    try:
        if not _turn_within_policy(row, policy):
            return None
        body = row.get("request") or {}
        if isinstance(body, str):
            body = json.loads(body)
        if "followup_explicit_time" in body and any(
            not _turn_within_policy(turn, policy) for turn in app.state.store.turns(row["id"])
        ):
            return None
    except (TypeError, ValueError):
        return None
    return scoped


@app.get("/api/v1/investigations")
async def list_investigations(request: Request, limit: int = 50):
    def visible_rows():
        scopes = {}
        rows = store(request).list(max(1, min(limit, 100)))
        return [public_record(row) for row in rows if visible_case_runtime(request.app, row, scopes)]
    return {"items": await asyncio.to_thread(visible_rows)}


@app.get("/api/v1/investigations/{investigation_id}")
async def get_investigation(investigation_id: str, request: Request):
    st = store(request)
    row = await asyncio.to_thread(st.get, investigation_id)
    if not row:
        raise StoreError("NOT_FOUND", "Investigation not found")
    state = json.loads(row["state"]) if isinstance(row.get("state"), str) else row.get("state") or {}
    existing_action = state.get("current_action") or {}
    if row["status"] in INTERRUPT_STATUS.values() and (not existing_action.get("checkpoint_id") or not existing_action.get("interrupt_id") or "resume_marker" not in existing_action):
        try:
            snapshot = await case_app(request).state.investigator.graph.aget_state({"configurable":{"thread_id":row["thread_id"]}})
            action = await capture_action(case_app(request).state.investigator, row["thread_id"], snapshot)
            if action and graph_status(snapshot) == row["status"]:
                await asyncio.to_thread(st.restore_action, investigation_id, int(row["revision"]), row["status"], action)
                row = await asyncio.to_thread(st.get, investigation_id)
        except Exception:
            raise HTTPException(503, detail={"code":"CHECKPOINT_UNAVAILABLE", "message":"Review details are temporarily unavailable"}) from None
    return public_record(row)


@app.get("/api/v1/investigations/{investigation_id}/turns")
async def get_turns(investigation_id: str, request: Request):
    st = store(request)
    if not await asyncio.to_thread(st.get, investigation_id):
        raise StoreError("NOT_FOUND", "Investigation not found")
    items = []
    for turn in await asyncio.to_thread(st.turns, investigation_id):
        snapshot = safe_state(turn["state"])
        if turn['request'].get('citation_lookup_id'):
            snapshot['answer_kind'] = 'context'
        items.append({"turn_id": turn["turn_id"], "sequence": turn["sequence"],
                      "status": turn["status"], "question": turn["request"].get("question"),
                      "snapshot": snapshot, "created_at": turn["created_at"],
                      "updated_at": turn["updated_at"]})
    return {"items": items}


@app.post("/api/v1/investigations/{investigation_id}/turns", status_code=202)
async def create_turn(investigation_id: str, body: FollowupRequest, request: Request,
                      idempotency_key: str = Header(min_length=1, alias="Idempotency-Key")):
    st = store(request)
    row = await asyncio.to_thread(st.get, investigation_id)
    if not row:
        raise StoreError("NOT_FOUND", "Investigation not found")
    digest = OracleStore.digest(body.model_dump(mode="json"))
    replay = await asyncio.to_thread(st.lookup_idempotent, case_app(request).state.policy.principal_id, investigation_id + ':turn', idempotency_key, digest)
    if replay is not None:
        return replay
    previous = json.loads(row["request"]) if isinstance(row.get("request"), str) else row.get("request") or {}
    state = json.loads(row["state"]) if isinstance(row.get("state"), str) else row.get("state") or {}
    payload = {"dataset_id": row["dataset_id"], "environment": previous.get("environment"),
               "question": body.question, "incident_time": body.incident_time.isoformat() if body.incident_time else state.get("incident_time") or previous.get("incident_time"),
               "timezone": body.timezone or previous.get("timezone"), "service_hint": body.service_hint or previous.get("service_hint")}
    payload['followup_explicit_time'] = body.incident_time is not None
    payload['followup_explicit_service'] = body.service_hint is not None
    target = citation_target(body.question, state) if not (body.incident_time or body.service_hint) else None
    if target:
        payload['citation_lookup_id'] = target
        payload['citation_lookup_plan'] = state['retrieval_plan']
    if payload["service_hint"] and payload["service_hint"] not in case_app(request).state.policy.services:
        raise HTTPException(422, detail={"code":"INVALID_SERVICE", "message":"Service is outside the configured investigation scope"})
    if payload["incident_time"]:
        stamp = datetime.fromisoformat(payload["incident_time"])
        if not case_app(request).state.policy.permitted_window.start <= stamp < case_app(request).state.policy.permitted_window.end:
            raise HTTPException(422, detail={"code":"INVALID_TIMESTAMP", "message":"Incident time is outside the READY dataset coverage"})
    await check_human_text(request, [body.question])
    result = await asyncio.to_thread(st.create_turn, investigation_id=investigation_id, request_payload=payload,
                            principal=case_app(request).state.policy.principal_id, idem_key=idempotency_key,
                            body_hash=digest)
    replay = result.pop("_replay", False)
    if not replay and hasattr(request.app.state, "worker_wake"):
        request.app.state.worker_wake.set()
    return result


@app.get("/api/v1/investigations/{investigation_id}/evidence")
async def evidence(investigation_id: str, request: Request, cursor: str | None = None, limit: int = 50):
    row = await asyncio.to_thread(store(request).get, investigation_id)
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


@app.get("/api/v1/investigations/{investigation_id}/evidence/{event_id}")
async def source_evidence(investigation_id: str, event_id: str, request: Request, turn_id: str | None = None):
    st = store(request)
    row = await asyncio.to_thread(st.get, investigation_id)
    if not row:
        raise StoreError("NOT_FOUND", "Investigation not found")
    state = json.loads(row["state"]) if isinstance(row.get("state"), str) else row.get("state") or {}
    if turn_id is not None:
        turn = next(iter(await asyncio.to_thread(st.turns, investigation_id, turn_id)), None)
        if not turn:
            raise StoreError("NOT_FOUND", "Turn not found")
        state = turn["state"]
    if event_id not in {item.get("event_id") for item in state.get("timeline", [])} or not state.get("retrieval_plan"):
        raise StoreError("NOT_FOUND", "Evidence is unavailable in the current scope")
    try:
        await asyncio.to_thread(st.dataset, row["dataset_id"], os.getenv("PAYLOOM_DB_SCHEMA") or None, pool=request.app.state.evidence_pool)
        plan = Plan.model_validate(state["retrieval_plan"])
        evidence = await case_app(request).state.investigator.evidence.resolve(row["dataset_id"], [event_id], plan, case_app(request).state.policy)
        if len(evidence) != 1 or evidence[0].event_id != event_id or evidence[0].dataset_id != row["dataset_id"]:
            raise StoreError("NOT_FOUND", "Evidence is unavailable in the current scope")
        if evidence[0].service not in case_app(request).state.policy.services or not plan.window.start <= evidence[0].timestamp < plan.window.end:
            raise StoreError("NOT_FOUND", "Evidence is unavailable in the current scope")
        for batch in evidence_batches(evidence):
            await case_app(request).state.investigator.guardrails.check(batch)
        return {"investigation_id":investigation_id, "item":evidence[0].model_dump(mode="json")}
    except StoreError:
        raise
    except Exception:
        raise HTTPException(503, detail={"code":"EVIDENCE_UNAVAILABLE", "message":"Source evidence is temporarily unavailable"}) from None


@app.get("/api/v1/investigations/{investigation_id}/report")
async def get_report(investigation_id: str, request: Request):
    row = await asyncio.to_thread(store(request).get, investigation_id)
    if not row:
        raise StoreError("NOT_FOUND", "Investigation not found")
    state = json.loads(row["state"]) if row and row.get("state") else {}
    return {"investigation_id":investigation_id, "report_id":state.get("report_id"),
            "status":(state.get("report_review") or {}).get("decision", "draft") if state.get("report") else "not_started",
            "report":state.get("report"), "review":state.get("report_review")}


@app.get("/api/v1/investigations/{investigation_id}/report.pdf")
async def download_report(investigation_id: str, request: Request, turn_id: str | None = None):
    from Agents.policy import validate_plan
    from .report_pdf import render_report

    st = store(request)
    row = await asyncio.to_thread(st.get, investigation_id)
    if not row or row['dataset_id'] not in case_app(request).state.policy.dataset_ids:
        raise StoreError('NOT_FOUND', 'Investigation not found')
    history = await asyncio.to_thread(st.turns, investigation_id)
    eligible = [turn for turn in history if turn['state'].get('report') and turn['state'].get('answer_kind') != 'context'
                and not turn['request'].get('citation_lookup_id')]
    turn = next((item for item in eligible if item['turn_id'] == turn_id), None) if turn_id else (eligible[-1] if eligible else None)
    if not turn:
        raise StoreError('NOT_FOUND', 'Report not found')
    state = turn['state']
    try:
        plan = Plan.model_validate(state['retrieval_plan'])
        validate_plan(plan, case_app(request).state.policy)
        await asyncio.to_thread(st.dataset, row['dataset_id'], os.getenv('PAYLOOM_DB_SCHEMA') or None, pool=request.app.state.evidence_pool)
        ids = list(dict.fromkeys(event['event_id'] for event in state.get('timeline', [])))
        events = await case_app(request).state.investigator.evidence.resolve(row['dataset_id'], ids, plan, case_app(request).state.policy)
        if set(ids) != {event.event_id for event in events} or any(event.dataset_id != row['dataset_id'] or event.service not in case_app(request).state.policy.services or not plan.window.start <= event.timestamp < plan.window.end for event in events):
            raise ValueError('Report evidence cannot be resolved within scope')
        if not set(state['report'].get('cited_event_ids', [])) <= set(ids):
            raise ValueError('Report citations cannot be resolved')
        for batch in evidence_batches(events):
            await case_app(request).state.investigator.guardrails.check(batch)
        later = []
        for item in history:
            if item['sequence'] <= turn['sequence']:
                continue
            if item['state'].get('answer_kind') != 'context':
                break
            if item['status'] == 'completed':
                later.append(item)
        pdf = await asyncio.to_thread(render_report, turn, events, later)
    except Exception as exc:
        logger.warning('report generation failed type=%s', type(exc).__name__)
        raise HTTPException(503, detail={'code':'REPORT_UNAVAILABLE', 'message':'The report is temporarily unavailable'}) from None
    return Response(pdf, media_type='application/pdf', headers={'Content-Disposition':f'attachment; filename="PayLoom-incident-{turn["turn_id"]}.pdf"', 'Cache-Control':'no-store'})


@app.get("/api/v1/investigations/{investigation_id}/events")
async def events(investigation_id: str, request: Request, last_event_id: str | None = Header(None, alias="Last-Event-ID")):
    st = store(request)
    if not await asyncio.to_thread(st.get, investigation_id):
        raise HTTPException(404, detail={"code":"NOT_FOUND", "message":"Investigation not found"})
    try:
        offset = max(0, int(last_event_id or 0))
    except ValueError:
        offset = 0
    async def stream():
        nonlocal offset
        last = time.monotonic()
        while not await request.is_disconnected():
            batch = await asyncio.to_thread(st.events_after, investigation_id, offset)
            for item in batch:
                offset = item["id"]
                yield f"id: {offset}\nevent: {item['type']}\ndata: {json.dumps(item['data'], separators=(',', ':'))}\n\n"
                last = time.monotonic()
            if time.monotonic() - last >= 15:
                yield ": heartbeat\n\n"
                last = time.monotonic()
            await asyncio.sleep(1)
    return StreamingResponse(stream(), media_type="text/event-stream", headers={"Cache-Control":"no-cache", "X-Accel-Buffering":"no"})


async def check_human_text(request, values):
    await check_human_text_on(case_app(request), values)


async def check_human_text_on(app, values):
    try:
        for value in values:
            if isinstance(value, str) and value:
                reject_secret_exfiltration(value)
                await app.state.investigator.guardrails.check(value)
    except GuardrailRejected:
        raise HTTPException(422, detail={"code":"CONTENT_REJECTED", "message":"This text could not be accepted by the safety checks. Remove sensitive values or rephrase and try again."}) from None
    except Exception as exc:
        status = getattr(exc, "status", None)
        logger.warning("content validation failed error_type=%s service_status=%s",
                       type(exc).__name__, status if isinstance(status, int) else None)
        if status == 401:
            message = "OCI session authentication failed. Your text was not submitted. Refresh the OCI session and try again."
        elif status == 403:
            message = "OCI denied access to content validation. Your text was not submitted. Check the configured access permissions."
        elif status == 429:
            message = "OCI content validation is busy. Your text was not submitted. Wait a moment and try again."
        elif isinstance(status, int) and 500 <= status <= 599:
            message = "OCI content validation is temporarily unavailable. Your text was not submitted. Try again in a moment."
        else:
            message = "We couldn't check this text because content validation is unavailable. Your text was not submitted. Check the OCI connection and try again."
        raise HTTPException(503, detail={"code":"GUARDRAIL_UNAVAILABLE", "message":message}) from None


async def enqueue_action(request, investigation_id, route, body, answer, idem_key):
    payload = body.model_dump(mode="json")
    digest = OracleStore.digest(payload)
    st = store(request)
    replay = await asyncio.to_thread(st.lookup_idempotent, case_app(request).state.policy.principal_id, investigation_id + ':' + route, idem_key, digest)
    if replay is not None:
        return replay
    values = [answer] if isinstance(answer, str) else [answer.get(k) for k in ("comment", "text", "edited_text", "confirmation_runbook_id")]
    await check_human_text(request, values)
    result = await asyncio.to_thread(st.queue_action, investigation_id=investigation_id,
        expected_revision=body.expected_revision, route=route, answer=answer,
        principal=case_app(request).state.policy.principal_id, idem_key=idem_key,
        body_hash=digest)
    if result is not None and not result.pop("_replay", False) and hasattr(request.app.state, "worker_wake"):
        request.app.state.worker_wake.set()
    return result


def idempotency_header(value: str = Header(min_length=1, alias="Idempotency-Key")):
    return value


@app.post("/api/v1/investigations/{investigation_id}/clarifications", status_code=202)
async def clarify(investigation_id: str, body: ClarificationBody, request: Request, idempotency_key: str = Header(min_length=1, alias="Idempotency-Key")):
    return await enqueue_action(request, investigation_id, "clarification", body, body.response, idempotency_key)

@app.post("/api/v1/investigations/{investigation_id}/followup-decisions", status_code=202)
async def followup_decision(investigation_id: str, body: PublicationBody, request: Request, idempotency_key: str = Header(min_length=1, alias="Idempotency-Key")):
    if body.decision not in {"yes", "no"}:
        raise HTTPException(422, detail={"code":"INVALID_DECISION", "message":"Decision must be yes or no"})
    return await enqueue_action(request, investigation_id, "followup_consent", body, {"decision":body.decision}, idempotency_key)

@app.post("/api/v1/investigations/{investigation_id}/remediation-reviews", status_code=202)
async def remediation_review(investigation_id: str, body: RemediationBody, request: Request, idempotency_key: str = Header(min_length=1, alias="Idempotency-Key")):
    if body.decision not in {"approved", "rejected", "changes_requested"} or (body.decision == "changes_requested" and not (body.comment or "").strip()):
        raise HTTPException(422, detail={"code":"INVALID_REVIEW", "message":"Invalid remediation review"})
    return await enqueue_action(request, investigation_id, "remediation_review", body, body.model_dump(exclude={"expected_revision"}), idempotency_key)

@app.post("/api/v1/investigations/{investigation_id}/solutions", status_code=202)
async def solution(investigation_id: str, body: SolutionBody, request: Request, idempotency_key: str = Header(min_length=1, alias="Idempotency-Key")):
    if body.action not in {"provide", "skip"} or (body.action == "provide" and not (body.text or "").strip()):
        raise HTTPException(422, detail={"code":"INVALID_SOLUTION", "message":"Invalid solution response"})
    return await enqueue_action(request, investigation_id, "runbook_gap", body, body.model_dump(exclude={"expected_revision"}), idempotency_key)

@app.post("/api/v1/investigations/{investigation_id}/runbook-publications", status_code=202)
async def publish_runbook(investigation_id: str, body: PublicationBody, request: Request, idempotency_key: str = Header(min_length=1, alias="Idempotency-Key")):
    if body.decision not in {"approve", "reject"}:
        raise HTTPException(422, detail={"code":"INVALID_PUBLICATION_DECISION", "message":"Decision must be approve or reject"})
    return await enqueue_action(request, investigation_id, "runbook_publication", body, {"decision":body.decision}, idempotency_key)

@app.post("/api/v1/investigations/{investigation_id}/report-reviews", status_code=202)
async def report_review(investigation_id: str, body: ReportReviewBody, request: Request, idempotency_key: str = Header(min_length=1, alias="Idempotency-Key")):
    if body.decision not in {"approve", "edit_and_approve", "reject"} or (body.decision == "edit_and_approve" and not (body.edited_text or "").strip()):
        raise HTTPException(422, detail={"code":"INVALID_REVIEW", "message":"Invalid report review"})
    return await enqueue_action(request, investigation_id, "report_review", body, body.model_dump(exclude={"expected_revision"}, exclude_none=True), idempotency_key)

@app.post("/api/v1/investigations/{investigation_id}/report-confirmations", status_code=202)
async def report_confirmation(investigation_id: str, body: ConfirmationBody, request: Request, idempotency_key: str = Header(min_length=1, alias="Idempotency-Key")):
    if body.decision not in {"confirm", "cancel"}:
        raise HTTPException(422, detail={"code":"INVALID_CONFIRMATION", "message":"Decision must be confirm or cancel"})
    return await enqueue_action(request, investigation_id, "confirm_report_edit", body, body.model_dump(exclude={"expected_revision"}), idempotency_key)


ui_dist = Path(__file__).resolve().parents[1] / "UI" / "dist"
if (ui_dist / "v1.html").is_file():
    @app.get("/", include_in_schema=False)
    async def workspace():
        return FileResponse(ui_dist / "v1.html")

    app.mount("/", StaticFiles(directory=ui_dist), name="workspace-assets")


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("API.app:app", host="0.0.0.0", port=int(os.getenv("PORT", "8000")))
