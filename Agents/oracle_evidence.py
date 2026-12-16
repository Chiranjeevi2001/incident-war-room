"""Bridge the graph to the shared, scope-checked retrieval implementation."""
import asyncio
import json
from pathlib import Path

from RAG.retrieval.cloud import OCIModels
from RAG.retrieval.models import RetrievalContext, TimeWindow
from RAG.retrieval.oracle import OracleEvidenceStore
from RAG.retrieval.pipeline import _events, search_chunks

from .models import Chunk, Event, EvidenceBatch
from .policy import validate_plan


class OracleEvidence:
    def __init__(self, pool, embedding_client, compartment_id, *, region=None, schema=None,
                 store=None, models=None):
        self.store = store or OracleEvidenceStore(pool, schema=schema)
        self.models = models or OCIModels(embedding_client, compartment_id, region)
        path = Path(__file__).resolve().parents[1] / "syntheticDataGenerator/data/service_map.json"
        self.service_map = {name: value["calls"] for name, value in json.loads(path.read_text())["services"].items()}

    def _context(self, policy):
        return RetrievalContext(store=self.store, ai=self.models, principal_id=policy.principal_id,
            allowed_datasets=policy.dataset_ids, allowed_services=policy.services,
            permitted_window=TimeWindow.model_validate(policy.permitted_window.model_dump()),
            service_map=self.service_map)

    async def search(self, dataset_id, plan, policy):
        validate_plan(plan, policy)
        ctx = self._context(policy)
        window = TimeWindow.model_validate(plan.window.model_dump())
        result = await asyncio.to_thread(search_chunks, ctx, dataset_id, plan.services, window, plan.search_query)
        chunks = [Chunk(dataset_id=c.dataset_id, chunk_id=c.chunk_id, service=c.service,
                        window=c.parent_window.model_dump(), event_ids=c.event_ids,
                        sanitized_text=c.sanitized_text, retrieval_score=c.retrieval_score)
                  for c in result.chunks]
        coverage = "complete" if result.coverage.status == "complete_for_requested_scope" else result.coverage.status
        return EvidenceBatch(chunks=chunks, coverage=coverage, truncated=result.truncated, warnings=result.coverage.warnings)

    async def resolve(self, dataset_id, event_ids, plan, policy):
        validate_plan(plan, policy)
        if dataset_id not in policy.dataset_ids:
            raise PermissionError("Dataset is not authorized")
        ctx = self._context(policy)
        window = TimeWindow.model_validate(plan.window.model_dump())
        # Trace expansion may return events from other authorized services in the same window.
        events = await asyncio.to_thread(self.store.events, dataset_id, list(set(event_ids)), policy.services, window)
        events = _events(ctx, dataset_id, events, policy.services, window)
        return [Event(**event.model_dump(), original_timestamp=event.timestamp) for event in events]
