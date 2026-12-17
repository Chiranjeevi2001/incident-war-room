"""Send and query PayLoom execution metadata through LangSmith."""

import asyncio
import logging
import os
from datetime import datetime, timedelta, timezone
from urllib.parse import quote
from uuid import UUID, uuid4

import httpx


logger = logging.getLogger(__name__)
RUN_NAME = "PayLoom investigation"
RUN_LIMIT = 24
STAGE_LABELS = {
    "guard": "Request validation", "commander": "Investigation planning",
    "retrieve": "Evidence retrieval", "rank": "Evidence ranking", "timeline": "Timeline construction",
    "summarize_count": "Impact measurement", "analyst": "Incident analysis", "skeptic": "Finding verification",
    "retry": "Search retry", "runbook": "Runbook matching", "review": "Remediation review",
    "gap": "Solution review", "draft": "Runbook publication review", "scribe": "Report drafting",
    "report_review": "Report review", "clarify": "Incident clarification", "followup_route": "Follow-up routing",
    "followup_consent": "Follow-up review", "followup_answer": "Follow-up answer", "source": "Source lookup",
}
RUN_STATUSES = {"completed", "paused", "failed", "recovery_required"}
STAGE_STATUSES = {"completed", "paused", "failed"}
RUN_KINDS = {"investigation", "followup", "resume", "source"}


def stage_fields(stages):
    return [
        {"name": stage["name"], "status": stage["status"], "duration_ms": stage["duration_ms"]}
        for stage in stages if isinstance(stage, dict) and stage.get("name") in STAGE_LABELS
        and stage.get("status") in STAGE_STATUSES and type(stage.get("duration_ms")) is int
        and stage["duration_ms"] >= 0
    ]


def run_payload(kind, status, started, ended, stages):
    run_id = uuid4()
    return {
        "id": str(run_id), "trace_id": str(run_id), "name": RUN_NAME, "run_type": "chain",
        "start_time": started.isoformat(), "end_time": ended.isoformat(),
        "dotted_order": started.strftime("%Y%m%dT%H%M%S%fZ") + str(run_id),
        "inputs": {}, "outputs": {}, "error": "Investigation failed" if status == "failed" else None,
        "extra": {"metadata": {"kind": kind, "outcome": status, "stages": stage_fields(stages)}},
    }


def dashboard_row(run):
    metadata = (run.get("extra") or {}).get("metadata") or {}
    started = datetime.fromisoformat(run["start_time"])
    ended = datetime.fromisoformat(run["end_time"])
    status, kind = metadata.get("outcome"), metadata.get("kind")
    if status not in RUN_STATUSES or kind not in RUN_KINDS:
        return None
    return {
        "id": str(UUID(run["id"])), "started_at": started.isoformat(), "kind": kind, "status": status,
        "duration_ms": max(0, round((ended - started).total_seconds() * 1000)),
        "stages": [stage | {"label": STAGE_LABELS[stage["name"]]} for stage in stage_fields(metadata.get("stages") or [])],
    }


class Monitoring:
    @classmethod
    def from_env(cls):
        key, agent = os.getenv("LANGSMITH_API_KEY"), os.getenv("LANGSMITH_AGENT_ID")
        if not key or not agent:
            return None
        endpoint = os.getenv("LANGSMITH_ENDPOINT") or "https://api.smith.langchain.com"
        try:
            url = httpx.URL(endpoint)
        except httpx.InvalidURL:
            logger.warning("LangSmith monitoring endpoint is invalid")
            return None
        if url.scheme != "https" or not url.host or url.userinfo or url.query or url.fragment:
            return None
        headers = {"X-Api-Key": key}
        if workspace := os.getenv("LANGSMITH_WORKSPACE_ID"):
            headers["X-Tenant-Id"] = workspace
        client = httpx.AsyncClient(base_url=url, headers=headers, timeout=8, follow_redirects=False)
        return cls(client, agent, os.getenv("LANGSMITH_AGENT_ENVIRONMENT", "local"))

    def __init__(self, client, agent, environment):
        self.client = client
        self.agent = agent
        self.environment = environment.upper()
        self.project_id = None
        self.project_lock = asyncio.Lock()
        self.queue = asyncio.Queue(maxsize=64)
        self.worker = asyncio.create_task(self.publish_runs())

    async def project(self):
        async with self.project_lock:
            if self.project_id is None:
                response = await self.client.get(f"api/v1/agents/{quote(self.agent, safe='')}")
                response.raise_for_status()
                for item in response.json()["environments"]:
                    if item["environment"] == self.environment:
                        self.project_id = str(UUID(item["tracer_session_id"]))
                        break
                if self.project_id is None:
                    raise ValueError("Tracing environment unavailable")
            return self.project_id

    def record(self, kind, status, started, stages):
        try:
            self.queue.put_nowait(run_payload(kind, status, started, datetime.now(timezone.utc), stages))
        except asyncio.QueueFull:
            logger.warning("LangSmith monitoring queue is full")

    async def publish_runs(self):
        while True:
            run = await self.queue.get()
            try:
                response = await self.client.post("runs", json=run | {"session_id": await self.project()})
                response.raise_for_status()
            except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
                logger.warning("LangSmith trace delivery failed (%s)", type(exc).__name__)
            finally:
                self.queue.task_done()

    async def recent(self, hours):
        response = await self.client.post("api/v2/runs/query", json={
            "project_ids": [await self.project()], "is_root": True, "filter": f'eq(name, "{RUN_NAME}")',
            "min_start_time": (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat(),
            "selects": ["ID", "START_TIME", "END_TIME", "EXTRA"], "limit": RUN_LIMIT,
        })
        response.raise_for_status()
        rows = [row for run in response.json()["items"] if (row := dashboard_row(run)) is not None]
        return sorted(rows, key=lambda row: row["started_at"], reverse=True)[:RUN_LIMIT]

    async def close(self):
        try:
            await asyncio.wait_for(self.queue.join(), timeout=3)
        except TimeoutError:
            logger.warning("LangSmith monitoring shutdown left undelivered traces")
        finally:
            self.worker.cancel()
            await asyncio.gather(self.worker, return_exceptions=True)
            await self.client.aclose()
