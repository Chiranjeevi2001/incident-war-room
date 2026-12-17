"""Capture four synthetic READY receipts through the local inbox, queue and compiled graph."""
import argparse
from contextlib import nullcontext
from collections import Counter
from datetime import datetime
from itertools import product
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep

from fastapi.testclient import TestClient

from API.proactive import dispatch_one, score_pending
from API.proactive_store import now
from evaluation.proactive_replay import create_app, overlapping_checkout_snapshot, read_snapshots, score_reader


# Ground truth for the held-out October generator. These expectations are never model input.
FACTS = {
    'checkout_availability': [
        ('Pool limit changed from 50 to 5', 'deploy-svc', 'config_applied', dict(previous=50, current=5, target='fraud-svc', setting='db_pool_max')),
        ('Fraud pool exhausted', 'fraud-svc', 'pool_exhausted', dict(pool_max=5, waited_ms=2900)),
        ('Payment timed out waiting for fraud scoring', 'payments-svc', 'fraud_score_timeout', dict(timeout_ms=3000)),
        ('Gateway returned 504', 'api-gateway', 'upstream_timeout', dict(status=504)),
    ],
    'checkout_latency': [
        ('Traffic rose fourfold', 'api-gateway', 'sale_traffic', dict(baseline_rps=1000, observed_rps=4000)),
        ('All 64 payment workers were busy', 'payments-svc', 'thread_pool_saturated', dict(workers_busy=64, workers_max=64)),
        ('Checkout p95 reached eight seconds', 'payments-svc', 'latency_p95', dict(p95_ms=8000)),
    ],
}
TRIGGER_VALUES = {
    'checkout_availability': {'gateway_504_pct': {'observed_pct': 27, 'baseline_pct': 0.2},
                              'payment_success_pct': {'observed_pct': 71, 'baseline_pct': 98.6}},
    'checkout_latency': {'worker_utilization': {'workers_busy': 64, 'workers_max': 64},
                         'p95_ms': {'p95_ms': 8000, 'window_s': 60}},
    None: {},
}
CASES = (
    ('01-night-spike', 'checkout_availability', 'new_case'),
    ('02-quiet', None, None),
    ('03-sale-spike', 'checkout_latency', 'new_case'),
    ('04-night-overlap', 'checkout_availability', 'same_signal'),
)


def write(path, contents):
    with path.open('x', encoding='utf-8') as handle:
        json.dump(contents, handle, indent=2, ensure_ascii=False, allow_nan=False)
        handle.write('\n')


def receipt_links(page, dataset_id):
    return [(case, obs['reason']) for case in page['cases'] for obs in case['reuse']['observations']
            if obs['dataset_id'] == dataset_id]


def get(client, path, **kwargs):
    response = client.get(path, **kwargs)
    response.raise_for_status()
    return response.json()


def wait_until_settled(client, snapshot, timeout):
    deadline = monotonic() + timeout
    while True:
        page = get(client, '/api/v1/proactive', params={'limit': 500})
        links = receipt_links(page, snapshot['dataset_id'])
        if all(c['status'].startswith('awaiting_') or c['status'] in ('completed', 'failed', 'recovery_required') for c, _ in links):
            return page, False
        if monotonic() >= deadline:
            return page, True
        sleep(0.05)


def score_facts(events, family):
    facts, candidates = [], []
    for label, service, kind, fields in FACTS[family]:
        matches = [e for e in events if e['service'] == service and e['fields'].get('event') == kind
                   and all(e['fields'].get(k) == v for k, v in fields.items())]
        if family == 'checkout_latency':
            matches = [e for e in matches if e['level'] == 'WARN']
        facts.append(dict(fact=label, evidence_ids=[e['event_id'] for e in matches], matched=bool(matches)))
        candidates.append(matches)
    # The configuration change has its own trace. Only the failing payment hops must share one.
    def connected(chain):
        stamps = [datetime.fromisoformat(e['timestamp']) for e in chain]
        traces = {e['trace_id'] for e in chain[1:]}
        one_trace = len(traces) == 1 and bool(next(iter(traces)))
        return stamps == sorted(stamps) and (family != 'checkout_availability' or one_trace)
    return facts, any(connected(chain) for chain in product(*candidates))


def verify_hypothesis(client, case, snapshot):
    route = '/api/v1/investigations/' + case['investigation_id']
    detail = get(client, route)
    first = next(iter(detail['hypotheses']), {})
    cited = list(dict.fromkeys(first.get('supporting_event_ids', [])))
    indexed = {r['event_id']: r for r in snapshot['records']}
    verified, unresolved = [], []
    for event_id in cited:
        row = indexed.get(event_id)
        if row is None:
            unresolved.append(event_id)
            continue
        response = client.get(route + '/evidence/' + event_id)
        if response.status_code != 200:
            unresolved.append(event_id)
            continue
        event = response.json()['item']
        source = event['source_ref']
        trustworthy = (event['dataset_id'] == snapshot['dataset_id'] and event['event_id'] == event_id
                       and source['object_key'] == row['object_key'] and source['source_id'] == row['source_id']
                       and source['line_number'] == row['line'] and event['fields'] == row['record']['fields']
                       and event['message'] == row['record']['message'] and event['original_timestamp'] == row['record']['timestamp']
                       and all(event[k] == row['record'][k] for k in ('service', 'level', 'trace_id')))
        if trustworthy:
            verified.append(event)
        else:
            unresolved.append(event_id)
    facts, ordered = score_facts(verified, case['family'])
    snippets = [dict(event_id=e['event_id'], time=e['original_timestamp'], level=e['level'], service=e['service'],
                     trace_id=e['trace_id'], event=e['fields'].get('event'), message=e['message'],
                     source=f"{e['source_ref']['object_key']}#L{e['source_ref']['line_number']}") for e in verified]
    return dict(status=detail['status'], question=detail['question'], top_hypothesis=first.get('summary'),
                cited_source_lines=snippets, unresolved_citations=unresolved, expected_facts=facts,
                facts_covered=sum(f['matched'] for f in facts), facts_expected=len(facts),
                chronological_chain_supported=ordered, cited_chain_pass=bool(cited and not unresolved and ordered),
                approval_gate=(detail['current_action'] or {}).get('type'), semantic_grade='manual review of wording')


def capture(client, app, snapshot, expected, scorer, timeout, gemini):
    name, family, reason = expected
    before = {r['id'] for r in app.state.store.list()}
    calls_before = app.state.replay_role_calls.copy()
    external = getattr(app.state, 'gemini_calls', [])
    calls_start = len(external)
    start = monotonic()
    app.state.proactive.project(dict(snapshot, ready_at=now()))
    while score_pending(app.state.proactive, scorer):
        pass
    while client.portal.call(dispatch_one, app, app.state.proactive):
        pass
    page, timed_out = wait_until_settled(client, snapshot, timeout)
    elapsed = round((monotonic() - start) * 1000, 2)
    after = {r['id'] for r in app.state.store.list()}
    links = receipt_links(page, snapshot['dataset_id'])
    windows = [w for w in page['windows'] if w['dataset_id'] == snapshot['dataset_id']]
    if len(windows) != len(snapshot['windows']):
        raise ValueError('Receipt windows were truncated; evidence collection is incomplete')
    signals = {m['event_id']: m for w in windows for m in w['measurements']}
    trigger = [dict(event_id=m['event_id'], metric=m['metric'], service=m['service'], values=m['values'], time=m['timestamp'],
                    source=f"{m['object_key']}#L{m['line']}")
               for case, _ in links for e in case['evidence'] if (m := signals.get(e['event_id']))]
    new_graphs = after - before
    expected_graphs = int(reason == 'new_case')
    actual_links = [(c['family'], why) for c, why in links]
    correct = (len(new_graphs) == expected_graphs and actual_links == ([(family, reason)] if reason else []))
    measurement_match = ({m['metric']: m['values'] for m in trigger} == TRIGGER_VALUES[family]
                         and len(trigger) == len(TRIGGER_VALUES[family]))
    if reason == 'same_signal':
        correct = correct and all(c['investigation_id'] in before for c, _ in links)
    deltas = app.state.replay_role_calls - calls_before
    model_calls = [{k: c[k] for k in ('family', 'model', 'status', 'elapsed_ms', 'started_at', 'candidate_count',
                                       'summary', 'supporting_event_ids', 'error_code') if k in c}
                   for c in external[calls_start:]]
    result = dict(ingestion=name, dataset_id=snapshot['dataset_id'], covered_local=snapshot['coverage'],
                  input_events=len(snapshot['records']), service_windows=len(windows),
                  flagged_rule_windows=sum(w['rule'] == 'flagged' for w in windows),
                  shadow_verdict_windows=dict(Counter(w['shadow']['verdict'] for w in windows)),
                  expected_decision=reason or 'quiet', links=[dict(reason=why, family=c['family'],
                    case_id=c['id'], investigation_id=c['investigation_id'], opening_dataset=c['dataset_id']) for c, why in links],
                  trigger_signals=trigger, new_graphs=len(new_graphs), trigger_decision_pass=correct, trigger_measurements_pass=measurement_match,
                  ready_to_settled_ms=elapsed, wait_timed_out=timed_out, observed_role_invocations=dict(deltas),
                  analyst_mode='oci-gemini' if gemini else 'deterministic replay', gemini_calls=model_calls,
                  investigations=[verify_hypothesis(client, c, snapshot) for c, _ in links if c['investigation_id'] in new_graphs])
    return result


def run(out, *, scores=None, gemini=False, timeout=120, state_dir=None):
    snapshots = read_snapshots(None)
    scorer = score_reader(scores, snapshots)
    snapshots.append(overlapping_checkout_snapshot(snapshots[0]))
    out.mkdir(parents=True, exist_ok=False)
    results = []
    if state_dir is None:
        workspace = TemporaryDirectory()
    else:
        state_dir.mkdir(mode=0o700, parents=True, exist_ok=False)
        workspace = nullcontext(state_dir)
    with workspace as tmp:
        options = dict(gemini_analyst=True) if gemini else {}
        app = create_app(None, Path(tmp), wait_for_ready=True, with_overlap=True, **options)
        with TestClient(app, base_url='http://localhost') as client:
            for expected, snapshot in zip(CASES, snapshots, strict=True):
                result = capture(client, app, snapshot, expected, scorer, timeout, gemini)
                results.append(result)
                write(out / (expected[0] + '.json'), result)
                if result['wait_timed_out']:
                    break  # Prevent a slow prior turn from being attributed to a subsequent receipt.
    investigations = [r for c in results for r in c['investigations']]
    summary = dict(analyst_mode='OCI Gemini 2.5 Flash' if gemini else 'deterministic replay',
                   corpus='seed 42, 300000 events, October 13–14 2026 IST, held-out synthetic slices',
                   shadow_source='saved Oracle scores matched to window digest' if scores else 'unavailable',
                   trigger_accuracy={'matched': sum(c['trigger_decision_pass'] for c in results), 'total_run': len(results), 'expected': len(CASES)},
                   trigger_measurements={'matched': sum(c['trigger_measurements_pass'] for c in results), 'expected': len(CASES)},
                   cited_chain_accuracy={'matched': sum(c['cited_chain_pass'] for c in investigations), 'scored': len(investigations), 'expected': 2},
                   model_route='OCI Ashburn via Google' if gemini else 'offline',
                   timing_basis='Wall time from local READY projection through settled graph/checkpoint polling. Embedding and generator time excluded.',
                   findings='Only the first hypothesis is scored. Facts must resolve to exact synthetic source lines. Review wording separately.',
                   source_scope='Local generator and READY receipts; Oracle ingest and embeddings are outside this replay.',
                   model_calls_total=sum(len(c['gemini_calls']) for c in results),
                   settled_all=len(results) == len(CASES) and not any(c['wait_timed_out'] for c in results))
    write(out / 'summary.json', summary)
    return summary


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', required=True, type=Path, help='New directory for shareable receipt evidence')
    parser.add_argument('--scores', type=Path, help='Optional saved Oracle shadow-score file matching the held-out feature digest')
    parser.add_argument('--gemini-analyst', action='store_true', help='Use OCI Gemini on fixed synthetic spike observations')
    parser.add_argument('--state-dir', type=Path, help='New private directory to keep the tested graph available for local UI review')
    args = parser.parse_args()
    print(json.dumps(run(args.out, scores=args.scores, gemini=args.gemini_analyst, state_dir=args.state_dir), indent=2))
