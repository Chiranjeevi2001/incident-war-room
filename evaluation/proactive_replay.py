"""Serve the checked-in PayLoom UI, actual graph API, and a bounded synthetic ingestion replay on loopback.

Example: python -m evaluation.proactive_replay --events replay-events.jsonl --directory private-replay
Add --wait-for-ready to publish after the local file private-replay/publish-ready appears.
The optional --scores file must contain real Oracle shadow predictions for these held-out windows.
"""
import argparse
import asyncio
from contextlib import asynccontextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
from types import SimpleNamespace

import aiosqlite
from fastapi import FastAPI
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.responses import JSONResponse

from API import app as graph_api
from API.local_chat import create_app as manual_app
from API.proactive import dispatch_one, score_pending
from API.proactive_store import Inbox, now
from Agents import models
from Agents.models import Window
from Agents.service import Investigator
from Application.investigation_evidence import FIXTURE, RoomEvidence
from Application.proactive_rules import build_windows, instant
from Application.proactive_svm import FEATURE_VERSION, FEATURES, heldout_inputs_digest, unavailable
from evaluation.replay_graph import ReplayEvidence, ReplayGuard, ReplayRoles
from evaluation.replay_sqlite import SQLiteStore
from evaluation.proactive_sample import intervals, sample_records
from syntheticDataGenerator.payloom.events import SERVICES



def replay_records(path):
    if path:
        with path.open() as source:
            for line in source:
                yield json.loads(line)
        return
    yield from sample_records()


def replay_snapshot(span, rows, started):
    coverage = [span.model_dump(mode='json')]
    digest = sha256()
    for row in sorted(rows, key=lambda item: item['event_id']):
        digest.update(json.dumps(row, sort_keys=True, separators=(',', ':')).encode())
    return dict(dataset_id=digest.hexdigest(), records=rows, coverage=coverage,
                services=list(SERVICES), window=span, ingested_at=started,
                windows=build_windows(rows, coverage=coverage, services=SERVICES))


def overlapping_checkout_snapshot(original):
    # Reingest a complete two-minute slice, preserving immutable source event IDs.
    flagged = next((window for window in original['windows']
                    if 'checkout_availability' in window['rule_families'] and window['coverage'] == 'observed'), None)
    if flagged is None:
        raise ValueError('The reuse example requires an observed night checkout spike')
    span = Window(start=flagged['start'], end=flagged['end'])
    rows = [row for row in original['records'] if span.start <= instant(row['record']['timestamp']) < span.end]
    overlap = replay_snapshot(span, rows, now())
    # Saved Oracle scores are valid only for exactly the same input features and coverage.
    original_windows = [w for w in original['windows'] if w['start'] == flagged['start']]
    if overlap['dataset_id'] == original['dataset_id'] or heldout_inputs_digest(overlap['windows']) != heldout_inputs_digest(original_windows):
        raise ValueError('The reuse example requires a distinct slice of the original detector inputs')
    return overlap


def read_snapshots(path):
    started = now()
    slices = [Window(**interval) for interval in intervals()]
    groups = [[] for _ in slices]
    for row in replay_records(path):
        stamp = instant(row['record']['timestamp'])
        for span, group in zip(slices,groups):
            if span.start <= stamp < span.end:
                group.append(row)
                break
    snapshots = []
    for span, rows in zip(slices,groups):
        if not rows:
            raise ValueError('The replay is missing a required held-out slice')
        snapshots.append(replay_snapshot(span, rows, started))
    return snapshots


def score_reader(path, snapshots):
    if path is None:
        return lambda windows: [unavailable(None, 'oracle_scores_not_supplied') for _ in windows]
    artifact = json.loads(path.read_text())
    if (artifact.get('training_day_ist') != '2026-10-13' or not str(artifact.get('model', '')).startswith('PLSVM_')
            or artifact.get('feature_version') != FEATURE_VERSION or artifact.get('features') != list(FEATURES)):
        raise ValueError('Expected an Oracle model receipt from the earlier healthy training day')
    matrix = [w for snap in snapshots for w in snap['windows']]
    if artifact.get('heldout_inputs_sha256') != heldout_inputs_digest(matrix):
        raise ValueError('Oracle receipt and held-out replay input counts differ')
    by_key = {(instant(w['start']),w['service']):w for w in artifact['windows']}
    expected = {(instant(w['start']), w['service']) for s in snapshots for w in s['windows']}
    if len(by_key) != len(artifact['windows']) or by_key.keys() != expected:
        raise ValueError('Oracle receipt does not cover the held-out replay windows exactly')
    def score(windows):
        return [{k: by_key[(instant(w['start']),w['service'])][k] for k in ('model','score','reason','verdict')} for w in windows]
    return score


class ReplayStore(SQLiteStore):
    def __init__(self, path, snapshots):
        super().__init__(path)
        self.datasets = {s['dataset_id']:SimpleNamespace(dataset_id=s['dataset_id'], services=s['services'], window=s['window']) for s in snapshots}

    def dataset(self, dataset_id, schema=None, pool=None):
        if dataset_id not in self.datasets:
            raise LookupError('Unknown synthetic replay snapshot')
        return self.datasets[dataset_id]


def create_app(events, directory, scores=None, wait_for_ready=False, with_overlap=False, gemini_analyst=False,
               *, langsmith_monitoring=False):
    snapshots = read_snapshots(events)
    if gemini_analyst:
        from evaluation.proactive_gemini import verify_synthetic_snapshots
        verify_synthetic_snapshots(snapshots)
    score = score_reader(scores, snapshots)
    overlap = overlapping_checkout_snapshot(snapshots[0]) if with_overlap else None
    datasets = [*snapshots, overlap] if overlap else snapshots
    app = FastAPI(title='Local synthetic PayLoom replay', docs_url=None, redoc_url=None, openapi_url=None,
                  exception_handlers=graph_api.app.exception_handlers, middleware=list(graph_api.app.user_middleware))
    # Reuse the original HTTP handlers. The manual chat owns the static root in this demo.
    app.router.routes.extend(r for r in graph_api.app.router.routes
                             if getattr(r, 'name', None) not in ('workspace', 'workspace-assets'))
    root = Path(__file__).resolve().parents[1]
    manual = manual_app(data_dir=directory/'manual', ui_dir=root/'UI'/'dist',
                        evidence=RoomEvidence(json.loads(FIXTURE.read_text()), excerpt=True))
    app.mount('/', manual)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=['localhost','127.0.0.1'])
    @app.middleware('http')
    async def loopback_origin(request, call_next):
        if request.method not in ('GET','HEAD','OPTIONS'):
            origin = request.headers.get('origin')
            if request.headers.get('sec-fetch-site') == 'cross-site' or origin and origin != f'{request.url.scheme}://{request.headers.get("host","")}':
                return JSONResponse({'detail':'Same-origin request required'}, status_code=403)
        return await call_next(request)

    @asynccontextmanager
    async def lifespan(_):
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        if directory.stat().st_uid != os.getuid() or directory.stat().st_mode & 0o077:
            raise ValueError('Choose a private owned replay directory')
        store = ReplayStore(directory/'graph.sqlite3', datasets)
        store.initialize()
        inbox = Inbox(directory/'inbox','october-seed42','replay')
        first = store.dataset(snapshots[0]['dataset_id'])
        policy = graph_api.make_policy(first)
        evidence = ReplayEvidence(datasets)
        if gemini_analyst:
            from evaluation.proactive_gemini import GeminiReplayRoles, oci_chat
            roles = GeminiReplayRoles(evidence, oci_chat())
            app.state.gemini_calls = roles.receipts
        else:
            roles = ReplayRoles(evidence)
            app.state.gemini_calls = []
        app.state.replay_role_calls = roles.calls
        app.state.policy, app.state.store, app.state.proactive = policy, store, inbox
        app.state.proactive_feed = SimpleNamespace(environment=next(iter(policy.environments)),services=tuple(SERVICES))
        app.state.worker_wake, app.state.tasks, app.state.evidence_pool = asyncio.Event(), {}, None
        serial = JsonPlusSerializer(allowed_msgpack_modules=[('Agents.models', k) for k,v in vars(models).items()
                                                             if isinstance(v,type) and v.__module__ == models.__name__])
        async with aiosqlite.connect(directory/'checkpoints.sqlite3') as conn:
            saver = AsyncSqliteSaver(conn, serde=serial)
            await saver.setup()
            app.state.investigator = Investigator(policy=policy,guardrails=ReplayGuard(),evidence=evidence,processing=evidence,
                agent=roles,checkpointer=saver,on_progress=lambda node,status,state:graph_api.progress(app,state.incident_id,node,status,state))
            async def publish():
                while wait_for_ready and not (directory/'publish-ready').exists():
                    await asyncio.sleep(0.2)
                for s in snapshots:
                    await asyncio.to_thread(inbox.project, dict(s,ready_at=now()))
                if overlap:
                    # The first ingestion has already opened its investigations before the second arrives.
                    while await dispatch_one(app, inbox):
                        pass
                    await asyncio.to_thread(inbox.project, dict(overlap, ready_at=now()))
                while await asyncio.to_thread(score_pending, inbox, score):
                    pass
                while True:
                    await dispatch_one(app, inbox)
                    await asyncio.sleep(0.2)
            async with manual.router.lifespan_context(manual), graph_api.investigation_worker(app, enable_monitoring=langsmith_monitoring):
                publisher = asyncio.create_task(publish())
                try:
                    yield
                finally:
                    publisher.cancel()
                    await asyncio.gather(publisher, return_exceptions=True)
    app.router.lifespan_context = lifespan
    return app


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--events', type=Path, help='Normalized JSONL or omit to regenerate synthetic seed 42 locally')
    parser.add_argument('--directory', required=True, type=Path)
    parser.add_argument('--scores', type=Path)
    parser.add_argument('--port', type=int, default=18783)
    parser.add_argument('--wait-for-ready', action='store_true')
    parser.add_argument('--with-overlap', action='store_true',
                        help='Reingest the night spike in a second two-minute snapshot to demonstrate case reuse')
    parser.add_argument('--gemini-analyst', action='store_true',
                        help='Use OCI Gemini for Analyst on the two October seed-42 synthetic spike cases')
    parser.add_argument('--langsmith-monitoring', action='store_true',
                        help='Send stage timing and outcome metadata to the configured LangSmith project')
    args = parser.parse_args()
    os.umask(0o077)
    import uvicorn
    app = create_app(args.events, args.directory, args.scores, args.wait_for_ready, args.with_overlap, args.gemini_analyst,
                     langsmith_monitoring=args.langsmith_monitoring)
    uvicorn.run(app,host='127.0.0.1',port=args.port,access_log=False)


if __name__ == '__main__':
    main()
