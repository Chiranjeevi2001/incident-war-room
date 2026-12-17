"""Deterministic local ports for testing the compiled investigation graph on a synthetic replay."""
from collections import Counter, defaultdict
from types import SimpleNamespace

from Agents.guardrails import reject_secret_exfiltration
from Agents.models import Chunk, EvidenceBatch, Event, RankingBatch, TimelineBatch
from Application.incident_signals import diagnose, pool_chain


class ReplayGuard:
    async def check(self, text):
        reject_secret_exfiltration(text)


class ReplayEvidence:
    def __init__(self, snapshots):
        self.originals = {}
        for snap in snapshots:
            dataset = snap['dataset_id']
            self.originals[dataset] = {r['event_id']: Event(dataset_id=dataset, event_id=r['event_id'], **r['record'],
                original_timestamp=r['record']['timestamp'], source_ref=dict(source_id=r['source_id'], object_key=r['object_key'],
                line_number=r['line'])) for r in snap['records']}

    async def resolve(self, dataset, ids, plan, policy):
        if dataset not in policy.dataset_ids:
            raise PermissionError('Dataset outside replay scope')
        events = self.originals[dataset]
        return [e for i in ids if (e := events.get(i)) and e.service in plan.services and e.service in policy.services
                and plan.window.start <= e.timestamp < plan.window.end]

    async def search(self, dataset, plan, policy):
        if dataset not in policy.dataset_ids:
            raise PermissionError('Dataset outside replay scope')
        scoped = await self.resolve(dataset, self.originals[dataset], plan, policy)
        # Select specific structured measurements, changes, and failed requests first;
        # routine redacted traffic still participates in the original counts. Cap repeated kinds.
        def rank(e):
            fields = e.fields
            measured = any(k in fields for k in ('observed_pct', 'observed_rps', 'p95_ms', 'workers_max', 'previous', 'pool_max', 'timeout_ms', 'status'))
            return (not measured, e.level == 'INFO', e.timestamp, e.event_id)
        buckets, counts = defaultdict(list), Counter()
        ranked = sorted(scoped, key=rank)
        structured = [e for e in ranked if not rank(e)[0]]
        for e in structured or ranked:
            kind = (e.service, e.fields.get('event'), e.level)
            if counts[kind] >= 2 or len(buckets[e.service]) >= 14:
                continue
            counts[kind] += 1
            buckets[e.service].append(e.event_id)
        return EvidenceBatch(coverage='complete', warnings=['Local synthetic replay with deterministic selection of representative records.'],
            chunks=[Chunk(dataset_id=dataset, chunk_id=svc, service=svc, window=plan.window,
                          event_ids=ids, sanitized_text='Selected redacted source records') for svc, ids in sorted(buckets.items())])

    async def rank(self, question, candidates, plan, policy):
        return RankingBatch(chunks=candidates)

    async def timeline(self, dataset, chunks, groups, plan, policy):
        return TimelineBatch(events=await self.resolve(dataset, [i for c in chunks for i in c.event_ids], plan, policy))


class ReplayRoles:
    def __init__(self, evidence):
        self.events = {e.event_id: e for rows in evidence.originals.values() for e in rows.values()}
        self.calls = Counter()

    def diagnose(self, payload):
        # Only original records whose IDs are actually visible to this role may contribute.
        records = []
        for entry in payload.get('timeline', []):
            if e := self.events.get(entry['event_id']):
                records.append(SimpleNamespace(**e.model_dump(), when=e.timestamp))
        chain = pool_chain(records, records)
        if chain:
            change, failure, _, _ = chain
            msg = (f"The {failure.service} database pool limit fell from {change.fields['previous']} to {change.fields['current']}. "
                   'The pool then exhausted and the same request timed out in payments and the gateway.')
            return msg, [e.event_id for e in chain], 'RB-07'
        result = diagnose(records, payload.get('question', ''))
        if result and result[2]:
            events, summary, runbook = result
            return summary, [e.event_id for e in events], runbook['id']
        return None

    async def invoke(self, role, payload, model):
        self.calls[role] += 1
        if role == 'commander':
            result = {'plan': {'window':payload['authorized_window'], 'services':payload['allowed_services'],
                               'search_query':payload['question']}}
        elif role == 'analyst':
            result = {'hypotheses': []}
            if found := self.diagnose(payload):
                message, ids, _ = found
                result['hypotheses'].append(dict(summary=message, supporting_event_ids=ids, confidence='medium',
                                                confidence_reason='A structured observation chain is present in the replay records.'))
        elif role == 'skeptic':
            found = self.diagnose(payload)
            supported = bool(found and payload['hypotheses'] and set(found[1]) == set(payload['hypotheses'][0]['supporting_event_ids']))
            result = dict(verdict='supported' if supported else 'insufficient_evidence', actionable_incident=supported,
                          reason='The replay evidence chain was verified.' if supported else 'The required observations did not resolve.')
        elif role == 'runbook':
            hypothesis = payload['hypotheses'][0]
            support = [{'event_id': i} for i in hypothesis['supporting_event_ids']]
            diagnosis = self.diagnose(dict(timeline=support, question=hypothesis['summary']))
            result = dict(runbook_id=diagnosis[2] if diagnosis else None, reason='Matched to the independently observed service records.')
        elif role in ('followup_route', 'followup_answer'):
            result = dict(text='These records were retained from the preceding investigation.',
                          cited_event_ids=[e['event_id'] for e in payload.get('timeline', [])[:2]])
            if role == 'followup_route':
                result = dict(needs_investigation=False, reason='Local replay can summarize retained evidence.',context_answer=result)
        elif role == 'scribe':
            h = payload['hypotheses'][0]
            result = dict(text='Local synthetic replay. '+h['summary'], cited_event_ids=h['supporting_event_ids'])
        else:
            raise ValueError('Role unavailable in deterministic replay')
        return model.model_validate(result)
