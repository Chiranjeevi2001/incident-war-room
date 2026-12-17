"""Consume authorized READY receipts and enqueue rule-qualified cases in the existing graph."""
import asyncio
from contextlib import asynccontextmanager
from datetime import datetime
import logging
import os
from pathlib import Path
from types import SimpleNamespace

from fastapi import APIRouter, HTTPException, Query, Request, Response
from starlette.datastructures import State

from API.daily_upload_receipt import receipt_history, scheduled_upload
from API.proactive_store import Inbox, as_utc
from Application.proactive_svm import OracleShadowScorer, unavailable

router = APIRouter()
log = logging.getLogger(__name__)


def score_pending(inbox, score):
    batch = inbox.next_windows()
    if not batch:
        return 0
    results = score([window for _,window in batch])
    inbox.set_scores(batch, results)
    return len(batch)


def runtime_for(app, dataset):
    """Additional evidence scopes must have a verified receipt in the current feed."""
    if dataset in app.state.policy.dataset_ids:
        return app
    inbox = getattr(app.state, "proactive", None)
    feed = getattr(app.state, "proactive_feed", None)
    if not inbox or not feed or not inbox.contains(dataset):
        raise LookupError("Dataset unavailable in the configured feed")
    from API.app import make_policy
    info = app.state.store.dataset(dataset, os.getenv("PAYLOOM_DB_SCHEMA") or None, pool=app.state.evidence_pool)
    policy = make_policy(info)
    if feed.environment not in policy.environments or not set(info.services) <= set(feed.services):
        raise LookupError("Dataset outside authorized feed")
    state = State(dict(app.state._state))
    state.policy = policy
    state.investigator = app.state.investigator.for_policy(policy)
    return SimpleNamespace(state=state)


async def dispatch_one(app, inbox):
    from API.app import StartRequest, enqueue_start
    row = await asyncio.to_thread(inbox.next_start)
    if not row:
        return False
    import json
    episode = json.loads(row["episode"])
    start, family = row["start"], row["family"]
    questions = {"checkout_availability":"Why did checkout availability deteriorate and gateway timeouts increase?",
                 "checkout_latency":"Why did checkout latency rise?"}
    try:
        scope = await asyncio.to_thread(runtime_for, app, row["dataset"])
        body = StartRequest(question=questions[family],dataset_id=row["dataset"],incident_time=start,
                            timezone="Asia/Kolkata",service_hint=episode["service"],
                            environment=next(iter(scope.state.policy.environments)))
        receipt = await enqueue_start(scope, body, "auto:"+row["id"], proactive=True)
    except (LookupError, HTTPException) as exc:
        state = "waiting_for_evidence" if isinstance(exc,LookupError) or exc.status_code in (404,422) else "retrying"
        await asyncio.to_thread(inbox.start_result,row["id"],status=state)
    except Exception as exc:
        log.warning("Proactive start deferred type=%s",type(exc).__name__)
        await asyncio.to_thread(inbox.start_result,row["id"])
    else:
        await asyncio.to_thread(inbox.start_result,row["id"],receipt["investigation_id"])
    return True


@router.get("/api/v1/proactive/daily-upload")
def daily_upload(response: Response):
    response.headers["Cache-Control"] = "no-store"
    return scheduled_upload()


@router.get("/api/v1/proactive/daily-upload/history")
def daily_upload_history(response: Response, limit: int = Query(20, ge=1, le=100),
                         cursor: str | None = Query(None, pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}:[1-9][0-9]{0,8}$")):
    response.headers["Cache-Control"] = "no-store"
    try:
        return receipt_history(limit, cursor)
    except LookupError:
        raise HTTPException(422, "Invalid upload history cursor")


@router.get("/api/v1/proactive/overview")
async def proactive_overview(request: Request):
    inbox = getattr(request.app.state, "proactive", None)
    if inbox is None:
        return dict(available=False, mode="disabled", runs=[], signals=[])
    return await asyncio.to_thread(inbox.overview)


@router.get("/api/v1/proactive")
async def proactive_page(request: Request, start: datetime | None = None, end: datetime | None = None,
                         service: str | None = None, rule: str | None = None, shadow: str | None = None,
                         limit: int = Query(100,ge=1,le=500), offset: int = Query(0,ge=0),
                         case_id: str | None = Query(None,pattern="^[0-9a-f]{64}$")):
    inbox = getattr(request.app.state, "proactive", None)
    if inbox is None:
        return dict(available=False,mode="disabled",cases=[],windows=[],window_total=0,rules_flagged=0,shadow_flagged=0)
    if (any(d and d.utcoffset() is None for d in (start,end)) or (start and end and end<=start)
            or rule not in (None,"flagged","clear","unknown") or shadow not in (None,"flagged","normal","unavailable")):
        raise HTTPException(422, "Invalid detector filter or window")
    page = await asyncio.to_thread(inbox.page,as_utc(start.isoformat()) if start else None,
                                  as_utc(end.isoformat()) if end else None,service,rule,shadow,limit,offset,case_id)
    store = request.app.state.store
    ids = [c["investigation_id"] for c in page["cases"] if c["investigation_id"]]
    if ids:
        statuses = await asyncio.to_thread(store.case_statuses, ids)
        for case in page["cases"]:
            item = statuses.get(case["investigation_id"])
            if item and item[0] == case["dataset_id"]:
                case["status"] = item[1]
                case.update(zip(("queued_at", "first_finding_at", "review_at"), item[2:]))
    return page


@asynccontextmanager
async def oracle_consumer(app):
    from RAG.ingestion.proactive_feed import configured_feed, read_pending, acknowledge
    feed = configured_feed()
    if not feed:
        yield
        return
    if feed.environment not in app.state.policy.environments:
        raise RuntimeError("Proactive feed environment must match the authorized graph environment")
    allowed = os.getenv("PAYLOOM_ALLOWED_SERVICES")
    if allowed and not set(feed.services) <= set(allowed.split(",")):
        raise RuntimeError("Proactive feed services exceed the operator's configured scope")
    inbox = Inbox(Path(os.getenv("PAYLOOM_PROACTIVE_DIR","var/proactive")),feed.feed_id,"ingestion")
    app.state.proactive, app.state.proactive_feed = inbox, feed
    dispatch_mode = os.getenv("PAYLOOM_PROACTIVE_DISPATCH", "enabled").strip().lower()
    if dispatch_mode not in {"enabled", "paused"}:
        raise ValueError("Expected PAYLOOM_PROACTIVE_DISPATCH to be enabled or paused")
    schema = os.getenv("PAYLOOM_DB_SCHEMA") or None
    def receive():
        with app.state.evidence_pool.acquire() as conn:
            for r in read_pending(conn,feed,limit=1,schema=schema):
                inbox.project(r)
                acknowledge(conn,feed,r["dataset_id"],schema=schema)
    def score(windows):
        name = os.getenv("PAYLOOM_SVM_MODEL")
        if not name:
            return [unavailable(None,"no_configured_model") for _ in windows]
        if os.getenv("PAYLOOM_SVM_DB_USER"):
            from RAG.ingestion.proactive_shadow import connect_shadow
            with connect_shadow() as conn:
                return OracleShadowScorer(conn,name).score_windows(windows)
        with app.state.evidence_pool.acquire() as conn:
            return OracleShadowScorer(conn,name).score_windows(windows)
    async def pump():
        from API.app import worker_db_call
        while True:
            try:
                await worker_db_call(receive)
            except Exception as exc:
                log.warning("Proactive receipt read deferred type=%s",type(exc).__name__)
            try:
                if dispatch_mode == "enabled":
                    await dispatch_one(app,inbox)
            except Exception as exc:
                log.warning("Proactive dispatch deferred type=%s", type(exc).__name__)
            await asyncio.sleep(3)
    async def observe():
        from API.app import worker_db_call
        while True:
            try:
                scored = await worker_db_call(score_pending,inbox,score)
            except Exception as exc:
                log.warning("Shadow scoring deferred type=%s",type(exc).__name__)
                scored = 0
            await asyncio.sleep(0.1 if scored else 5)
    tasks = [asyncio.create_task(f()) for f in (pump,observe)]
    try:
        yield
    finally:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks,return_exceptions=True)
