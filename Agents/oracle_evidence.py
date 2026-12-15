"""Read-only retrieval from the PayLoom pilot READY views."""
import asyncio
import json
from array import array
from datetime import timedelta, timezone

from .models import Chunk, Event, Plan, Window
from .policy import validate_plan


def utc_naive(value):
    return value.astimezone(timezone.utc).replace(tzinfo=None)


def aware_utc(value):
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


class OracleEvidence:
    def __init__(self, pool, embedding_client, compartment_id, model_id="cohere.embed-v4.0"):
        self.pool = pool
        self.embedding_client = embedding_client
        self.compartment_id = compartment_id
        self.model_id = model_id

    async def search(self, dataset_id, plan, policy):
        validate_plan(plan, policy)
        from oci.generative_ai_inference import models

        request = models.EmbedTextDetails(
            inputs=[plan.search_query], compartment_id=self.compartment_id,
            serving_mode=models.OnDemandServingMode(model_id=self.model_id),
            input_type="SEARCH_QUERY", output_dimensions=1536,
            embedding_types=["float"], truncate="NONE",
        )
        response = (await asyncio.to_thread(self.embedding_client.embed_text, request)).data
        vectors = (response.embeddings_by_type or {}).get("float") or response.embeddings
        if len(vectors) != 1 or len(vectors[0]) != 1536:
            raise ValueError("Unexpected query embedding dimensions")
        return await asyncio.to_thread(self._search, dataset_id, plan, array("f", vectors[0]))

    def _search(self, dataset_id, plan, vector):
        binds = {f"s{i}": service for i, service in enumerate(plan.services)}
        binds.update(dataset=dataset_id, start=utc_naive(plan.window.start), end=utc_naive(plan.window.end), vec=vector)
        service_binds = ", ".join(f":s{i}" for i in range(len(plan.services)))
        sql = f'''SELECT chunk_id, service_name, parent_start_utc, chunk_text,
                         VECTOR_DISTANCE(embedding, :vec, COSINE) AS distance
                  FROM PLP1_R_CHUNKS WHERE dataset_id=:dataset
                  AND service_name IN ({service_binds})
                  AND parent_start_utc < :end
                  AND parent_start_utc + INTERVAL '2' MINUTE > :start
                  ORDER BY distance FETCH FIRST 60 ROWS ONLY'''
        with self.pool.acquire() as conn, conn.cursor() as cur:
            cur.execute("SELECT config_json FROM PLP1_DATASETS WHERE dataset_id=:dataset AND state='READY'", dataset=dataset_id)
            coverage_row = cur.fetchone()
            if not coverage_row:
                raise ValueError("Dataset is not a READY snapshot")
            config = coverage_row[0]
            if isinstance(config, str):
                config = json.loads(config)
            from datetime import datetime
            source_start = datetime.fromisoformat(config["source_start"])
            source_end = datetime.fromisoformat(config["source_end"])
            complete = (set(plan.services) <= set(config["services"])
                        and plan.window.start >= source_start and plan.window.end <= source_end)
            cur.execute(sql, binds)
            rows = cur.fetchall()
            chunks = []
            for chunk_id, service, parent, text, distance in rows:
                cur.execute('''SELECT event_id FROM PLP1_R_CHUNK_EVENTS
                               WHERE dataset_id=:dataset AND chunk_id=:chunk ORDER BY ordinal_no''',
                            dataset=dataset_id, chunk=chunk_id)
                event_ids = [row[0] for row in cur.fetchall()]
                parent = aware_utc(parent)
                chunks.append(Chunk(dataset_id=dataset_id, chunk_id=chunk_id, service=service,
                                    window=Window(start=parent, end=parent + timedelta(minutes=2)),
                                    event_ids=event_ids, sanitized_text=text.read() if hasattr(text, 'read') else text,
                                    retrieval_score=float(distance)))
        return chunks, "complete" if complete else "partial"

    async def resolve(self, dataset_id, event_ids, plan, policy):
        validate_plan(plan, policy)
        return await asyncio.to_thread(self._resolve, dataset_id, event_ids, plan)

    def _resolve(self, dataset_id, event_ids, plan):
        if not event_ids:
            return []
        result = []
        with self.pool.acquire() as conn, conn.cursor() as cur:
            for event_id in set(event_ids):
                cur.execute('''SELECT e.event_id, e.record_json, e.source_id, e.line_no,
                                      s.object_key, s.etag, s.version_id
                               FROM PLP1_R_EVENTS e JOIN PLP1_R_SOURCES s
                                 ON s.dataset_id=e.dataset_id AND s.source_id=e.source_id
                               WHERE e.dataset_id=:dataset AND e.event_id=:event
                                 AND e.event_utc >= :start AND e.event_utc < :end''',
                            dataset=dataset_id, event=event_id,
                            start=utc_naive(plan.window.start), end=utc_naive(plan.window.end))
                row = cur.fetchone()
                if not row:
                    continue
                eid, record, source_id, line, key, etag, version = row
                if isinstance(record, str):
                    record = json.loads(record)
                if record["service"] not in plan.services:
                    continue
                result.append(Event(dataset_id=dataset_id, event_id=eid, timestamp=record["timestamp"],
                                    service=record["service"], level=record["level"], trace_id=record["trace_id"],
                                    message=record["message"], fields=record["fields"],
                                    source_ref={"source_id": source_id, "line_number": line,
                                                "object_key": key, "etag": etag, "version_id": version}))
        return result
