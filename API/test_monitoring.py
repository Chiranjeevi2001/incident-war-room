import asyncio
import json
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx

from Agents.graph import instrument_node
from .app import app, run_record
from .monitoring import Monitoring


def test_worker_sends_only_timing_metadata_and_dashboard_reads_it(monkeypatch):
    project_id = str(uuid4())
    uploads = []

    def langsmith(request):
        if request.url.path == "/api/v1/agents/payloom":
            return httpx.Response(200, json={"environments": [
                {"environment": "LOCAL", "tracer_session_id": project_id},
            ]})
        if request.url.path == "/runs":
            uploads.append(json.loads(request.content))
            return httpx.Response(202)
        assert request.url.path == "/api/v2/runs/query"
        query = json.loads(request.content)
        assert query["project_ids"] == [project_id]
        assert query["selects"] == ["ID", "START_TIME", "END_TIME", "EXTRA"]
        return httpx.Response(200, json={"items": uploads})

    class Store:
        def get(self, _):
            return {"status": "queued", "thread_id": "private-thread", "request": {},
                    "pending": {"answer": "private answer"}}

        def set_status(self, *args, **kwargs):
            pass

        def append_event(self, *args):
            pass

        def finish_action(self, *args):
            pass

    async def analyze(_):
        return {"report": "private report"}

    async def resume(_, answer):
        return await instrument_node("analyst", analyze)({"answer": answer})

    async def run():
        cloud = httpx.AsyncClient(base_url="https://example.test", transport=httpx.MockTransport(langsmith))
        monitoring = Monitoring(cloud, "payloom", "local")
        snapshot = SimpleNamespace(values={"status": "completed"}, interrupts=[])
        investigator = SimpleNamespace(resume=resume, graph=SimpleNamespace(aget_state=AsyncMock(return_value=snapshot)))
        fixture = SimpleNamespace(state=SimpleNamespace(store=Store(), tasks={}, investigator=investigator, monitoring=monitoring))
        try:
            await run_record(fixture, "private-investigation-id")
            await asyncio.wait_for(monitoring.queue.join(), 1)
            assert len(uploads) == 1
            record = uploads[0]
            assert record["session_id"] == project_id
            assert record["inputs"] == record["outputs"] == {}
            assert "private" not in json.dumps(record)
            assert record["extra"]["metadata"]["kind"] == "resume"
            assert record["extra"]["metadata"]["stages"][0]["name"] == "analyst"

            started = datetime.now(timezone.utc)
            monitoring.record("investigation", "failed", started, [
                {"name": "retrieve", "status": "failed", "duration_ms": 155, "details": "private exception"},
            ])
            await asyncio.wait_for(monitoring.queue.join(), 1)
            assert uploads[1]["error"] == "Investigation failed"
            assert "private" not in json.dumps(uploads[1])

            monkeypatch.setattr(app.state, "monitoring", monitoring, raising=False)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                response = await client.get("/api/v1/monitoring/recent?hours=168")
                assert response.status_code == 200
                body = response.json()
                assert body["configured"]
                assert [run["status"] for run in body["runs"]] == ["failed", "completed"]
                assert body["runs"][0]["stages"][0]["duration_ms"] == 155
                assert "private" not in response.text
        finally:
            await monitoring.close()

    asyncio.run(run())
