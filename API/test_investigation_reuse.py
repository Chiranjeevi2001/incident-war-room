"""Regressions at the proactive admission boundary, using private local replay stores."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta
from hashlib import sha256
import json
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from time import monotonic, sleep
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from API.proactive import dispatch_one
from API.proactive_store import Inbox
from API.test_proactive import page, receipt
from Application.proactive_rules import build_windows, detect_episodes
from Application.test_proactive_rules import gateway, item
from evaluation.proactive_replay import create_app, read_snapshots
from syntheticDataGenerator.payloom.events import IST
from syntheticDataGenerator.payloom.incidents import incident_events
from syntheticDataGenerator.payloom.json_logs import event_record


def observations(case):
    rows = case["reuse"]["observations"]
    return sorted((row["dataset_id"], row["reason"]) for row in rows)


class InvestigationReuseTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.inbox = Inbox(self.root, "checkout", "replay")

    def test_concurrent_overlap_reuses_one_investigation_after_restart(self):
        self.inbox.project(receipt("opening", gateway(1, 5)))
        claimed = self.inbox.next_start()
        self.inbox.start_result(claimed["id"], "graph-A")
        second = receipt("continuing", gateway(2, 125))
        barrier = Barrier(2)

        def deliver(_):
            inbox = Inbox(self.root, "checkout", "replay")
            barrier.wait(timeout=5)
            inbox.project(second)

        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(deliver, range(2)))
        restarted = Inbox(self.root, "checkout", "replay")
        restarted.project(receipt("repeat-evidence", gateway(1, 5)))
        restarted.project(second)
        result, = page(restarted)["cases"]
        self.assertEqual(result["id"], claimed["id"])
        self.assertEqual((result["dataset_id"], result["investigation_id"]), ("opening", "graph-A"))
        self.assertEqual(observations(result), [
            ("continuing", "same_episode"), ("opening", "new_case"), ("repeat-evidence", "same_signal")])
        self.assertEqual(result["reuse"]["reused_snapshot_count"], 2)
        self.assertIsNone(restarted.next_start())

    def test_repeated_evidence_from_a_recovered_case_cannot_absorb_a_new_breach(self):
        opening = gateway(1, 5)
        normal = item(2, 60, "api-gateway", "gateway_rate_normal", status=504, observed_pct=0.2)
        self.inbox.project(receipt("old", opening, normal))
        old = self.inbox.next_start()
        self.inbox.start_result(old["id"], "resolved")
        # The overlapping export omits the recovery. The inbox already knows it.
        self.inbox.project(receipt("next", opening, gateway(3, 125)))
        cases = sorted(page(self.inbox)["cases"], key=lambda case: case["start"])
        self.assertEqual(len(cases), 2)
        first, fresh = cases
        self.assertEqual(first["investigation_id"], "resolved")
        self.assertTrue(first["recovered"])
        self.assertEqual(observations(first), [("next", "same_signal"), ("old", "new_case")])
        self.assertEqual([event["event_id"] for event in fresh["evidence"]], ["id-3"])
        self.assertEqual(observations(fresh), [("next", "new_case")])
        self.assertEqual(self.inbox.next_start()["id"], fresh["id"])
        self.assertIsNone(self.inbox.next_start())

    def test_late_measurement_before_observed_recovery_reuses_its_episode(self):
        normal = item(2, 180, "api-gateway", "gateway_rate_normal", status=504, observed_pct=0.2)
        self.inbox.project(receipt("opening", gateway(1, 5), normal))
        claimed = self.inbox.next_start()
        self.inbox.start_result(claimed["id"], "recorded")
        old, = page(self.inbox)["cases"]
        self.inbox.project(receipt("delayed", gateway(3, 125)))
        updated, = page(self.inbox)["cases"]
        self.assertEqual(updated["recovered"], old["recovered"])
        self.assertEqual(updated["investigation_id"], "recorded")
        self.assertEqual(observations(updated), [("delayed", "same_episode"), ("opening", "new_case")])
        self.assertIsNone(self.inbox.next_start())

    def test_separate_rule_families_and_distant_breaches_have_independent_membership(self):
        self.inbox.project(receipt("one", gateway(1, 5)))
        self.inbox.project(receipt("two",
            item(2, 25, "payments-svc", "thread_pool_saturated", workers_busy=4, workers_max=4),
            item(3, 35, "payments-svc", "latency_p95", p95_ms=8000, window_s=60)))
        self.inbox.project(receipt("three", gateway(4, 3600)))
        cases = page(self.inbox)["cases"]
        self.assertEqual({row["dataset_id"] for row in cases}, {"one", "two", "three"})
        for row in cases:
            self.assertEqual(observations(row), [(row["dataset_id"], "new_case")])
            self.assertEqual(row["reuse"]["reused_snapshot_count"], 0)

    def test_migration_retains_original_pin_without_inventing_later_snapshot_membership(self):
        # Before observation tracking, case.evidence held a union without the
        # dataset provenance of a later receipt. Only the original pin is known.
        legacy_path = self.root / (sha256(b"replay:legacy").hexdigest() + ".sqlite3")
        sample = receipt("original", gateway(1, 5), gateway(2, 125))
        episode, = detect_episodes(sample["windows"])
        with closing(sqlite3.connect(legacy_path)) as db, db:
            db.executescript("""
                CREATE TABLE snapshots(dataset TEXT PRIMARY KEY, published TEXT NOT NULL, ingested TEXT);
                CREATE TABLE cases(id TEXT PRIMARY KEY, dataset TEXT NOT NULL, family TEXT NOT NULL,
                    start TEXT NOT NULL, last_trigger TEXT NOT NULL, recovered TEXT,
                    episode TEXT NOT NULL, investigation TEXT, state TEXT DEFAULT 'pending',
                    attempts INTEGER DEFAULT 0, retry_at REAL DEFAULT 0, dispatched TEXT);
                CREATE TABLE signals(family TEXT, event_id TEXT, case_id TEXT NOT NULL, PRIMARY KEY(family,event_id));
            """)
            for dataset in ("original", "other-old-snapshot"):
                db.execute("INSERT INTO snapshots VALUES(?,?,?)", (dataset, sample["ready_at"], sample["ingested_at"]))
            db.execute("""INSERT INTO cases(id,dataset,family,start,last_trigger,episode,investigation,state)
                          VALUES(?,?,?,?,?,?,?,?)""", ("legacy-case", "original", episode["family"], episode["start"],
                          episode["end"], json.dumps(episode), "legacy-investigation", "linked"))
            db.executemany("INSERT INTO signals VALUES(?,?,?)",
                           [(episode["family"], t["event_id"], "legacy-case") for t in episode["triggers"]])
        migrated = Inbox(self.root, "legacy", "replay")
        case, = page(migrated)["cases"]
        self.assertEqual(observations(case), [("original", "new_case")])
        self.assertEqual(case["reuse"]["reused_snapshot_count"], 0)
        self.assertEqual(case["investigation_id"], "legacy-investigation")
        migrated.project(receipt("after-upgrade", gateway(2, 125)))
        again = Inbox(self.root, "legacy", "replay")
        case, = page(again)["cases"]
        self.assertEqual(observations(case), [("after-upgrade", "same_signal"), ("original", "new_case")])
        self.assertIsNone(again.next_start())

    def test_ambiguous_temporal_match_does_not_combine_existing_investigations(self):
        self.inbox.project(receipt("earlier", gateway(1, 5)))
        self.inbox.project(receipt("later", gateway(2, 1445)))
        first_two = page(self.inbox)["cases"]
        self.assertEqual(len(first_two), 2)
        for n in range(2):
            self.inbox.start_result(self.inbox.next_start()["id"], "graph-" + str(n))
        # This intervening signal is equally close to both open episodes.
        self.inbox.project(receipt("between", gateway(3, 725)))
        result = page(self.inbox)["cases"]
        self.assertEqual(len(result), 3)
        self.assertEqual({row["dataset_id"] for row in result}, {"earlier", "later", "between"})
        for row in result:
            self.assertEqual(observations(row), [(row["dataset_id"], "new_case")])
        fresh = next(row for row in result if row["dataset_id"] == "between")
        self.assertEqual(self.inbox.next_start()["id"], fresh["id"])

    def test_exact_source_id_does_not_cross_a_detector_version(self):
        self.inbox.project(receipt("v1", gateway(1, 5)))
        self.inbox.start_result(self.inbox.next_start()["id"], "existing-investigation")
        with patch("Application.proactive_rules.RULE_VERSION", "checkout-v2"):
            self.inbox.project(receipt("v2", gateway(1, 5)))
        old, new = sorted(page(self.inbox)["cases"], key=lambda c: c["dataset_id"])
        self.assertEqual(observations(old), [("v1", "new_case")])
        self.assertEqual(observations(new), [("v2", "new_case")])
        self.assertNotEqual(new["id"], old["id"])
        self.assertEqual(self.inbox.next_start()["id"], new["id"])

    def test_review_and_graph_calls_preserved_across_related_ingestions(self):
        source = self.root / "synthetic.jsonl"
        with source.open("w") as stream:
            for line, event in enumerate(incident_events(datetime(2026, 10, 13, tzinfo=IST), 0), 1):
                key = f"synthetic/payloom/{event.service}/{event.timestamp.date()}_log.jsonl"
                record = dict(event_id=f"E{line}", source_id=event.service, object_key=key,
                              line=line, record=event_record(event))
                stream.write(json.dumps(record) + "\n")
        app = create_app(source, self.root)
        with TestClient(app, base_url="http://localhost") as client:
            deadline = monotonic() + 15
            while monotonic() < deadline:
                cases = client.get("/api/v1/proactive").json()["cases"]
                if len(cases) == 2 and all(c["status"] == "awaiting_remediation_review" for c in cases):
                    break
                sleep(0.05)
            else:
                self.fail("Both seeded investigations should reach remediation review")

            night = next(c for c in cases if c["family"] == "checkout_availability")
            investigation_id = night["investigation_id"]
            route = "/api/v1/investigations/" + investigation_id
            original = client.get(route).json()
            self.assertTrue(original["current_action"]["proposal_id"])
            turns = client.get(route + "/turns").json()
            self.assertTrue(turns["items"])
            calls_before = app.state.replay_role_calls.copy()
            self.assertGreater(sum(calls_before.values()), 0)
            opening = next(s for s in read_snapshots(source) if s["dataset_id"] == night["dataset_id"])
            repeat_snapshot = dict(opening, dataset_id="reexported-night", ready_at=night["ready_at"])
            app.state.proactive.project(repeat_snapshot)
            app.state.proactive.project(repeat_snapshot)
            previous = next(row for row in opening["records"]
                            if row["record"]["fields"].get("event") == "gateway_504_spike")
            later = datetime.fromisoformat(previous["record"]["timestamp"]) + timedelta(minutes=2)
            corroboration = dict(previous, event_id="new-gateway-sample", line=previous["line"] + 5000,
                                 record=dict(previous["record"], timestamp=later.isoformat()))
            app.state.proactive.project(dict(repeat_snapshot, dataset_id="continuing-night",
                                             windows=build_windows([corroboration])))
            self.assertFalse(client.portal.call(dispatch_one, app, app.state.proactive))

            case = client.get("/api/v1/proactive", params={"case_id": night["id"]}).json()["cases"][0]
            self.assertEqual(case["id"], night["id"])
            self.assertEqual(case["dataset_id"], opening["dataset_id"])
            self.assertEqual(case["investigation_id"], investigation_id)
            self.assertEqual(case["reuse"]["reused_snapshot_count"], 2)
            self.assertIn(("continuing-night", "same_episode"), observations(case))
            self.assertIn(("reexported-night", "same_signal"), observations(case))
            self.assertEqual(client.get(route).json()["current_action"], original["current_action"])
            self.assertEqual(client.get(route + "/turns").json(), turns)
            self.assertEqual(len(app.state.store.list(10)), 2)
            self.assertEqual(app.state.replay_role_calls, calls_before)

    def test_feed_and_replay_mode_never_share_a_reuse_observation(self):
        self.inbox.project(receipt("original", gateway(1, 5)))
        self.inbox.project(receipt("matching", gateway(1, 5)))
        original, = page(self.inbox)["cases"]
        for feed, mode in (("other-feed", "replay"), ("checkout", "ingestion")):
            with self.subTest(feed=feed, mode=mode):
                other = Inbox(self.root, feed, mode)
                other.project(receipt("matching", gateway(1, 5)))
                separate, = page(other)["cases"]
                self.assertNotEqual(separate["id"], original["id"])
                self.assertEqual(observations(separate), [("matching", "new_case")])
                self.assertEqual(separate["reuse"]["reused_snapshot_count"], 0)
