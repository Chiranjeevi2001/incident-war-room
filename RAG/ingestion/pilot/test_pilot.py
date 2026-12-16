import base64
from datetime import date
from decimal import Decimal
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from . import audit, pilot, pilot_db, sample


DAY = date(2026, 12, 15)
START, END = pilot.incident_window(DAY)


def event(stamp):
    return {"timestamp": f"2026-12-15T{stamp}+05:30", "level": "INFO", "service": "fraud-svc",
            "trace_id": "e0000000000014", "message": "scored", "fields": {"email": "person@example.org"}}


class TestIncidentIngestion(unittest.TestCase):
    def setUp(self):
        self.dest = dict(namespace="ns", bucket="logs", bucket_id="bucket-id", compartment_id="project",
                         tenancy_id="tenant")
        self.key = "synthetic/payloom/fraud-svc/2026-12-15_log.jsonl"
        raw = b"\n".join(json.dumps(event(t)).encode() for t in ("01:44:59", "01:45:00", "02:15:00"))
        self.item = dict(key=self.key, size=len(raw), etag="test",
                         md5=base64.b64encode(hashlib.md5(raw, usedforsecurity=False).digest()).decode())
        self.storage = MagicMock()
        obj = self.storage.get_object.return_value
        obj.headers = {"ETag": '"test"', "Content-Length": str(len(raw)), "Version-Id": "v1"}
        obj.data.iter_content.return_value = [raw]

    def test_bounds_redaction_citation_and_checksum(self):
        source, selected = sample.read_object(self.storage, self.dest, self.item, DAY, START, END)
        self.storage.get_object.assert_called_with("ns", "logs", self.key, if_match="test")
        self.assertEqual(source["version_id"], "v1")
        self.assertEqual([(e["line"], e["record"]["fields"]["email"]) for e in selected], [(2, "[REDACTED]")])
        with self.assertRaisesRegex(ValueError, "MD5"):
            sample.read_object(self.storage, self.dest, dict(self.item, md5="bad"), DAY, START, END)

    def test_disjoint_evaluation_slices_exclude_gaps_and_preserve_source_lines(self):
        raw = b"\n".join(json.dumps(event(t)).encode() for t in ("01:50:00", "03:00:00", "09:14:00"))
        obj = self.storage.get_object.return_value
        obj.headers["Content-Length"] = str(len(raw))
        obj.data.iter_content.return_value = [raw]
        item = dict(self.item, size=len(raw), md5=base64.b64encode(hashlib.md5(raw, usedforsecurity=False).digest()).decode())
        windows = pilot.evaluation_windows(DAY)
        _, selected = sample.read_object(self.storage, self.dest, item, DAY, windows[0][0], windows[-1][1], windows=windows)
        self.assertEqual([entry["line"] for entry in selected], [1, 3])
        self.assertEqual(len(windows), 5)

    def test_planted_private_markers_removed_before_chunking_and_embeddings(self):
        record = event('01:50:00')
        record['message'] = 'request failed token=planted-message-marker for sample@example.invalid'
        record['fields'] = {'nested': {'api_key': 'planted-field-marker'}, 'event': 'request_failed'}
        _, sanitized = sample.validate_record('fraud-svc', json.dumps(record), DAY)
        chunks = sample.build_chunks([{'key': self.key, 'line': 1, 'record': sanitized}], len)
        serialized = json.dumps({'record': sanitized, 'chunks': chunks})
        for marker in ('planted-message-marker', 'sample@example.invalid', 'planted-field-marker'):
            self.assertNotIn(marker, serialized)
        self.assertIn('[REDACTED]', serialized)

    def test_manifest_lists_only_exact_six_objects(self):
        self.storage.get_bucket.return_value.data = SimpleNamespace(
            id="bucket-id", compartment_id="project", namespace="ns", name="logs")
        def page(ns, bucket, prefix, start, fields):
            key = prefix + ".old" if start is None else prefix
            return SimpleNamespace(data=SimpleNamespace(
                objects=[SimpleNamespace(name=key, size=8, etag="etag", md5="sum")],
                next_start_with="next" if start is None else None))
        self.storage.list_objects.side_effect = page
        frozen = pilot.source_manifest(self.storage, self.dest, DAY)
        self.assertEqual([o["key"] for o in frozen],
                         [f"synthetic/payloom/{s}/{DAY}_log.jsonl" for s in sample.SERVICES])
        self.storage.get_bucket.return_value.data.compartment_id = "other"
        with self.assertRaisesRegex(ValueError, "identity"):
            pilot.source_manifest(self.storage, self.dest, DAY)

    def test_busy_window_overlap_and_original_membership(self):
        times = ["01:46:00"] * 7 + ["01:48:00"]
        events = [{"key": self.key, "line": n, "record": event(stamp)} for n, stamp in enumerate(times, 1)]
        chunks = sample.build_chunks(list(reversed(events)), lambda text: 200 * len(text.splitlines()[1:]))
        self.assertEqual([[n for _, n in c["refs"]] for c in chunks], [[1, 2, 3, 4], [3, 4, 5, 6], [5, 6, 7], [8]])
        self.assertEqual([c["part"] for c in chunks], [1, 2, 3, 1])

    def test_mismatched_tokenizer_rejected(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "tokenizer.json"
            path.write_text("{}")
            with self.assertRaisesRegex(ValueError, "SHA-256"):
                sample.embedding_config(path, START, END)

    def test_vector_cache_scopes_document_embeddings(self):
        from oci.generative_ai_inference import GenerativeAiInferenceClient

        config = {"embedding_region": sample.REGION, "model": sample.MODEL, "dimensions": sample.DIM,
                  "modes": ["SEARCH_DOCUMENT"], "truncate": "NONE"}
        scope = SimpleNamespace(dest=self.dest, signer=None, config={})
        chunks = [{"text": "timeout"}]
        with TemporaryDirectory() as tmp, patch(
            "oci.generative_ai_inference.GenerativeAiInferenceClient", spec=GenerativeAiInferenceClient
        ), patch.object(sample, "_embed_batch", return_value=[[0.5] * sample.DIM]) as embed:
            self.assertEqual(sample.embed_cached(Path(tmp), scope, config, chunks), 1)
            self.assertEqual(sample.embed_cached(Path(tmp), scope, config, chunks), 0)
            scope.dest = dict(self.dest, compartment_id="another")
            self.assertEqual(sample.embed_cached(Path(tmp), scope, config, chunks), 1)
            self.assertEqual(embed.call_count, 2)

    def test_dataset_fingerprint_and_unique_source_lines(self):
        source, events = sample.read_object(self.storage, self.dest, self.item, DAY, START, END)
        chunks = sample.build_chunks(events, len)
        for chunk in chunks:
            chunk["vector"] = [0.25] * sample.DIM
        frozen = pilot_db.prepare({"incident_id": "INC-001"}, [source], events, chunks)
        self.assertEqual(frozen, pilot_db.prepare({"incident_id": "INC-001"}, [source], events, chunks))
        self.assertEqual(len(frozen[-1]), len(events))
        with self.assertRaisesRegex(ValueError, "repeated source line"):
            pilot_db.prepare({}, [source], events + events, chunks)

    def test_atomic_publication_and_rollback(self):
        source, events = sample.read_object(self.storage, self.dest, self.item, DAY, START, END)
        chunks = sample.build_chunks(events, len)
        chunks[0]["vector"] = [0.5] * sample.DIM
        conn = MagicMock(autocommit=False)
        cur = conn.cursor.return_value.__enter__.return_value
        cur.rowcount = 1
        cur.fetchone.return_value = (0,)
        counts = dict(sources=1, events=1, chunks=1, chunk_events=1)
        with patch.object(pilot_db, "counts", return_value=counts):
            receipt = pilot_db.load_pilot(conn, {}, [source], events, chunks)
        self.assertEqual(receipt["state"], "READY")
        conn.commit.assert_called_once()
        with patch.object(pilot_db, "counts", return_value=dict(counts, events=0)):
            with self.assertRaisesRegex(ValueError, "counts"):
                pilot_db.load_pilot(conn, {}, [source], events, chunks)
        conn.rollback.assert_called_once()
        conn.commit.assert_called_once()

    def test_published_rows_and_vector_dimensions(self):
        source, events = sample.read_object(self.storage, self.dest, self.item, DAY, START, END)
        record = events[0]["record"]
        record["fields"]["score"] = 0.1
        chunks = sample.build_chunks(events, len)
        chunks[0]["vector"] = [0.5] * sample.DIM
        dataset, _, srows, erows, crows, links = pilot_db.prepare({}, [source], events, chunks)
        sid, _, _, key, version, etag, sha, size, count = srows[0]
        event_id, _, line, svc, stamp, trace, level, _ = erows[0]
        cid, _, parent, part, first, last, *_ = crows[0]
        stored = json.loads(json.dumps(record), parse_float=Decimal)
        conn = MagicMock()
        cur = conn.cursor.return_value.__enter__.return_value
        def results(dimensions):
            return [[("READY",)], [(sid, key, etag, version, sha, size, count)],
                    [(event_id, sid, line, svc, stamp, trace, level, stored)],
                    [(cid, svc, parent, part, first, last, dimensions, "FLOAT32")], links]
        cur.fetchall.side_effect = results(sample.DIM)
        receipt = audit.verify(conn, dataset, [source], events, chunks, START, END)
        self.assertEqual(receipt["memberships"], 1)
        cur.fetchall.side_effect = results(1024)
        with self.assertRaisesRegex(ValueError, "vector format"):
            audit.verify(conn, dataset, [source], events, chunks, START, END)
