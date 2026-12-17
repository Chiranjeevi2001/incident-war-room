"""Landing aggregates and links are derived from the receipt that actually observed each event."""
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from fastapi import FastAPI
from fastapi.testclient import TestClient

from API.proactive import router
from API.proactive_store import Inbox, OVERVIEW_RUN_LIMIT, OVERVIEW_TRIGGER_LIMIT
from API.test_proactive import receipt
from Application.test_proactive_rules import BASE, gateway, item


class ProactiveOverviewTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.inbox = Inbox(self.root, "room", "replay")
        self.app = FastAPI()
        self.app.include_router(router)
        self.app.state.proactive = self.inbox
        self.client = TestClient(self.app)

    def project(self, dataset, ready_second, *events, coverage=None):
        row = receipt(dataset, *events)
        row.update(ready_at=(BASE + timedelta(seconds=ready_second)).isoformat(), coverage=coverage)
        self.inbox.project(row)

    def view(self):
        response = self.client.get("/api/v1/proactive/overview")
        self.assertEqual(response.status_code, 200)
        return response.json()

    def test_latest_ready_even_when_older_log_data_and_per_receipt_link(self):
        source = gateway(1, 12)
        self.project("opening", 100, source)
        self.assertIsNone(self.view()["signals"][0]["links"][0]["investigation_id"])
        case = self.inbox.next_start()
        self.inbox.start_result(case["id"], "original-investigation")
        self.project("sale", 101,
                     item(2, 3600, "payments-svc", "latency_p95", p95_ms=8000, window_s=60),
                     item(3, 3610, "payments-svc", "thread_pool_saturated", workers_busy=64, workers_max=64))
        interval = [dict(start=(BASE + timedelta(seconds=10)).isoformat(),
                         end=(BASE + timedelta(seconds=22)).isoformat())]
        self.project("overlap", 102, source, coverage=interval)
        value = self.view()
        reused, sale, opening = value["runs"]
        self.assertEqual([r["dataset_id"] for r in value["runs"]], ["overlap", "sale", "opening"])
        self.assertEqual((reused["new_cases"], reused["reused_cases"], reused["coverage"]), (0, 1, interval))
        self.assertEqual((reused["event_count"], reused["flagged_windows"], reused["window_count"]), (1, 1, 1))
        for run, reason in [(reused, "same_signal"), (opening, "new_case")]:
            trigger, = run["triggers"]
            link, = trigger["links"]
            self.assertEqual((trigger["dataset_id"], trigger["event_id"], trigger["threshold"]), (run["dataset_id"], "id-1", 5.2))
            self.assertEqual((link["case_id"], link["investigation_id"], link["reason"]), (case["id"], "original-investigation", reason))
        self.assertEqual({t["threshold"] for t in sale["triggers"]}, {1, 4000})
        self.assertEqual({t["metric"]: t["dataset_id"] for t in value["signals"]},
                         {"gateway_504_pct":"overlap", "worker_utilization":"sale", "p95_ms":"sale"})

    def test_quiet_missing_and_high_unpaired_honest(self):
        self.project("quiet", 1, item(1, 1, "fraud-svc", "ordinary"))
        self.project("only-latency", 2, item(2, 20, "payments-svc", "latency_p95", p95_ms=8000, window_s=60))
        high, quiet = self.view()["runs"]
        self.assertEqual(quiet["event_count"], 1)
        self.assertIsNone(quiet["coverage"])
        self.assertEqual(quiet["triggers"], [])
        self.assertEqual(high["flagged_windows"], 0)
        self.assertEqual(high["new_cases"], 0)
        self.assertEqual(self.view()["signals"][0]["links"], [])
        self.assertIsNone(high["coverage"])

    def test_bounded_queries_with_exact_counts_and_no_stale_signals(self):
        self.project("first", 0, gateway(999, 1))
        for n in range(1, OVERVIEW_RUN_LIMIT + 1):
            self.project(str(n), n, item(n, n, "ledger-svc", "quiet"))
        self.assertEqual(len(self.view()["runs"]), OVERVIEW_RUN_LIMIT)
        self.assertEqual(self.view()["signals"], [])
        total = OVERVIEW_TRIGGER_LIMIT + 4
        self.project("busy", 1000, *(gateway(n, 86400 + n) for n in range(total)))
        run = self.view()["runs"][0]
        self.assertEqual(len(run["triggers"]), OVERVIEW_TRIGGER_LIMIT)
        self.assertEqual((run["trigger_count"], run["event_count"], run["new_cases"]), (total, total, 1))

    def test_backfill_legacy_snapshots_and_refresh_investigation_late(self):
        self.project("original", 10, gateway(2, 5))
        self.project("continuation", 11, gateway(3, 115))
        with self.inbox.db(write=True) as db:
            db.execute("DROP TABLE snapshot_overviews")
        self.inbox = Inbox(self.root, "room", "replay")
        self.app.state.proactive = self.inbox
        case = self.inbox.next_start()
        self.inbox.start_result(case["id"], "linked-later")
        data = self.view()
        new, original = data["runs"]
        self.assertIsNone(new["coverage"])
        self.assertEqual(new["triggers"][0]["links"][0]["reason"], "same_episode")
        self.assertEqual(original["triggers"][0]["links"][0]["investigation_id"], "linked-later")
        self.assertEqual(new["new_cases"], 0)
        self.assertEqual(new["reused_cases"], 1)

    def test_mixed_receipt_distinguishes_owned_events_and_separate_case_after_recovery(self):
        first = gateway(1, 5)
        recovery = item(2, 60, "api-gateway", "gateway_rate_normal", status=504, observed_pct=0.2)
        self.project("old", 1, first, recovery)
        self.project("mixed", 2, first, gateway(3, 125))
        mixed = self.view()["runs"][0]
        self.assertEqual((mixed["new_cases"], mixed["reused_cases"]), (1, 1))
        links = {t["event_id"]:t["links"][0] for t in mixed["triggers"]}
        self.assertEqual(links["id-1"]["reason"], "same_signal")
        self.assertEqual(links["id-3"]["reason"], "new_case")
        self.assertNotEqual(links["id-1"]["case_id"], links["id-3"]["case_id"])

    def test_legacy_trigger_with_unrecorded_membership_remains_visible(self):
        self.project("old", 1, gateway(1, 15))
        self.project("legacy-repeat", 2, gateway(1, 15))
        with self.inbox.db(write=True) as db:
            db.execute("DELETE FROM case_observations WHERE dataset='legacy-repeat'")
            db.execute("DROP TABLE snapshot_overviews")
        self.app.state.proactive = Inbox(self.root, "room", "replay")
        latest = self.view()["runs"][0]
        self.assertEqual(latest["trigger_count"], 1)
        self.assertEqual(latest["triggers"][0]["links"], [])
        self.assertEqual((latest["new_cases"], latest["reused_cases"]), (0, 0))

    def test_empty_disabled_and_isolation(self):
        self.assertEqual(self.view(), dict(available=True, mode="replay", runs=[], signals=[]))
        self.project("first", 0, gateway(1, 21))
        self.app.state.proactive = Inbox(self.root, "different feed", "replay")
        self.assertEqual(self.view()["runs"], [])
        self.app.state.proactive = None
        self.assertEqual(self.view(), dict(available=False, mode="disabled", runs=[], signals=[]))


if __name__ == "__main__":
    unittest.main()
