"""Deterministic authorization and evidence checks."""
from datetime import timedelta, timezone

from .models import Event, Hypothesis, IncidentState, Plan, Window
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


def expand_followup_window(previous: Window, proposed: Window, policy: AccessPolicy, round_number: int) -> Window:
    """Expand on retries without losing prior scope or exceeding trusted limits."""
    if round_number not in (1, 2):
        raise ValueError("Invalid deeper-search round")
    start = min(previous.start.astimezone(timezone.utc), proposed.start.astimezone(timezone.utc))
    end = max(previous.end.astimezone(timezone.utc), proposed.end.astimezone(timezone.utc))
    floor = policy.permitted_window.start.astimezone(timezone.utc)
    ceiling = policy.permitted_window.end.astimezone(timezone.utc)
    if start < floor or end > ceiling:
        raise PermissionError("Search window exceeds authorized scope")
    remaining = timedelta(minutes=360) - (end - start)
    if remaining < timedelta(0):
        # Preserve the previously authorized interval when a model proposes a
        # disjoint expansion that cannot fit the shared six-hour budget.
        start = previous.start.astimezone(timezone.utc)
        end = previous.end.astimezone(timezone.utc)
        remaining = timedelta(minutes=360) - (end - start)
        if remaining < timedelta(0):
            raise ValueError("Previous search window exceeds six hours")
    step = timedelta(minutes=15 * 2 ** (round_number - 1))
    left = min(step, start - floor, remaining / 2)
    right = min(step, ceiling - end, remaining - left)
    # Use any spare budget on the other side when the authorized window clips one side.
    left += min(step - left, start - floor - left, remaining - left - right)
    return Window(start=start - left, end=end + right)


def validate_citations(hypotheses: list[Hypothesis], events: list[Event]) -> None:
    known = {event.event_id for event in events}
    cited = {event_id for hypothesis in hypotheses for event_id in hypothesis.supporting_event_ids + hypothesis.contradicting_event_ids}
    if not cited <= known:
        raise ValueError("Hypothesis contains unresolved event references")
