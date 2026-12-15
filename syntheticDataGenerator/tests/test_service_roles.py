from collections import defaultdict
from datetime import datetime
import unittest

from payloom.generator import iter_events


class ServiceRoles(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.traces = defaultdict(list)
        start = datetime.fromisoformat("2026-10-13T00:00:00+05:30")
        for event in iter_events(start, 10_000, 42):
            if "payment_id" in event.fields:
                cls.traces[event.trace_id].append(event)

    def test_gateway_receives_every_payment_and_fraud_precedes_approval(self):
        for trace, rows in self.traces.items():
            with self.subTest(trace=trace):
                self.assertEqual((rows[0].service, rows[0].fields["event"]), ("api-gateway", "checkout_started"))
                stages = [r.fields["event"] for r in rows]
                if "fraud_score_timeout" in stages:
                    self.assertIn("pool_exhausted", stages)
                    self.assertNotIn("authorized", stages)
                    self.assertNotIn("payment_completed", stages)
                    continue
                score = rows[stages.index("risk_scored")]
                approval = rows[stages.index("authorized")]
                self.assertEqual((score.service, score.fields["risk_decision"]), ("fraud-svc", "allow"))
                self.assertEqual(approval.service, "payments-svc")
                self.assertLess(rows[stages.index("payment_created")].timestamp, score.timestamp)
                self.assertLess(score.timestamp, approval.timestamp)
                for stage in ("ledger_write_requested", "write_committed", "payment_completed"):
                    if stage in stages:
                        self.assertLess(approval.timestamp, rows[stages.index(stage)].timestamp)

    def test_auth_modes_and_receipt_channels(self):
        credentials, channels = set(), set()
        for rows in self.traces.values():
            completed = False
            for event in rows:
                stage = event.fields["event"]
                if stage == "credential_verified":
                    self.assertEqual(event.service, "auth-svc")
                    credentials.add(event.fields["credential_kind"])
                if stage == "payment_completed":
                    completed = True
                if stage == "receipt_sent":
                    self.assertEqual(event.service, "notification-svc")
                    self.assertTrue(completed)
                    channels.add(event.fields["channel"])
        self.assertEqual(credentials, {"merchant_api_key", "user_session"})
        self.assertEqual(channels, {"sms", "email"})
