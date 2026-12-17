from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from unittest import TestCase

from Application.proactive_rules import AVAILABILITY, LATENCY, build_windows, detect_episodes
from syntheticDataGenerator.payloom.events import IST
from syntheticDataGenerator.payloom.incidents import incident_events


BASE = datetime(2026, 12, 1, tzinfo=timezone.utc)


def item(n, seconds, service, name, *, level='WARN', **fields):
    return dict(event_id=f'id-{n}', source_id=f'src-{service}', object_key=f'feed/{service}/log.jsonl', line=n,
                record=dict(timestamp=(BASE + timedelta(seconds=seconds)).isoformat(), service=service,
                            message='message', trace_id=f'trace-{n}', level=level, fields=dict(event=name, **fields)))


def gateway(n, seconds, observed=27, baseline=0.2):
    return item(n, seconds, 'api-gateway', 'gateway_504_spike', status=504, observed_pct=observed, baseline_pct=baseline)


class CheckoutRuleTests(TestCase):
    def test_actual_seed_and_controls(self):
        originals = []
        for n, e in enumerate(incident_events(datetime(2026, 12, 1, tzinfo=IST), 0), 1):
            record = asdict(e)
            record['timestamp'] = e.timestamp.isoformat()
            originals.append(dict(event_id=f'{n:06d}', source_id=e.service, object_key=e.service, line=n, record=record))
        windows = build_windows(reversed(originals))
        night, sale = detect_episodes(windows)
        self.assertEqual((night['family'], sale['family']), (AVAILABILITY, LATENCY))
        self.assertEqual(night['services'], ['api-gateway', 'payments-svc'])
        self.assertEqual({e['values']['observed_pct'] for e in night['triggers']}, {27, 71})
        self.assertEqual(night['health'], 'recovered')
        self.assertEqual(len(night['recoveries']), 2)
        self.assertTrue(all(originals[e['line'] - 1]['record']['level'] == 'WARN' for e in sale['triggers']))
        self.assertEqual({e['metric'] for e in sale['triggers']}, {'worker_utilization', 'p95_ms'})
        self.assertEqual(len([w for w in windows if w['rule_families']]), 3)
        by_id = {row['event_id']: row for row in originals}
        for ep in (night, sale):
            for evidence in ep['triggers'] + ep['recoveries']:
                row = by_id[evidence['event_id']]
                self.assertEqual((evidence['line'], evidence['source_id'], evidence['object_key']),
                                 (row['line'], row['source_id'], row['object_key']))
        quiet = [w for w in windows if w['start'] == '2026-12-01T23:30:00+00:00']
        self.assertTrue(quiet)
        self.assertTrue(all(w['features']['error_count'] == 0 and not w['rule_families'] for w in quiet))

    def test_window_edge_pairing_and_distance_cutoff(self):
        pool = item(1, 119, 'payments-svc', 'thread_pool_saturated', workers_busy=4, workers_max=4)
        def p95(t):
            return item(2, t, 'payments-svc', 'latency_p95', p95_ms=4000, window_s=60)
        for seconds in (120, 239):
            windows = build_windows([p95(seconds), pool, pool])
            ep, = detect_episodes(windows)
            self.assertEqual(len(ep['window_keys']), 2)
            self.assertEqual(sum(w['features']['event_count'] for w in windows), 2)
        self.assertEqual(detect_episodes(build_windows([pool, p95(240)])), [])

    def test_bounds_recovery_and_fresh_episode(self):
        normal = item(2, 45, 'api-gateway', 'gateway_rate_normal', status=504, observed_pct=0.1)
        first, second, third = detect_episodes(build_windows([gateway(1, 5), normal, gateway(3, 65), gateway(4, 840)]))
        self.assertEqual([ep['health'] for ep in (first, second, third)], ['recovered', 'breach_observed', 'breach_observed'])
        self.assertEqual([t['event_id'] for t in first['recoveries']], ['id-2'])
        self.assertEqual(len(detect_episodes(build_windows([gateway(1, 5), gateway(2, 719)]))), 1)
        self.assertEqual(len(detect_episodes(build_windows([gateway(1, 5), gateway(2, 720)]))), 1)
        self.assertEqual(len(detect_episodes(build_windows([gateway(1, 5), gateway(2, 840)]))), 2)

    def test_no_eligibility_from_labels_booleans_invalid_samples_or_context(self):
        cases = [gateway(1, 15, observed=4.9, baseline=0), gateway(2, 20, observed=6, baseline=2),
                 item(3, 15, 'notification-svc', 'gateway_504_spike', status=504, observed_pct=100, baseline_pct=0),
                 item(4, 15, 'api-gateway', 'gateway_504_spike', status=504, observed_pct=100, baseline_pct=False),
                 item(5, 15, 'api-gateway', 'gateway_504_spike', status=504, observed_pct=100, baseline_pct=0, sample_count=0),
                 item(6, 15, 'api-gateway', 'sale_traffic', observed_rps=4000, baseline_rps=1000),
                 item(7, 15, 'payments-svc', 'thread_pool_saturated', workers_busy=0, workers_max=0),
                 item(8, 15, 'payments-svc', 'latency_p95', p95_ms=9999, window_s=0),
                 item(9, 15, 'api-gateway', 'gateway_504_spike', status=504, observed_pct=20),
                 item(10, 15, 'api-gateway', 'gateway_504_spike', status=504, observed_pct=99, baseline_pct=0, origin='user')]
        cases[2]['record']['message'] = 'gateway 504 rate rose to 99% above baseline'
        self.assertEqual(detect_episodes(build_windows(cases)), [])

    def test_quiet_missing_and_unmeasured_are_distinct(self):
        coverage = [dict(start=(BASE + timedelta(seconds=10)).isoformat(), end=(BASE + timedelta(minutes=4)).isoformat())]
        event = item(1, 30, 'api-gateway', 'checkout_started', level='INFO')
        quiet, missing = build_windows([event], coverage=coverage, services=['api-gateway'])
        self.assertEqual((quiet['coverage'], quiet['measurement_status']), ('partial', 'unknown'))
        self.assertEqual(quiet['features'], dict(event_count=1, warn_count=0, error_count=0, request_count=1))
        self.assertEqual((missing['coverage'], missing['features']), ('missing', {}))
        self.assertFalse(quiet['rule_families'] or missing['rule_families'])
        with self.assertRaisesRegex(ValueError, 'coverage'):
            build_windows([gateway(1, 240)], coverage=coverage, services=['api-gateway'])
