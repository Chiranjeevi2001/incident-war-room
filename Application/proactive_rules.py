"""Numeric checkout rules on original, redacted source records from one authorized feed."""
from bisect import bisect_left
from collections import defaultdict
from datetime import datetime, timedelta, timezone
import math


RULE_VERSION = 'checkout-v1'
WINDOW = timedelta(minutes=2)
EPISODE_GAP = timedelta(minutes=10)
AVAILABILITY = 'checkout_availability'
LATENCY = 'checkout_latency'
GATEWAY_504_MIN_PCT = 5
GATEWAY_504_RISE_PP = 5
PAYMENT_SUCCESS_DROP_PP = 10
HIGH_P95_MS = 4000


def measurement_threshold(metric, values):
    # Rate thresholds require the baseline observed for this measurement.
    baseline = values.get('baseline_pct')
    if metric == 'gateway_504_pct' and baseline is not None:
        return max(GATEWAY_504_MIN_PCT, baseline + GATEWAY_504_RISE_PP)
    if metric == 'payment_success_pct' and baseline is not None:
        return baseline - PAYMENT_SUCCESS_DROP_PP
    if metric == 'p95_ms':
        return HIGH_P95_MS
    if metric == 'worker_utilization':
        return 1  # The worker rule requires busy == capacity.
    return None


def instant(value):
    timestamp = datetime.fromisoformat(value.replace('Z', '+00:00')) if isinstance(value, str) else value
    if timestamp.tzinfo is None or timestamp.utcoffset() is None:
        raise ValueError('Expected a timezone-aware event timestamp')
    return timestamp.astimezone(timezone.utc)


def window_start(timestamp):
    return timestamp.replace(minute=timestamp.minute // 2 * 2, second=0, microsecond=0)


def _number(value, low, high=math.inf):
    return type(value) in (int, float) and math.isfinite(value) and low <= value <= high


def _measurement(service, fields):
    if fields.get('origin') == 'user':
        return None
    name = fields.get('event')
    # Optional counters are denominators supplied by the producer. A stated empty
    # or invalid sample is never evidence. The fixture rates omit denominators.
    if any(type(fields[key]) is not int or fields[key] <= 0
           for key in ('sample_count', 'sample_size', 'request_count') if key in fields):
        return None
    if (service == 'api-gateway' and name in ('gateway_rate_normal', 'gateway_504_spike')
            and fields.get('status') == 504) or (service == 'payments-svc' and name == 'payment_success_rate'):
        observed, baseline = fields.get('observed_pct'), fields.get('baseline_pct')
        if not _number(observed, 0, 100) or ('baseline_pct' in fields and not _number(baseline, 0, 100)):
            return None
        values = {'observed_pct': observed}
        if baseline is not None:
            values['baseline_pct'] = baseline
        if service == 'api-gateway':
            state = 'breach' if baseline is not None and observed >= GATEWAY_504_MIN_PCT and observed - baseline >= GATEWAY_504_RISE_PP else (
                'normal' if observed < GATEWAY_504_MIN_PCT or baseline is not None else 'unknown')
            return 'gateway_504_pct', values, state
        state = 'unknown' if baseline is None else 'breach' if baseline - observed >= PAYMENT_SUCCESS_DROP_PP else 'normal'
        return 'payment_success_pct', values, state
    if service == 'payments-svc' and name == 'latency_p95':
        p95, seconds = fields.get('p95_ms'), fields.get('window_s')
        if _number(p95, 0) and _number(seconds, 1, WINDOW.total_seconds()):
            return 'p95_ms', {'p95_ms': p95, 'window_s': seconds}, 'high' if p95 >= HIGH_P95_MS else 'normal'
    if service == 'payments-svc' and name == 'thread_pool_saturated':
        busy, capacity = fields.get('workers_busy'), fields.get('workers_max')
        if type(busy) is int and type(capacity) is int and 0 <= busy <= capacity and capacity > 0:
            return 'worker_utilization', {'workers_busy': busy, 'workers_max': capacity}, 'high' if busy == capacity else 'normal'
    if service == 'api-gateway' and name == 'sale_traffic':
        if _number(fields.get('observed_rps'), 0) and _number(fields.get('baseline_rps'), 0):
            return 'traffic_rps', {key: fields[key] for key in ('observed_rps', 'baseline_rps')}, 'context'
    return None


def _evidence(event, record, timestamp, measurement):
    metric, values, state = measurement
    return dict(event_id=event['event_id'], source_id=event['source_id'], object_key=event['object_key'],
                line=event['line'], timestamp=timestamp.isoformat(), service=record['service'],
                trace_id=record['trace_id'], message=record['message'], metric=metric, values=values, state=state)


def _new_window(service, start):
    return dict(service=service, start=start.isoformat(), end=(start + WINDOW).isoformat(), coverage='missing',
                features={}, measurement_status='unknown', measurements=[], rule_families=[])


def build_windows(events, *, coverage=None, services=()):
    """Aggregate one snapshot. Coverage is a list of approved half-open {start,end} intervals.

    Empty declared windows have no features. Observed activity without an eligible
    monitor retains counts and an explicit unknown measurement status.
    """
    accepted = frozenset(services)
    by_window, seen = {}, set()
    intervals = sorted((instant(part['start']), instant(part['end'])) for part in (coverage or []))
    for start, end in intervals:
        if end <= start or end - start > timedelta(days=2):
            raise ValueError('Expected a positive coverage interval of at most two days')
        slot = window_start(start)
        while slot < end:
            for service in accepted:
                by_window.setdefault((service, slot), _new_window(service, slot))
            slot += WINDOW
    for event in events:
        record = event['record']
        service = record['service']
        timestamp = instant(record['timestamp'])
        if accepted and service not in accepted or intervals and not any(a <= timestamp < b for a, b in intervals):
            raise ValueError('Original event outside declared service or time coverage')
        if event['event_id'] in seen:
            continue
        seen.add(event['event_id'])
        start = window_start(timestamp)
        key = service, start
        if key not in by_window:
            by_window[key] = _new_window(service, start)
        w = by_window[key]
        if w['coverage'] == 'missing':
            w['coverage'] = 'partial' if intervals and not any(a <= start and start + WINDOW <= b for a, b in intervals) else 'observed'
            w['features'] = dict(event_count=0, warn_count=0, error_count=0, request_count=0)
        f, fields = w['features'], record['fields']
        f['event_count'] += 1
        f['warn_count'] += record['level'] == 'WARN'
        f['error_count'] += record['level'] == 'ERROR'
        # Count an ingress operation once at each service where a request-start event exists.
        f['request_count'] += (service, fields.get('event')) in {('api-gateway', 'checkout_started'), ('payments-svc', 'payment_created')}
        measurement = _measurement(service, fields)
        if measurement:
            evidence = _evidence(event, record, timestamp, measurement)
            metric, values, state = measurement
            if metric == 'worker_utilization':
                value = values['workers_busy'] / values['workers_max']
            else:
                value = values.get('observed_pct', values.get('p95_ms', values.get('observed_rps')))
            aggregate = min if metric == 'payment_success_pct' else max
            f[metric] = aggregate(f.get(metric, value), value)
            w['measurements'].append(evidence)
    windows = sorted(by_window.values(), key=lambda w: (w['start'], w['service']))
    for w in windows:
        w['measurements'].sort(key=lambda m: (m['timestamp'], m['event_id']))
        if any(m['state'] != 'unknown' for m in w['measurements']):
            w['measurement_status'] = 'measured'
    # Attach actual rule verdicts to their evidence windows once correlation is complete.
    for family, _, evidence in _breaches(windows):
        for e in evidence:
            verdicts = by_window[e['service'], window_start(instant(e['timestamp']))]['rule_families']
            if family not in verdicts:
                verdicts.append(family)
    return windows


def _breaches(windows):
    measures = [m for w in windows for m in w['measurements']]
    signals = [(AVAILABILITY, instant(m['timestamp']), [m]) for m in measures if m['state'] == 'breach']
    pools = sorted((instant(m['timestamp']), m['event_id'], m) for m in measures
                   if m['metric'] == 'worker_utilization' and m['state'] == 'high')
    times = [p[0] for p in pools]
    for m in measures:
        if m['metric'] != 'p95_ms' or m['state'] != 'high':
            continue
        stamp = instant(m['timestamp'])
        index = bisect_left(times, stamp)
        neighbors = pools[max(0, index - 1):index + 1]
        if neighbors:
            other, _, pool = min(neighbors, key=lambda p: (abs(stamp - p[0]), p[0], p[1]))
            if abs(other - stamp) <= WINDOW:
                signals.append((LATENCY, max(stamp, other), [pool, m]))
    return signals


def detect_episodes(windows):
    """Coalesce event-time breaches, retaining independent denominators and observed recoveries."""
    windows = list(windows)
    signals = [(stamp, True, family, evidence) for family, stamp, evidence in _breaches(windows)]
    for w in windows:
        for m in w['measurements']:
            if m['state'] == 'normal':
                family = AVAILABILITY if m['metric'] in ('gateway_504_pct', 'payment_success_pct') else LATENCY
                signals.append((instant(m['timestamp']), False, family, [m]))
    episodes, latest, outstanding = [], {}, defaultdict(set)
    for stamp, breach, family, evidence in sorted(signals, key=lambda s: (s[0], s[3][0]['event_id'])):
        episode = latest.get(family)
        if not breach:
            if episode and evidence[0]['metric'] in outstanding[family]:
                episode['recoveries'].extend(evidence)
                outstanding[family].discard(evidence[0]['metric'])
                if not outstanding[family]:
                    episode['health'] = 'recovered'
            continue
        if (not episode or not outstanding[family] or
                window_start(stamp) - (window_start(instant(episode['end'])) + WINDOW) > EPISODE_GAP):
            service = evidence[0]['service']
            summary = 'Checkout availability dropped' if family == AVAILABILITY else 'Checkout latency rose with a full payments worker pool'
            episode = dict(family=family, rule_version=RULE_VERSION, start=stamp.isoformat(), end=stamp.isoformat(),
                           service=service, services=[], summary=summary, triggers=[], recoveries=[], window_keys=[])
            episodes.append(episode)
            latest[family] = episode
            outstanding[family] = set()
        episode['end'] = stamp.isoformat()
        episode['health'] = 'breach_observed'
        outstanding[family].update(e['metric'] for e in evidence)
        episode['triggers'].extend(evidence)
    for ep in episodes:
        ep['triggers'] = sorted({e['event_id']: e for e in ep['triggers']}.values(), key=lambda e: (e['timestamp'], e['event_id']))
        ep['services'] = sorted({e['service'] for e in ep['triggers']})
        if 'api-gateway' in ep['services']:
            ep['service'] = 'api-gateway'
        keys = {(window_start(instant(e['timestamp'])).isoformat(), e['service']) for e in ep['triggers']}
        ep['window_keys'] = [dict(start=start, service=service) for start, service in sorted(keys)]
    return episodes
