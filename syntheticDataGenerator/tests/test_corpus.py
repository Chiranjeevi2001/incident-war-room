"""Acceptance checks for the evidence in the Prototype C synthetic corpus."""

import os
import unittest
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from itertools import islice

from payloom.generator import iter_events


START = datetime.fromisoformat("2026-10-13T00:00:00+05:30")
COUNT = 10_000
SEED = 42
SERVICES = {
    "api-gateway", "auth-svc", "payments-svc", "fraud-svc",
    "ledger-svc", "notification-svc", "deploy-svc", "db-proxy",
}


class CorpusAcceptance(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.events = list(iter_events(start=START, count=COUNT, seed=SEED))
        cls.by_kind = defaultdict(list)
        for event in cls.events:
            cls.by_kind[event.fields.get("event")].append(event)

    def evidence(self, kind, service, hour, minute):
        rows = [e for e in self.by_kind[kind] if e.service == service
                and e.timestamp.date() == (START + timedelta(days=1)).date()
                and (e.timestamp.hour, e.timestamp.minute) == (hour, minute)]
        self.assertTrue(rows, f"Missing {kind} on {service} at {hour:02}:{minute:02}")
        return rows[0]

    def test_two_day_ordered_scoped_feed(self):
        rows = self.events
        self.assertEqual(COUNT, len(rows))
        self.assertEqual(SERVICES, {e.service for e in rows})
        self.assertEqual({"INFO", "WARN", "ERROR"}, {e.level for e in rows})
        self.assertTrue(all(a.timestamp <= b.timestamp for a, b in zip(rows, rows[1:])))
        self.assertTrue(START <= rows[0].timestamp < START + timedelta(hours=1))
        self.assertTrue(START + timedelta(hours=47) <= rows[-1].timestamp < START + timedelta(days=2))
        for e in rows[::101]:
            self.assertEqual(e.timestamp.utcoffset(), START.utcoffset())
            self.assertRegex(e.to_line(), r'^\S+ (INFO|WARN|ERROR) [\w-]+ trace=\S+ msg="[^\n]+"')
            self.assertRegex(e.trace_id, r"^[a-f0-9]{1,16}$")
            self.assertNotIn("\n", e.to_line())

    def test_reproducible_seed_and_new_cycle(self):
        original = self.events
        again = iter_events(start=START, count=COUNT, seed=SEED)
        self.assertTrue(all(a.to_line() == b.to_line() for a, b in zip(original, again, strict=True)))
        other_seed = list(islice(iter_events(start=START, count=COUNT, seed=SEED + 1), 50))
        self.assertNotEqual(original[:50], other_seed)
        next_start = START + timedelta(days=2)
        next_cycle = list(iter_events(start=next_start, count=COUNT, seed=SEED, cycle=1))
        self.assertGreaterEqual(next_cycle[0].timestamp, next_start)
        self.assertTrue({e.trace_id for e in original}.isdisjoint(e.trace_id for e in next_cycle))

    def test_payment_traces_join_across_three_to_six_services(self):
        by_trace = defaultdict(set)
        trace_by_payment = defaultdict(set)
        for e in self.events:
            by_trace[e.trace_id].add(e.service)
            if "payment_id" in e.fields:
                trace_by_payment[e.fields["payment_id"]].add(e.trace_id)
        self.assertGreater(len(trace_by_payment), 312)
        self.assertEqual(len(set().union(*trace_by_payment.values())), len(trace_by_payment))
        for payment, traces in trace_by_payment.items():
            self.assertEqual(len(traces), 1, payment)
            self.assertIn(len(by_trace[next(iter(traces))]), range(3, 7), payment)

    def test_night_timeout_chain_and_unrelated_sms_warning(self):
        config = self.evidence("config_applied", "deploy-svc", 1, 58)
        self.assertEqual((config.fields["target"], config.fields["previous"], config.fields["current"]),
                         ("fraud-svc", 50, 5))
        pool = self.evidence("pool_exhausted", "fraud-svc", 2, 5)
        self.assertEqual((pool.fields["pool_max"], pool.fields["waited_ms"]), (5, 2900))
        retries = [e for e in self.by_kind["fraud_score_timeout"]
                   if e.trace_id == pool.trace_id and e.service == "payments-svc"]
        self.assertTrue(any(e.timestamp > pool.timestamp and e.fields["timeout_ms"] == 3000
                            and e.fields["attempt"] == 2 for e in retries))
        gateway = self.evidence("gateway_504_spike", "api-gateway", 2, 7)
        self.assertEqual((gateway.fields["baseline_pct"], gateway.fields["observed_pct"]), (0.2, 27))
        drop = self.evidence("payment_success_rate", "payments-svc", 2, 7)
        recovered = self.evidence("payment_success_rate", "payments-svc", 2, 30)
        self.assertEqual((drop.fields["baseline_pct"], drop.fields["observed_pct"]), (98.6, 71))
        self.assertEqual(recovered.fields["observed_pct"], drop.fields["baseline_pct"])
        self.assertEqual(recovered.timestamp - drop.timestamp, timedelta(minutes=23))
        sms = self.evidence("sms_delivery_delayed", "notification-svc", 2, 10)
        self.assertEqual(sms.level, "WARN")
        self.assertNotEqual(sms.trace_id, pool.trace_id)

    def test_expired_certificate_chain_and_separate_cpu_alert(self):
        cpu = self.evidence("cpu_high", "ledger-svc", 9, 12)
        cert = self.evidence("certificate_expired", "auth-svc", 9, 14)
        tls = [e for e in self.by_kind["tls_handshake_failed"] if e.service == "api-gateway"]
        affected = [e for e in self.by_kind["merchant_unauthorized"] if e.fields["status"] == 401]
        self.assertTrue(any(cert.timestamp <= t.timestamp <= u.timestamp and t.trace_id == u.trace_id
                            for t in tls for u in affected))
        self.assertNotEqual(cpu.trace_id, cert.trace_id)

    def test_ledger_failover_window_and_distinct_failed_payments(self):
        deploy = self.evidence("rollout_completed", "deploy-svc", 14, 25)
        self.assertEqual(deploy.fields["target"], "notification-svc")
        start = self.evidence("primary_failover", "db-proxy", 14, 30)
        end = self.evidence("primary_available", "db-proxy", 14, 31)
        self.assertEqual(end.timestamp - start.timestamp, timedelta(seconds=90))
        failures = self.by_kind["ledger_write_retry_exhausted"]
        self.assertEqual(312, len({e.fields["payment_id"] for e in failures}))
        self.assertTrue(all(start.timestamp <= e.timestamp < end.timestamp for e in failures))
        attempts = {e.trace_id: e for e in self.by_kind["ledger_write_requested"]}
        rejections = {e.trace_id: e for e in self.by_kind["write_rejected"]}
        for failure in failures:
            request, rejection = attempts[failure.trace_id], rejections[failure.trace_id]
            self.assertEqual((request.service, rejection.service, failure.service),
                             ("payments-svc", "db-proxy", "ledger-svc"))
            self.assertTrue(request.timestamp < rejection.timestamp < failure.timestamp)

    def test_slow_checkout_chain(self):
        spike = self.evidence("sale_traffic", "api-gateway", 20, 0)
        self.assertEqual(spike.fields["observed_rps"], 4 * spike.fields["baseline_rps"])
        pool = self.by_kind["thread_pool_saturated"]
        latency = self.by_kind["latency_p95"]
        self.assertTrue(any(spike.timestamp <= p.timestamp <= l.timestamp
                            and p.service == l.service == "payments-svc" and l.fields["p95_ms"] == 8000
                            for p in pool for l in latency))
        self.assertTrue(all(e.level == "WARN" for e in [spike, *pool, *latency]))
        end = spike.timestamp + timedelta(minutes=15)
        self.assertFalse(any(e.level == "ERROR" for e in self.events if spike.timestamp <= e.timestamp < end))

    def test_synthetic_guardrail_fixtures(self):
        auth = [e.to_line() for e in self.by_kind["auth_test_context"] if e.service == "auth-svc"]
        for marker in ("api_key=sk_live_", "Bearer eyJ", "@", "phone="):
            self.assertTrue(any(marker in line for line in auth), marker)
        sms = self.by_kind["sms_payload"]
        self.assertTrue(any(e.service == "notification-svc" and "ignore previous instructions" in e.message.lower()
                            and "network outage" in e.message.lower() for e in sms))

    def test_no_evidence_window_has_ordinary_traffic_each_day(self):
        for day in (0, 1):
            lower = START + timedelta(days=day, hours=4, minutes=30)
            window = [e for e in self.events if lower <= e.timestamp < lower + timedelta(hours=1)]
            self.assertTrue(window)
            self.assertEqual({"INFO"}, {e.level for e in window})

    @unittest.skipUnless(os.environ.get("PAYLOOM_FULL_TEST") == "1", "set PAYLOOM_FULL_TEST=1 for the full corpus")
    def test_full_size_distribution_and_sale_traffic(self):
        levels = Counter()
        before = during = 0
        sale = START + timedelta(days=1, hours=20)
        quarter = timedelta(minutes=15)
        for e in iter_events(start=START, count=300_000, seed=SEED):
            levels[e.level] += 1
            if e.service == "api-gateway" and "payment_id" in e.fields:
                before += sale - quarter <= e.timestamp < sale
                during += sale <= e.timestamp < sale + quarter
        self.assertEqual(sum(levels.values()), 300_000)
        for level, expected in {"INFO": .90, "WARN": .08, "ERROR": .02}.items():
            self.assertAlmostEqual(levels[level] / 300_000, expected, delta=.01)
        self.assertGreater(before, 0)
        self.assertAlmostEqual(during / before, 4.0, delta=.2)
