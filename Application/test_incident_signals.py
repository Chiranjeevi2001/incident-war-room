from datetime import timedelta
import unittest

from Application.incident_signals import diagnose, plan_window, pool_chain, propose
from RAG.ingestion.full import windows
from RAG.retrieval.models import TimeWindow
from RAG.retrieval.test_retrieval import START, fixture_events


class SignalTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.events = fixture_events()
        cls.coverage = TimeWindow(start=START-timedelta(days=1), end=START+timedelta(days=1))

    def test_days_and_explicit_time_override(self):
        afternoon = plan_window("this afternoon", self.coverage)
        self.assertEqual(afternoon.minutes, 360)
        self.assertEqual(plan_window("and the customers?", self.coverage, afternoon), afternoon)
        earlier = plan_window("Dec 14 at 5am", self.coverage, afternoon)
        self.assertEqual(earlier.start.day, 14)
        self.assertEqual(earlier.start.hour, 4)
        with self.assertRaises(ValueError):
            plan_window("2026-12-16 at 2am", self.coverage)

    def test_change_must_be_current_and_supported_by_the_same_failed_request(self):
        change, failure, timeout, gateway = pool_chain(self.events, self.events)
        self.assertEqual(gateway.fields["status"], 504)
        changed = change.model_copy(update={"fields": {**change.fields, "current": 20},
                                          "timestamp": (change.when+timedelta(minutes=1)).isoformat()})
        self.assertIsNone(pool_chain(self.events, [change, changed]))
        self.assertIsNone(pool_chain([failure, timeout, gateway.model_copy(update={"trace_id": "other"})], [change]))
        self.assertIsNone(pool_chain([failure, timeout], [change]))

    def test_no_runbook_without_evidence_or_service_match(self):
        self.assertIsNone(propose("RB-15", "fraud-svc", "mismatch"))
        self.assertIsNone(propose("RB-99", "ledger-svc", "unknown"))
        for q, drop, expected in [("Merchant login", "certificate_expired", "RB-09"),
                                  ("Ledger", "primary_failover", "RB-15"),
                                  ("Slow checkout", "thread_pool_saturated", "RB-12")]:
            with self.subTest(q=q):
                self.assertEqual(diagnose(self.events, q)[2]["id"], expected)
                incomplete = [e for e in self.events if e.fields["event"] != drop]
                self.assertIsNone(diagnose(incomplete, q))
        duplicated = [e for e in self.events if e.fields["event"] == "ledger_write_retry_exhausted"]
        self.assertIn("312 distinct", diagnose(self.events + duplicated, "ledger")[1])

    def test_embedding_reuse_does_not_merge_original_records_or_time_windows(self):
        def row(line, sec):
            return dict(key="a", line=line, record=dict(timestamp=(START + timedelta(seconds=sec)).isoformat(),
                        level="WARN", service="ledger-svc", message="retry", fields=dict(attempt=1,payment_id=str(line))))
        a, b = list(windows([row(2, 119), row(1, 0), row(3, 120)]))
        self.assertEqual(a["text"], b["text"])
        self.assertEqual(a["refs"], [["a", 1], ["a", 2]])
        self.assertEqual(b["refs"], [["a", 3]])
