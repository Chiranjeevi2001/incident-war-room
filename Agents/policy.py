"""Deterministic authorization and evidence checks."""
from datetime import timezone

from .models import Event, Hypothesis, IncidentState, Plan
from .ports import AccessPolicy


def validate_request(state: IncidentState, policy: AccessPolicy) -> None:
    if state.owner_id != policy.principal_id:
        raise PermissionError("Investigation is not authorized for this principal")
    if state.dataset_id not in policy.dataset_ids:
        raise PermissionError("Dataset is not authorized")
    if state.environment not in policy.environments:
        raise PermissionError("Environment is not authorized")
    if state.service_hint and state.service_hint not in policy.services:
        raise PermissionError("Service is not authorized")


def validate_plan(plan: Plan, policy: AccessPolicy) -> None:
    if not set(plan.services) <= policy.services:
        raise PermissionError("Plan includes an unauthorized service")
    if plan.window.minutes > 360:
        raise ValueError("Search window exceeds six hours")
    start = plan.window.start.astimezone(timezone.utc)
    end = plan.window.end.astimezone(timezone.utc)
    if start < policy.permitted_window.start.astimezone(timezone.utc) or end > policy.permitted_window.end.astimezone(timezone.utc):
        raise PermissionError("Search window exceeds authorized scope")


def validate_citations(hypotheses: list[Hypothesis], events: list[Event]) -> None:
    known = {event.event_id for event in events}
    cited = {event_id for hypothesis in hypotheses for event_id in hypothesis.supporting_event_ids + hypothesis.contradicting_event_ids}
    if not cited <= known:
        raise ValueError("Hypothesis contains unresolved event references")
