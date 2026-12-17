"""Codex stdio tools for the local PayLoom V1 investigation API."""

import asyncio
import os
from ipaddress import ip_address
from time import monotonic
from typing import Annotated, Any, Literal
from urllib.parse import urlencode, urlsplit
from uuid import UUID, uuid4

import httpx
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import AwareDatetime, BaseModel, Field


def local_origin() -> str:
    url = urlsplit(os.getenv("PAYLOOM_URL", "http://127.0.0.1:8000"))
    try:
        is_loopback = ip_address(url.hostname or "").is_loopback
    except ValueError:
        is_loopback = False
    if (
        not is_loopback or url.scheme != "http" or url.username is not None
        or url.path not in ("", "/") or url.query or url.fragment
    ):
        raise ValueError("PAYLOOM_URL must be an HTTP loopback origin, such as http://127.0.0.1:8000")
    return url.geturl().rstrip("/")


ORIGIN = local_origin()
ACTIVE_STATUSES = {"queued", "investigating"}
REVIEW_ROUTES = {
    "clarification": "clarifications",
    "followup_consent": "followup-decisions",
    "remediation_review": "remediation-reviews",
    "runbook_gap": "solutions",
    "runbook_publication": "runbook-publications",
    "report_review": "report-reviews",
    "confirm_report_edit": "report-confirmations",
}

mcp = FastMCP(
    "PayLoom",
    instructions=(
        "Use PayLoom for incident findings and evidence. After starting or continuing an investigation, "
        "get its current status. Relay any pending question or review and provide the PayLoom link. "
        "Submit only the user's explicit reply for the displayed investigation, action and revision. "
        "High-risk runbook approval requires the runbook ID typed by the user. After a conflict, "
        "get the current status and ask the user about any new action."
    ),
)


class InvestigationQuestion(BaseModel):
    question: str = Field(min_length=1, max_length=8000)
    incident_time: AwareDatetime | None = None
    service_hint: str | None = None
    timezone: str | None = None


class Clarification(BaseModel):
    type: Literal["clarification"]
    response: str = Field(min_length=1, max_length=8000)


class FollowupConsent(BaseModel):
    type: Literal["followup_consent"]
    decision: Literal["yes", "no"]


class RemediationReview(BaseModel):
    type: Literal["remediation_review"]
    proposal_id: str
    decision: Literal["approved", "rejected", "changes_requested"]
    comment: str | None = None
    confirmation_runbook_id: str | None = None


class RunbookSolution(BaseModel):
    type: Literal["runbook_gap"]
    action: Literal["provide", "skip"]
    text: str | None = None


class RunbookPublication(BaseModel):
    type: Literal["runbook_publication"]
    decision: Literal["approve", "reject"]


class ReportReview(BaseModel):
    type: Literal["report_review"]
    report_id: str
    decision: Literal["approve", "reject", "edit_and_approve"]
    edited_text: str | None = None
    cited_event_ids: list[str] | None = None
    comment: str | None = None


class ReportConfirmation(BaseModel):
    type: Literal["confirm_report_edit"]
    report_id: str
    decision: Literal["confirm", "cancel"]


InvestigationReply = Annotated[
    Clarification | FollowupConsent | RemediationReview | RunbookSolution
    | RunbookPublication | ReportReview | ReportConfirmation,
    Field(discriminator="type"),
]


async def request(client: httpx.AsyncClient, method: str, path: str, *, body=None, request_id=None) -> dict[str, Any]:
    headers = {"Idempotency-Key": str(request_id)} if request_id else None
    try:
        response = await client.request(method, path, json=body, headers=headers)
    except httpx.RequestError:
        message = f"Could not reach PayLoom at {ORIGIN} or the request timed out. Check the V1 server."
        if request_id:
            message += f" If you retry this submission, use request_id {request_id} with the same inputs."
        raise ToolError(message) from None

    try:
        data = response.json()
    except ValueError:
        data = None
    if not response.is_success:
        error = (data.get("error") or data.get("detail")) if isinstance(data, dict) else None
        message = error.get("message") if isinstance(error, dict) else None
        raise ToolError(message or f"PayLoom returned HTTP {response.status_code}.")
    if not isinstance(data, dict):
        raise ToolError("PayLoom returned an unexpected response. Check that the V1 server is running.")
    return data


def client() -> httpx.AsyncClient:
    return httpx.AsyncClient(base_url=f"{ORIGIN}/api/v1/", timeout=25, trust_env=False)


def with_browser_link(record: dict[str, Any]) -> dict[str, Any]:
    return {**record, "payloom_url": f"{ORIGIN}/v1.html?{urlencode({'investigation': record['investigation_id']})}"}


@mcp.tool(annotations=ToolAnnotations(destructiveHint=False, openWorldHint=False))
async def investigate_issue(issue: InvestigationQuestion, request_id: UUID | None = None) -> dict[str, Any]:
    """Start a PayLoom investigation. Preserve request_id if retrying the same submission."""
    async with client() as api:
        config = await request(api, "GET", "investigation-config")
        dataset_id = config.get("dataset_id")
        if not dataset_id:
            raise ToolError("The PayLoom V1 investigation dataset is unavailable.")
        body = issue.model_dump(mode="json", exclude_none=True) | {"dataset_id": dataset_id}
        result = await request(api, "POST", "investigations", body=body, request_id=request_id or uuid4())
    return with_browser_link(result)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False))
async def get_investigation(
    investigation_id: UUID, wait_seconds: Annotated[int, Field(ge=0, le=25)] = 0,
) -> dict[str, Any]:
    """Read current status, findings, citations, or pending action. Wait briefly for active work if requested."""
    deadline = monotonic() + wait_seconds
    async with client() as api:
        while True:
            record = await request(api, "GET", f"investigations/{investigation_id}")
            remaining = deadline - monotonic()
            if record["status"] not in ACTIVE_STATUSES or remaining <= 0:
                break
            await asyncio.sleep(min(1.5, remaining))
    if action := record.get("current_action"):
        record["current_action"] = {
            key: value for key, value in action.items()
            if key not in {"checkpoint_id", "interrupt_id", "resume_marker"}
        }
    return with_browser_link(record)


@mcp.tool(annotations=ToolAnnotations(destructiveHint=False, openWorldHint=False))
async def ask_followup(
    investigation_id: UUID, issue: InvestigationQuestion, request_id: UUID | None = None,
) -> dict[str, Any]:
    """Ask a follow-up in an existing completed investigation. Preserve request_id for retries."""
    async with client() as api:
        result = await request(
            api, "POST", f"investigations/{investigation_id}/turns",
            body=issue.model_dump(mode="json", exclude_none=True), request_id=request_id or uuid4(),
        )
    return with_browser_link(result)


@mcp.tool(annotations=ToolAnnotations(openWorldHint=False))
async def respond_to_investigation(
    investigation_id: UUID,
    expected_revision: Annotated[int, Field(ge=1)],
    reply: InvestigationReply,
    request_id: UUID | None = None,
) -> dict[str, Any]:
    """Submit the user's explicit response to the displayed pending action. Use its displayed revision and target ID."""
    body = reply.model_dump(mode="json", exclude={"type"}, exclude_none=True) | {"expected_revision": expected_revision}
    async with client() as api:
        result = await request(
            api, "POST", f"investigations/{investigation_id}/{REVIEW_ROUTES[reply.type]}",
            body=body, request_id=request_id or uuid4(),
        )
    return with_browser_link(result)


if __name__ == "__main__":
    mcp.run(transport="stdio")
