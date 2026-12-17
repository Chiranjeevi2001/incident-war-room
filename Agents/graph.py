"""LangGraph investigation workflow. Dependencies are injected by the backend."""
import json
import inspect
import logging
import os
import re
import asyncio
from collections import Counter
from datetime import datetime, timedelta, timezone
from functools import wraps
from pathlib import Path
from time import monotonic
from uuid import uuid4, uuid5, NAMESPACE_URL

from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from .models import (AnalystResult, CommanderResult, Event, EvidenceBatch, FollowupRoute, IncidentState, Plan, RankingBatch,
                     Report, RunbookResult, SkepticResult, TimelineBatch, Window)
from .policy import expand_followup_window, validate_citations, validate_plan, validate_request
from .guardrails import GuardrailRejected, check_evidence, evidence_batches
from .runbook_catalog import publish_runbook
from .processing import broad_incident_question
from .stage_timing import time_stage

CATALOG = Path(os.getenv("PAYLOOM_RUNBOOK_CATALOG", Path(__file__).resolve().parents[1] / "syntheticDataGenerator/data/runbooks.json"))
SERVICE_MAP = Path(__file__).resolve().parents[1] / "syntheticDataGenerator/data/service_map.json"
logger = logging.getLogger(__name__)


def is_count_question(question):
    return bool(re.search(r'\b(how many|number of|count of|distinct)\b', question, re.IGNORECASE))


def aggregate_target(question, events):
    """Derive a unique event type from the question and already-seen evidence."""
    if not is_count_question(question):
        return None
    field = next((key for noun, key in [('payment','payment_id'),('transaction','transaction_id'),('request','request_id')]
                  if re.search(r'\b'+noun+r's?\b', question, re.IGNORECASE)), None)
    if not field:
        return None
    def words(value):
        tokens = re.findall(r'[a-z]+', value.lower())
        return {('retry' if token in {'retry','retries'} else 'exhaust' if token in {'exhaust','exhausted'} else token)
                for token in tokens if len(token) >= 4}
    query = words(question) - {'many','number','count','distinct','payment','payments','transaction','transactions','request','requests','during','afternoon'}
    candidates = {}
    for event in events:
        name = event.fields.get('event')
        if (not isinstance(name, str) or not re.fullmatch(r'[A-Za-z0-9_]{1,128}', name)
                or not event.fields.get(field)):
            continue
        key = (event.service, name)
        candidates[key] = len(query & (words(name) | words(event.service)))
    ranked = sorted(candidates.items(), key=lambda item: (-item[1], item[0]))
    if not ranked or ranked[0][1] < 2 or (len(ranked) > 1 and ranked[0][1] == ranked[1][1]):
        return None
    return {'service':ranked[0][0][0], 'event_name':ranked[0][0][1], 'field':field}


def safe_sampled_count(question, report):
    """Never present a sampled timeline as a complete distinct-item count."""
    if is_count_question(question):
        return Report(text=f'A complete count cannot be established from the sampled evidence for this question: {question[:500]}. The selected source records do not establish the incident-wide total.', cited_event_ids=[])
    return report


def safe_sampled_absence(question, report):
    """Do not turn a sampled search into an incident-wide absence claim."""
    yes_no = re.match(r'^\s*(did|does|do|was|were|is|are|has|have|had)\b', question, re.IGNORECASE)
    uncertainty = re.search(r'\b(insufficient|cannot determine|can.t determine|not enough|unable to determine|no evidence (?:in|from) (?:the )?selected)\b', report.text, re.IGNORECASE)
    denial = re.search(r"\b(did not|didn't|does not|doesn't|were not|was not|never|no|none)\b", report.text, re.IGNORECASE)
    definitive = re.search(r"\b(did not|didn't|does not|doesn't|were not|was not|never|none)\b", report.text, re.IGNORECASE)
    if yes_no and denial and (definitive or not uncertainty):
        return Report(text=f'The selected evidence is insufficient to answer: {question[:500]}. A complete scoped check is needed before ruling out missing records or failures.', cited_event_ids=[])
    return report


def insufficient_evidence_report(question, timeline):
    """Show literal selected observations without inferring a population outcome."""
    observations = [event for event in timeline if event.get('message', '').strip()][:3]
    text = f'The selected evidence is insufficient to answer: {question[:500]}. '
    if observations:
        text += 'Selected source records show: ' + '; '.join(
            f"{event['service']}: {event['message'][:300]}" for event in observations
        ) + '. '
    text += 'The search returns a sample and cannot rule out other evidence in the requested window.'
    return Report(text=text, cited_event_ids=[event['event_id'] for event in observations])


def model_evidence(events, required_ids=(), budget=14000):
    """Select bounded model context; the full evidence remains in graph state."""
    required = set(required_ids)
    known = {event.event_id for event in events}
    if not required <= known:
        raise ValueError("Required evidence is missing from the timeline")

    def model_time(value):
        # Human-readable, offset-aware time avoids OCI's phone-number false
        # positive on ISO timestamps. Exact source timestamps stay in state.
        offset = value.strftime("%z")
        offset = f"{offset[:3]}h{offset[3:]}m" if offset else "+00h00m"
        fraction = f".{value.microsecond:06d}" if value.microsecond else ""
        return value.strftime("%Y %b %d %Hh%Mm%S") + fraction + "s UTC" + offset

    def compact(event):
        original = datetime.fromisoformat(event.original_timestamp.replace("Z", "+00:00")) if event.original_timestamp else None
        return {"event_id": event.event_id, "timestamp": model_time(event.timestamp),
                "original_timestamp": model_time(original) if original else None,
                "service": event.service, "level": event.level, "trace_id": event.trace_id,
                "message": event.message, "fields": event.fields}

    def priority(event):
        change = event.service == "deploy-svc" or ("previous" in event.fields and "current" in event.fields)
        return (event.event_id not in required, not change, event.level not in {"ERROR", "WARN"}, event.timestamp, event.event_id)

    selected, length, per_signal = [], 2, Counter()
    for event in sorted(events, key=priority):
        if len(selected) >= 60:
            if event.event_id in required:
                raise ValueError("Required evidence exceeds the timeline line budget")
            continue
        kind = event.fields.get("event")
        signal = (event.service, event.level, kind) if isinstance(kind, str) and kind else None
        is_change = event.service == "deploy-svc" or ("previous" in event.fields and "current" in event.fields)
        # Keep several individual examples per signal; don't let a flood of
        # near-identical request errors crowd out independent evidence types.
        if signal and not is_change and event.event_id not in required and per_signal[signal] >= 4:
            continue
        item = compact(event)
        size = len(json.dumps(item, default=str)) + 2
        if length + size > budget:
            if event.event_id in required:
                raise ValueError("Required evidence exceeds the model context budget")
            continue
        selected.append((event, item))
        if signal:
            per_signal[signal] += 1
        length += size
    selected.sort(key=lambda pair: (pair[0].timestamp, pair[0].event_id))
    if not required <= {event.event_id for event, _ in selected}:
        raise ValueError("Required evidence exceeds the model context budget")
    return [item for _, item in selected], len(events) - len(selected)


def measured_changes(timeline):
    """Highlight paired measurements already present in the bounded timeline."""
    selected = []
    for item in timeline:
        fields = item.get('fields') or {}
        pairs = {}
        for key, value in fields.items():
            if not isinstance(key, str) or len(key) > 64 or not key.startswith('baseline_') or type(value) not in (int, float):
                continue
            other = 'observed_' + key[len('baseline_'):]
            if type(fields.get(other)) in (int, float):
                pairs[key], pairs[other] = value, fields[other]
                if len(pairs) >= 8:
                    break
        event_type = fields.get('event')
        if pairs and isinstance(event_type, str) and re.fullmatch(r'[A-Za-z0-9_]{1,128}', event_type):
            selected.append({'event_id':item['event_id'], 'service':item['service'],
                             'timestamp':item['timestamp'], 'event_type':event_type, 'measurements':pairs})
        if len(selected) == 5:
            break
    return selected


def include_relevant_measurements(question, timeline, report):
    """Add directly observed paired measurements without asserting causation."""
    stop = {'what','when','where','which','during','about','does','were','have','this','that','from','with','slow'}
    terms = {word for word in re.findall(r'[a-z]{4,}', question.lower()) if word not in stop}
    if not terms:
        return report
    for item in measured_changes(timeline):
        event_terms = set(re.findall(r'[a-z]{4,}', (item['event_type']+' '+item['service']).lower()))
        if not terms & event_terms:
            continue
        pairs = item['measurements']
        if not any(pairs[key] != pairs.get('observed_'+key[len('baseline_'):]) for key in pairs if key.startswith('baseline_')):
            continue
        observation = ', '.join(f'{key}={value}' for key, value in pairs.items())
        label = item['event_type'].replace('_',' ') or item['service']
        text = report.text + f' Related measurement (not independently established as the cause): {label}, {observation}.'
        return Report(text=text, cited_event_ids=list(dict.fromkeys([*report.cited_event_ids,item['event_id']])))
    return report


def include_preceding_configuration(timeline, report):
    """Keep a directly observed change related to a cited failure visible."""
    for index in range(len(timeline) - 1, -1, -1):
        change = timeline[index]
        fields = change.get('fields') or {}
        target, setting = fields.get('target'), fields.get('setting')
        previous, current = fields.get('previous'), fields.get('current')
        if (change.get('service') != 'deploy-svc' or not isinstance(target, str)
                or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', target)
                or not isinstance(setting, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', setting)
                or type(previous) not in (int, float) or type(current) not in (int, float)
                or previous == current or setting.lower() in report.text.lower()):
            continue
        if not any(event['event_id'] in report.cited_event_ids and event.get('service') == target
                   and event.get('level') in {'WARN', 'ERROR'} for event in timeline[index + 1:]):
            continue
        text = (report.text + f' A preceding configuration record for {target} changed {setting} '
                f'from {previous} to {current}; its causal role is not established by timing alone.')
        return Report(text=text, cited_event_ids=list(dict.fromkeys([*report.cited_event_ids, change['event_id']])))
    return report


def instrument_node(name, fn, on_progress=None):
    """Log lifecycle and duration without logging prompts or evidence."""
    def progress(status, state):
        if on_progress:
            try:
                on_progress(name, status, state)
            except Exception as exc:
                logger.error("progress callback failed error_type=%s", type(exc).__name__)

    async def async_progress(status, state):
        task = asyncio.create_task(asyncio.to_thread(progress, status, state))
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            await task
            raise

    if inspect.iscoroutinefunction(fn):
        @wraps(fn)
        async def async_node(state):
            started = monotonic()
            logger.info("investigation id=%s node=%s status=started", getattr(state, 'incident_id', None), name)
            await async_progress("started", state)
            try:
                with time_stage(name):
                    result = await fn(state)
            except Exception as exc:
                # LangGraph interrupts are control flow, not failures.
                from langgraph.errors import GraphInterrupt
                if isinstance(exc, GraphInterrupt):
                    logger.info("investigation node=%s status=paused", name)
                    await async_progress("paused", state)
                else:
                    logger.error("investigation node=%s status=failed error_type=%s", name, type(exc).__name__)
                    await async_progress("failed", state)
                raise
            logger.info("investigation id=%s node=%s status=completed elapsed_ms=%d", getattr(state, 'incident_id', None), name, (monotonic() - started) * 1000)
            await async_progress("completed", state)
            return result
        return async_node

    @wraps(fn)
    def sync_node(state):
        started = monotonic()
        logger.info("investigation node=%s status=started", name)
        progress("started", state)
        try:
            with time_stage(name):
                result = fn(state)
        except Exception as exc:
            from langgraph.errors import GraphInterrupt
            if isinstance(exc, GraphInterrupt):
                logger.info("investigation node=%s status=paused", name)
                progress("paused", state)
            else:
                logger.error("investigation node=%s status=failed error_type=%s", name, type(exc).__name__)
                progress("failed", state)
            raise
        logger.info("investigation node=%s status=completed elapsed_ms=%d", name, (monotonic() - started) * 1000)
        progress("completed", state)
        return result
    return sync_node


def build_graph(*, agent, guardrails, evidence, processing, policy, checkpointer, on_progress=None):
    """Compile a graph bound to one trusted principal and authorized scope."""
    catalog = json.loads(CATALOG.read_text())
    service_map = json.loads(SERVICE_MAP.read_text())
    known_services = set(service_map.get("services", {}))
    if not known_services:
        raise ValueError("Service map contains no services")
    # Do not suggest services outside the caller's access scope to the model.
    # Enforcement remains in validate_plan even if the model ignores its input.
    permitted_map = dict(service_map)
    permitted_map["services"] = {
        name: {**details, "calls": [target for target in details.get("calls", []) if target in policy.services]}
        for name, details in service_map["services"].items() if name in policy.services
    }

    async def guard(state):
        validate_request(state, policy)
        await guardrails.check(state.question)
        return {"status": "investigating"}

    async def followup_route(state):
        memory = state.incident_memory
        plan = Plan.model_validate(memory['retrieval_plan'])
        validate_plan(plan, policy)
        changed_scope = ((state.followup_explicit_time and state.incident_time is not None
                          and not plan.window.start <= state.incident_time < plan.window.end)
                         or (state.followup_explicit_service and state.service_hint not in plan.services))
        clock = re.search(r"\b([01]?\d|2[0-3]):([0-5]\d)\s*(IST|UTC)\b", state.question, re.IGNORECASE)
        if clock and re.match(r"\s*(?:investigate|check|search|look into)\b", state.question, re.IGNORECASE):
            zone = timezone(timedelta(hours=5, minutes=30)) if clock[3].upper() == 'IST' else timezone.utc
            start = plan.window.start.astimezone(zone)
            requested = start.replace(hour=int(clock[1]), minute=int(clock[2]), second=0, microsecond=0)
            if requested < start:
                requested += timedelta(days=1)
            changed_scope |= requested >= plan.window.end
        if changed_scope:
            return {'followup_route':'consent', 'followup_new_scope':True,
                    'clarification_question':'The requested scope is outside the saved investigation.'}
        summary = {'report':(memory.get('report') or {}).get('text', '')[:1500],
                   'hypotheses':[{'summary':item.get('summary', '')[:500], 'unknowns':[str(value)[:200] for value in item.get('unknowns', [])[:3]]} for item in (memory.get('hypotheses') or [])[:3]],
                   'report_review':(memory.get('report_review') or {}).get('decision'),
                   'coverage':memory.get('coverage'), 'warnings':[str(item)[:200] for item in (memory.get('retrieval_warnings') or [])[:3]]}
        candidates = [Event.model_validate(item) for item in memory.get('timeline') or []]
        if any(event.dataset_id != state.dataset_id or event.service not in policy.services
               or not plan.window.start <= event.timestamp < plan.window.end for event in candidates):
            raise PermissionError('Prior incident evidence is outside scope')
        cited_ids = set((memory.get('report') or {}).get('cited_event_ids') or [])
        sample, _ = model_evidence([event for event in candidates if event.event_id in cited_ids], budget=3500)
        summary['runbook'] = {key: (memory.get('runbook') or {}).get(key) for key in ('id', 'title', 'risk')}
        summary['remediation_decision'] = (memory.get('review') or {}).get('decision')
        await guardrails.check(json.dumps(summary, default=str))
        for batch in evidence_batches(event for event in candidates if event.event_id in {item['event_id'] for item in sample}):
            await guardrails.check(batch)
        route = await agent.invoke('followup_route', {'question': state.question, 'prior_questions': state.prior_questions, 'prior_answers':state.prior_answers,
                                   'scope': plan.model_dump(mode='json'), 'findings': summary, 'timeline':sample}, FollowupRoute)
        needs_consent = route.needs_investigation or route.new_scope
        if needs_consent:
            await guardrails.check(route.reason)
        draft = route.context_answer
        if draft and (not draft.text.strip() or not set(draft.cited_event_ids) <= {item['event_id'] for item in sample}):
            draft = None
        return {'followup_route':'consent' if needs_consent else 'answer', 'followup_new_scope':route.new_scope,
                'clarification_question':route.reason if needs_consent else None, 'followup_draft':None if needs_consent else draft}

    async def followup_consent(state):
        answer = interrupt({'type': 'followup_consent', 'question': (state.clarification_question or 'This needs another investigation.') + ' Run another investigation?',
                            'reason': state.clarification_question})
        if not isinstance(answer, dict) or answer.get('decision') not in {'yes', 'no'}:
            raise ValueError('Invalid follow-up decision')
        result = {'followup_route': 'investigate' if answer['decision'] == 'yes' else 'answer',
                  'followup_declined':answer['decision'] == 'no'}
        if answer['decision'] == 'yes':
            result['incident_memory'] = None
        if answer['decision'] == 'yes' and state.followup_new_scope and not state.followup_explicit_time:
            result['incident_time'] = None
        return result

    async def followup_answer(state):
        memory = state.incident_memory
        plan = Plan.model_validate(memory['retrieval_plan'])
        validate_plan(plan, policy)
        if state.followup_draft:
            draft = safe_sampled_count(state.question, state.followup_draft)
            if memory.get('coverage') != 'complete' or memory.get('retrieval_warnings'):
                draft = draft.model_copy(update={'text':draft.text + ' The earlier investigation has coverage or search limitations.'})
            await guardrails.check(draft.text)
            cited = set(draft.cited_event_ids)
            return {'report':draft, 'report_id':str(uuid4()), 'retrieval_plan':plan,
                    'timeline':[Event.model_validate(event) for event in memory.get('timeline') or [] if event['event_id'] in cited],
                    'coverage':memory.get('coverage') or 'unknown', 'retrieval_warnings':memory.get('retrieval_warnings') or [],
                    'answer_kind':'context', 'incident_memory':None, 'followup_draft':None, 'status':'completed'}
        prior_report = Report.model_validate(memory['report']) if state.followup_declined and state.followup_new_scope else None
        ids = (list(dict.fromkeys(prior_report.cited_event_ids)) if prior_report else
               list(dict.fromkeys(event['event_id'] for event in memory.get('timeline') or [])))
        events = await evidence.resolve(state.dataset_id, ids, plan, policy)
        if set(ids) != {event.event_id for event in events} or any(event.dataset_id != state.dataset_id or event.service not in policy.services or not plan.window.start <= event.timestamp < plan.window.end for event in events):
            raise PermissionError('Prior incident evidence is unavailable or outside scope')
        await check_evidence(guardrails, events)
        if prior_report:
            report = Report(text='No additional investigation was performed. The earlier investigation found: '
                            + prior_report.text + ' The earlier evidence does not establish what happened in the newly requested scope.',
                            cited_event_ids=prior_report.cited_event_ids)
            if (memory.get('report_review') or {}).get('support_verification') == 'not_independently_verified':
                report = report.model_copy(update={'text':report.text + ' The earlier report contains edits that were not independently verified.'})
            await guardrails.check(report.text)
            return {'report':report, 'report_id':str(uuid4()), 'timeline':events, 'retrieval_plan':plan,
                    'coverage':memory.get('coverage') or 'unknown', 'retrieval_warnings':memory.get('retrieval_warnings') or [],
                    'answer_kind':'context', 'incident_memory':None, 'status':'completed'}
        required = set((memory.get('report') or {}).get('cited_event_ids') or [])
        timeline, omitted = model_evidence(events, required_ids=required, budget=8500)
        runbook = memory.get('runbook') or {}
        context = {'report':(memory.get('report') or {}).get('text', '')[:1500],
                   'hypotheses':[{'summary':item.get('summary', '')[:500], 'unknowns':[str(value)[:200] for value in item.get('unknowns', [])[:3]]} for item in (memory.get('hypotheses') or [])[:3]],
                   'runbook':{'id':runbook.get('id'), 'title':str(runbook.get('title') or '')[:200], 'steps':[str(step)[:400] for step in (runbook.get('steps') or [])[:5]]},
                   'review':{'decision':(memory.get('review') or {}).get('decision')}, 'coverage':memory.get('coverage'),
                   'report_review':{'decision':(memory.get('report_review') or {}).get('decision'), 'support_verification':(memory.get('report_review') or {}).get('support_verification')},
                   'retrieval_warnings':[str(item)[:200] for item in (memory.get('retrieval_warnings') or [])[:3]]}
        await guardrails.check(json.dumps(context, default=str))
        payload = {'question':state.question, 'prior_questions':state.prior_questions, 'prior_answers':state.prior_answers,
                   'scope':plan.model_dump(mode='json'), 'findings':context, 'timeline':timeline, 'omitted_events':omitted}
        visible_ids = {event['event_id'] for event in timeline}
        report = await agent.invoke('followup_answer', payload, Report)
        if not set(report.cited_event_ids) <= visible_ids:
            payload['citation_instruction'] = 'Cite only event IDs present in the timeline. Omit citations for unsupported claims.'
            report = await agent.invoke('followup_answer', payload, Report)
        if not set(report.cited_event_ids) <= visible_ids:
            raise ValueError('Follow-up cites unknown evidence')
        report = safe_sampled_count(state.question, report)
        if state.followup_declined:
            report = report.model_copy(update={'text':report.text + ' No additional investigation was performed; this answer uses the earlier evidence only.'})
        elif memory.get('coverage') != 'complete' or memory.get('retrieval_warnings'):
            report = report.model_copy(update={'text':report.text + ' The earlier investigation has coverage or search limitations.'})
        await guardrails.check(report.text)
        return {'report':report, 'report_id':str(uuid4()), 'timeline':events, 'retrieval_plan':plan,
                'coverage':memory.get('coverage') or 'unknown', 'retrieval_warnings':memory.get('retrieval_warnings') or [], 'answer_kind':'context', 'incident_memory':None, 'status':'completed'}

    async def commander(state):
        validate_request(state, policy)
        result = await agent.invoke("commander", {
            "question": state.question, "incident_time": state.incident_time,
            "prior_questions": state.prior_questions,
            "timezone": state.timezone, "service_hint": state.service_hint,
            "clarification": state.clarification_response, "round": state.investigation_round,
            "prior_plan": state.retrieval_plan.model_dump(mode="json") if state.retrieval_plan else None,
            "skeptic": state.skeptic_review.model_dump(mode="json") if state.skeptic_review else None,
            "service_map": permitted_map, "allowed_services": sorted(policy.services),
            "authorized_window": policy.permitted_window.model_dump(mode="json"),
            "initial_window_minutes_each_side": 15, "max_window_minutes": 360,
        }, CommanderResult)
        if result.clarification_question:
            return {"status": "clarification_needed", "clarification_question": result.clarification_question}
        resolved_time = state.incident_time or result.resolved_incident_time
        if resolved_time is None:
            return {"status": "clarification_needed", "clarification_question": "When did the incident start? Please include the date, time and timezone."}
        if not result.plan:
            raise ValueError("Commander returned neither a plan nor a clarification")
        if not set(result.plan.services) <= known_services:
            raise PermissionError("Plan includes an unknown service")
        # Failovers can occur in an upstream service's direct dependency.
        # Keep expansion within the caller's authorized service map.
        if re.search(r'\bfailover\b', state.question, re.IGNORECASE):
            dependencies = {dependency for service in result.plan.services
                            for dependency in permitted_map["services"].get(service, {}).get("calls", [])}
            services = list(dict.fromkeys([*result.plan.services, *sorted(dependencies)]))
            query = result.plan.search_query
            if not re.search(r'\bfailover\b', query, re.IGNORECASE):
                query = (query[:7991] + ' failover').strip()
            result.plan = result.plan.model_copy(update={'services': services, 'search_query': query})
        if broad_incident_question(state.question) and not state.service_hint:
            result.plan.services = sorted(permitted_map["services"])
        scope_warnings = []
        if state.investigation_round == 0:
            start, end = resolved_time - timedelta(minutes=15), resolved_time + timedelta(minutes=15)
            if state.ingestion_triggered:
                available = policy.permitted_window
                if start < available.start or end > available.end:
                    scope_warnings.append("The published snapshot covers only part of the requested investigation window.")
                    start, end = max(start, available.start), min(end, available.end)
            result.plan.window = Window(start=start, end=end)
        validate_plan(result.plan, policy)
        if state.investigation_round and state.retrieval_plan:
            prior_window = state.retrieval_plan.window
            proposed_window = result.plan.window
            truncated = (max(prior_window.end, proposed_window.end) - min(prior_window.start, proposed_window.start)).total_seconds() > 360 * 60
            result.plan.window = expand_followup_window(state.retrieval_plan.window, result.plan.window, policy, state.investigation_round)
            validate_plan(result.plan, policy)
            if truncated:
                return {"incident_time": resolved_time, "retrieval_plan": result.plan, "status": "investigating",
                        "retrieval_warnings":list(dict.fromkeys([*state.retrieval_warnings, 'Proposed search expansion exceeded the six-hour limit and was narrowed around the previous scope.']))}
        update = {"incident_time": resolved_time, "retrieval_plan": result.plan, "status": "investigating"}
        if scope_warnings:
            update["retrieval_warnings"] = list(dict.fromkeys([*state.retrieval_warnings, *scope_warnings]))
        return update

    async def clarify(state):
        answer = interrupt({"type": "clarification", "question": state.clarification_question})
        if not isinstance(answer, str) or not answer.strip():
            raise ValueError("Clarification must be nonempty text")
        await guardrails.check(answer)
        return {"clarification_response": answer}

    async def retrieve(state):
        validate_request(state, policy)
        validate_plan(state.retrieval_plan, policy)
        batch = EvidenceBatch.model_validate(await evidence.search(state.dataset_id, state.retrieval_plan, policy))
        plan = state.retrieval_plan
        if (len({chunk.chunk_id for chunk in batch.chunks}) != len(batch.chunks)
                or any(chunk.dataset_id != state.dataset_id or chunk.service not in plan.services
                       or chunk.window.start >= plan.window.end or chunk.window.end <= plan.window.start
                       for chunk in batch.chunks)):
            raise PermissionError("Retrieved chunks are duplicated or outside the authorized search scope")
        warnings = list(state.retrieval_warnings) + batch.warnings
        if batch.truncated:
            warnings.append("Candidate search reached its per-service limit; additional records may be omitted.")
        # Search results replace the current candidates. Preserve only source
        # IDs from the previous round; their contents must be reauthorized.
        prior = [event.event_id for event in state.timeline] if state.investigation_round else []
        return {"candidates": batch.chunks, "ranked_chunks": [], "ranked_groups": [], "prior_event_ids": prior,
                "timeline": [], "hypotheses": [], "coverage": batch.coverage,
                "retrieval_warnings": list(dict.fromkeys(warnings))}

    async def rank(state):
        batch = RankingBatch.model_validate(await processing.rank(state.question, state.candidates, state.retrieval_plan, policy))
        chunks = batch.chunks
        allowed = {chunk.chunk_id: chunk for chunk in state.candidates}
        if (len({chunk.chunk_id for chunk in chunks}) != len(chunks)
                or any(chunk.chunk_id not in allowed or chunk.dataset_id != state.dataset_id for chunk in chunks)):
            raise ValueError("Ranking returned unknown chunks")
        warnings = list(state.retrieval_warnings)
        if batch.truncated:
            warnings.append("Reranking used a capped group shortlist; additional groups may be omitted.")
        if batch.selection_truncated:
            warnings.append("The timeline uses a capped selection of evidence groups and their authorized trace siblings.")
        return {"ranked_chunks": [allowed[chunk.chunk_id].model_copy(update={"rerank_score": chunk.rerank_score}) for chunk in chunks],
                "ranked_groups": batch.groups,
                "retrieval_warnings": list(dict.fromkeys(warnings))}

    async def timeline(state):
        batch = TimelineBatch.model_validate(await processing.timeline(state.dataset_id, state.ranked_chunks, state.ranked_groups, state.retrieval_plan, policy))
        events = batch.events
        ids = list(dict.fromkeys([*state.prior_event_ids, *(event.event_id for event in events)]))
        resolved = await evidence.resolve(state.dataset_id, ids, state.retrieval_plan, policy)
        verified = [Event.model_validate(event.model_dump()) for event in resolved]
        plan = state.retrieval_plan
        if (set(ids) != {event.event_id for event in verified} or len(verified) != len(ids)
                or any(event.dataset_id != state.dataset_id or event.service not in policy.services
                       or not (plan.window.start <= event.timestamp < plan.window.end) for event in verified)):
            raise PermissionError("Timeline or prior evidence is unresolved or outside the current authorized scope")
        warnings = list(state.retrieval_warnings)
        context_ids = set(state.prior_context_event_ids) - set(ids)
        if context_ids:
            context = [Event.model_validate(event.model_dump()) for event in
                       await evidence.resolve(state.dataset_id, sorted(context_ids), plan, policy)]
            if (len({event.event_id for event in context}) != len(context)
                    or any(event.event_id not in context_ids or event.dataset_id != state.dataset_id
                           or event.service not in policy.services
                           or not (plan.window.start <= event.timestamp < plan.window.end) for event in context)):
                raise PermissionError("Reused evidence is outside the current authorized scope")
            verified.extend(context)
            if len(context) < len(context_ids):
                warnings.append("Some earlier evidence is unavailable in the current investigation scope.")
        if batch.selection_truncated:
            warnings.append("The timeline uses a capped selection of evidence groups and their authorized trace siblings.")
        return {"timeline": sorted(verified, key=lambda event: (event.timestamp, event.event_id)),
                "retrieval_warnings": list(dict.fromkeys(warnings))}

    async def analyst(state):
        validate_request(state, policy)
        await check_evidence(guardrails, state.timeline)
        timeline, omitted = model_evidence(state.timeline)
        warnings = [*state.retrieval_warnings, *([f"Model context omits {omitted} timeline events due to size."] if omitted else [])]
        result = await agent.invoke("analyst", {"question": state.question, "prior_questions": state.prior_questions, "prior_human_decisions":[d.model_dump() for d in state.prior_human_decisions],
                                    "timeline": timeline, "coverage": state.coverage, "retrieval_warnings": warnings}, AnalystResult)
        visible_ids = {event["event_id"] for event in timeline}
        validate_citations(result.hypotheses, [event for event in state.timeline if event.event_id in visible_ids])
        if is_count_question(state.question):
            result.hypotheses = [item.model_copy(update={'summary':'Sampled records show relevant observations; a complete count requires a scoped aggregate.',
                'unknowns':['The incident-wide count requires a complete scoped aggregate.'], 'confidence':'low',
                'confidence_reason':'Sampled records do not establish a total.'}) for item in result.hypotheses]
        return {"hypotheses": result.hypotheses}

    async def skeptic(state):
        required = {eid for hypothesis in state.hypotheses for eid in hypothesis.supporting_event_ids}
        # Skeptic receives the required support records plus a bounded sample;
        # schema and workflow metadata can otherwise push OCI requests over its limit.
        timeline, omitted = model_evidence(state.timeline, required, budget=5000)
        warnings = [*state.retrieval_warnings, *([f"Model context omits {omitted} timeline events due to size."] if omitted else [])]
        result = await agent.invoke("skeptic", {"question": state.question, "hypotheses": [h.model_dump(mode="json") for h in state.hypotheses], "timeline": timeline, "coverage": state.coverage, "retrieval_warnings": warnings}, SkepticResult)
        if result.verdict == "supported" and (not state.hypotheses or state.coverage != "complete"):
            result = SkepticResult(verdict="insufficient_evidence", reason="Evidence or dataset coverage is insufficient for a supported conclusion.")
        elif result.verdict == "supported":
            index = result.supported_hypothesis_index
            if index is None and len(state.hypotheses) == 1:
                result = result.model_copy(update={"supported_hypothesis_index": 0})
            elif index is None or index >= len(state.hypotheses):
                result = SkepticResult(verdict="insufficient_evidence", reason="The supported hypothesis was not identified unambiguously.")
        elif result.verdict == "investigate_further" and not any(gap.strip() for gap in result.missing_evidence):
            reason = result.reason.strip()
            result = SkepticResult(verdict="insufficient_evidence", reason=(reason + " " if reason else "")
                                   + "No concrete evidence gap was supplied for a further search.")
        return {"skeptic_review": result}

    def after_skeptic(state):
        if state.skeptic_review.verdict == "supported" and state.skeptic_review.actionable_incident:
            return "runbook"
        if state.skeptic_review.verdict == "investigate_further" and state.investigation_round < state.search_retries:
            return "retry"
        return "scribe"

    def retry(state):
        return {"investigation_round": state.investigation_round + 1}

    async def runbook(state):
        index = state.skeptic_review.supported_hypothesis_index
        if index is None or not 0 <= index < len(state.hypotheses):
            raise ValueError("Runbook selection requires an identified supported hypothesis")
        hypothesis = state.hypotheses[index]
        cited_ids = set(hypothesis.supporting_event_ids)
        services = set()
        from RAG.retrieval.pipeline import CHANGE_EVENTS
        for event in state.timeline:
            if event.event_id not in cited_ids:
                continue
            services.add(event.service)
            target = event.fields.get("target")
            if (event.service == "deploy-svc" and event.fields.get("event") in CHANGE_EVENTS
                    and isinstance(target, str) and target in known_services and target in policy.services):
                services.add(target)
        current_catalog = json.loads(CATALOG.read_text())
        result = await agent.invoke("runbook", {"hypotheses": [hypothesis.model_dump(mode="json")],
                                    "supporting_services": sorted(services), "catalog": current_catalog, "review": state.review}, RunbookResult)
        chosen = next((item for item in current_catalog if item["id"] == result.runbook_id), None)
        if result.runbook_id is not None and chosen is None:
            raise ValueError("Runbook recommendation references an unknown catalog entry")
        if chosen and "*" not in chosen["applies_to"] and not set(chosen["applies_to"]) & services:
            chosen = None
        return {"runbook": chosen, "runbook_basis_services": sorted(services),
                "proposal_id": str(uuid4()) if chosen else None}

    async def review(state):
        validate_request(state, policy)
        if not policy.can_review:
            raise PermissionError("Reviewer is not authorized")
        answer = interrupt({"type": "remediation_review", "proposal_id": state.proposal_id, "runbook": state.runbook,
                            "supporting_services": state.runbook_basis_services})
        if not isinstance(answer, dict) or answer.get("proposal_id") != state.proposal_id or answer.get("decision") not in {"approved", "rejected", "changes_requested"}:
            raise ValueError("Invalid review or stale proposal")
        if (answer.get("decision") == "approved" and str(state.runbook.get("risk", "")).lower() == "high"
                and answer.get("confirmation_runbook_id") != state.runbook.get("id")):
            raise ValueError("High-risk approval requires the runbook ID")
        comment = answer.get("comment") or ""
        if comment:
            await guardrails.check(comment)
        if answer["decision"] == "changes_requested" and not comment.strip():
            raise ValueError("A reason is required for requested changes")
        revisions = state.review_revision_count + (answer["decision"] == "changes_requested")
        return {"review": {"decision": answer["decision"], "comment": comment, "reviewer_id": policy.principal_id,
                           "proposal_id": state.proposal_id, "proposal_snapshot": dict(state.runbook),
                           "supporting_services": state.runbook_basis_services,
                           "reviewed_at": datetime.now(timezone.utc).isoformat(),
                           "revision_limit_reached": answer["decision"] == "changes_requested" and revisions >= 2},
                "review_revision_count": revisions}

    async def gap(state):
        validate_request(state, policy)
        if not policy.can_review:
            raise PermissionError("Reviewer is not authorized")
        answer = interrupt({"type": "runbook_gap", "message": "No applicable runbook. Supply a solution or skip.",
                            "supporting_services": state.runbook_basis_services})
        if not isinstance(answer, dict) or answer.get("action") not in {"provide", "skip"}:
            raise ValueError("Invalid solution response")
        solution = answer.get("text", "").strip() if answer["action"] == "provide" else ""
        if answer["action"] == "provide" and not solution:
            raise ValueError("Solution is required")
        if solution:
            await guardrails.check(solution)
        return {"human_solution": solution or None}

    async def draft(state):
        runbook_id = "RB-" + uuid5(NAMESPACE_URL, "payloom:" + state.incident_id).hex[:12].upper()
        answer = interrupt({"type": "runbook_publication", "runbook_id": runbook_id,
                            "title": state.human_solution.splitlines()[0][:120],
                            "procedure": state.human_solution,
                            "services": state.runbook_basis_services,
                            "message": "Approve adding this proposed procedure to the shared runbook catalog?"})
        if not isinstance(answer, dict) or answer.get("decision") not in {"approve", "reject"}:
            raise ValueError("A runbook publication decision is required")
        if answer["decision"] == "reject":
            return {"runbook_draft": {"id": runbook_id, "status": "rejected", "solution": state.human_solution}}
        item = await asyncio.to_thread(publish_runbook, CATALOG, runbook_id=runbook_id,
            title=state.human_solution.splitlines()[0][:120], procedure=state.human_solution,
            services=state.runbook_basis_services, principal_id=policy.principal_id)
        return {"runbook_draft": {**item, "incident_id": state.incident_id}}

    async def summarize_count(state):
        target = aggregate_target(state.question, state.timeline)
        if target and hasattr(evidence, 'count_distinct'):
            sample_ids = [event.event_id for event in state.timeline if event.service == target['service']
                          and event.fields.get('event') == target['event_name']][:3]
            if sample_ids:
                try:
                    aggregate = await evidence.count_distinct(state.dataset_id, state.retrieval_plan, policy, **target)
                    text = (f"A complete scoped count found {aggregate['value']} distinct {target['field'].replace('_id', '')} IDs "
                            f"across {aggregate['matched_records']} matching {target['service']} records. "
                            "The cited records are examples; the aggregate covers the full authorized window.")
                    if re.search(r'\bfailover\b', state.question, re.IGNORECASE):
                        failover = next((event for event in state.timeline if event.fields.get('event') == 'primary_failover'), None)
                        if failover:
                            text += ' The timeline records a primary failover in this window. The aggregate counts matching retries across the window and does not establish the cause of each failure.'
                            sample_ids.append(failover.event_id)
                    cited = set(sample_ids)
                    for batch in evidence_batches(event for event in state.timeline if event.event_id in cited):
                        await guardrails.check(batch)
                    await guardrails.check(text)
                    return {'report':Report(text=text,cited_event_ids=sample_ids), 'report_id':str(uuid4()),
                            'aggregate':aggregate, 'status':'awaiting_report_review'}
                except GuardrailRejected:
                    raise
                except Exception as exc:
                    logger.warning('scoped aggregate unavailable error_type=%s',type(exc).__name__)
        return {}

    async def scribe(state):
        required = {eid for hypothesis in state.hypotheses for eid in hypothesis.supporting_event_ids}
        # Keep the final role below OCI agent request limits after JSON schema
        # and workflow metadata are added. Required hypothesis citations stay in.
        timeline, omitted = model_evidence(state.timeline, required, budget=2500)
        warnings = [*state.retrieval_warnings, *([f"Model context omits {omitted} timeline events due to size."] if omitted else [])]
        if not state.hypotheses:
            report = insufficient_evidence_report(state.question, timeline)
        else:
            report = await agent.invoke("scribe", {"question": state.question, "prior_human_decisions":[d.model_dump() for d in state.prior_human_decisions], "timeline": timeline, "hypotheses": [h.model_dump(mode="json") for h in state.hypotheses], "skeptic": state.skeptic_review.model_dump(mode="json") if state.skeptic_review else None, "runbook": state.runbook, "runbook_basis_services": state.runbook_basis_services, "review": state.review, "human_solution": state.human_solution, "coverage": state.coverage, "retrieval_warnings": warnings}, Report)
            if not set(report.cited_event_ids) <= {e["event_id"] for e in timeline}:
                raise ValueError("Report cites unknown evidence")
            if not is_count_question(state.question):
                report = include_relevant_measurements(state.question, timeline, report)
                report = include_preceding_configuration(timeline, report)
        report = safe_sampled_count(state.question, report)
        if state.hypotheses:
            report = safe_sampled_absence(state.question, report)
        if 'the search returns a sample and cannot rule out other evidence in the requested window' not in report.text.lower():
            report = report.model_copy(update={'text': report.text + ' The search returns a sample and cannot rule out other evidence in the requested window.'})
        await guardrails.check(report.text)
        return {"report": report, "report_id": str(uuid4()), "status": "awaiting_report_review"}

    async def report_review(state):
        validate_request(state, policy)
        if not policy.can_review:
            raise PermissionError("Reviewer is not authorized")
        answer = interrupt({"type": "report_review", "report_id": state.report_id, "report": state.report.model_dump()})
        if not isinstance(answer, dict) or answer.get("report_id") != state.report_id or answer.get("decision") not in {"approve", "reject", "edit_and_approve"}:
            raise ValueError("Invalid report review or stale report")
        comment = answer.get("comment") or ""
        if comment:
            await guardrails.check(comment)
        if answer["decision"] == "edit_and_approve":
            edited_text = answer.get("edited_text")
            ids = answer.get("cited_event_ids", state.report.cited_event_ids)
            if (not isinstance(edited_text, str) or not edited_text.strip() or not isinstance(ids, list)
                    or any(not isinstance(i, str) for i in ids)
                    or not set(ids) <= {event.event_id for event in state.timeline}):
                raise ValueError("Invalid edited report or citations")
            await guardrails.check(edited_text)
            verified = await evidence.resolve(state.dataset_id, ids, state.retrieval_plan, policy)
            if set(ids) != {event.event_id for event in verified}:
                raise ValueError("Edited report cites unresolved evidence")
            # Source IDs are checked, but an ID alone cannot prove that an
            # edited claim is supported. Show that limitation before approval.
            confirmation = interrupt({"type": "confirm_report_edit", "report_id": state.report_id,
                "edited_text": edited_text, "cited_event_ids": ids,
                "warning": "Edited claims have not been independently checked for evidential support."})
            if not isinstance(confirmation, dict) or confirmation.get("report_id") != state.report_id or confirmation.get("decision") not in {"confirm", "cancel"}:
                raise ValueError("Invalid report confirmation or stale report")
            if confirmation["decision"] == "cancel":
                return {"status": "awaiting_report_review"}
            new_id = str(uuid4())
            return {"report": Report(text=edited_text, cited_event_ids=ids), "report_id": new_id,
                    "report_review": {"decision": "edit_and_approve", "reviewer_id": policy.principal_id,
                        "reviewed_report_id": state.report_id, "report_id": new_id,
                        "comment": comment, "reviewed_at": datetime.now(timezone.utc).isoformat(),
                        "support_verification": "not_independently_verified"},
                    "status": "completed"}
        return {"report_review": {"decision": answer["decision"], "reviewer_id": policy.principal_id,
                                  "report_id": state.report_id, "comment": comment,
                                  "reviewed_at": datetime.now(timezone.utc).isoformat()}, "status": "completed"}

    g = StateGraph(IncidentState)
    for name, fn in [("guard", guard), ("followup_route", followup_route), ("followup_consent", followup_consent), ("followup_answer", followup_answer), ("commander", commander), ("clarify", clarify), ("retrieve", retrieve), ("rank", rank), ("timeline", timeline), ("summarize_count", summarize_count), ("analyst", analyst), ("skeptic", skeptic), ("retry", retry), ("runbook", runbook), ("review", review), ("gap", gap), ("draft", draft), ("scribe", scribe), ("report_review", report_review)]:
        g.add_node(name, instrument_node(name, fn, on_progress))
    g.add_edge(START, "guard")
    g.add_conditional_edges("guard", lambda s: "followup_route" if s.incident_memory else "commander")
    g.add_conditional_edges("followup_route", lambda s: "followup_consent" if s.followup_route == 'consent' else "followup_answer")
    g.add_conditional_edges("followup_consent", lambda s: "commander" if s.followup_route == 'investigate' else "followup_answer")
    g.add_edge("followup_answer", END)
    g.add_conditional_edges("commander", lambda s: "clarify" if s.status == "clarification_needed" else "retrieve")
    g.add_edge("clarify", "commander")
    for first, second in [("retrieve", "rank"), ("rank", "timeline"), ("analyst", "skeptic"), ("retry", "commander")]:
        g.add_edge(first, second)
    g.add_conditional_edges("timeline", lambda state: "summarize_count" if is_count_question(state.question) and hasattr(evidence, "count_distinct") else "analyst")
    g.add_conditional_edges("summarize_count", lambda state: "report_review" if state.aggregate else "analyst")
    g.add_conditional_edges("skeptic", after_skeptic)
    g.add_conditional_edges("runbook", lambda s: "review" if s.runbook else "gap")
    g.add_conditional_edges("review", lambda s: "runbook" if s.review["decision"] == "changes_requested" and s.review_revision_count < 2 else "scribe")
    g.add_conditional_edges("gap", lambda s: "draft" if s.human_solution else "scribe")
    g.add_edge("draft", "scribe")
    g.add_edge("scribe", "report_review")
    g.add_conditional_edges("report_review", lambda s: "report_review" if s.status == "awaiting_report_review" else END)
    return g.compile(checkpointer=checkpointer)
