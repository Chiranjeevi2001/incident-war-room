"""Start and resume a single authorized investigation."""
from contextlib import asynccontextmanager
from uuid import uuid4

from langgraph.types import Command
from langgraph_oracledb.checkpoint.oracle import AsyncOracleSaver
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer

from .graph import build_graph
from .models import IncidentState
from .policy import validate_request
from .guardrails import reject_secret_exfiltration


@asynccontextmanager
async def oracle_checkpointer(connection_string):
    """Keep this context open while graph requests are being processed."""
    allowed_models = [("Agents.models", name) for name in (
        "Window", "Plan", "Chunk", "Event", "Hypothesis", "CommanderResult",
        "AnalystResult", "SkepticResult", "RunbookResult", "Report", "PriorDecision", "IncidentState",
    )]
    serializer = JsonPlusSerializer(allowed_msgpack_modules=allowed_models)
    async with AsyncOracleSaver.from_conn_string(connection_string, serde=serializer) as saver:
        await saver.setup()
        yield saver


class Investigator:
    def __init__(self, *, agent, guardrails, evidence, processing, policy, checkpointer, on_progress=None):
        self.policy = policy
        self.guardrails = guardrails
        self.evidence = evidence
        self._ports = dict(agent=agent,guardrails=guardrails,evidence=evidence,processing=processing,
                           checkpointer=checkpointer,on_progress=on_progress)
        self.graph = build_graph(agent=agent, guardrails=guardrails, evidence=evidence,
                                 processing=processing, policy=policy, checkpointer=checkpointer,
                                 on_progress=on_progress)

    def for_policy(self, policy):
        return Investigator(policy=policy, **self._ports)

    async def start(self, request: IncidentState, thread_id=None):
        validate_request(request, self.policy)
        # LangGraph checkpoints input before its first node. Check text before
        # invoking the graph so rejected content is never checkpointed there.
        reject_secret_exfiltration(request.question)
        await self.guardrails.check(request.question)
        for question in request.prior_questions:
            reject_secret_exfiltration(question)
            await self.guardrails.check(question)
        for answer in request.prior_answers:
            reject_secret_exfiltration(answer)
            await self.guardrails.check(answer)
        # Only request fields cross the API trust boundary.
        request = IncidentState(
            ingestion_triggered=request.ingestion_triggered, incident_id=request.incident_id, owner_id=self.policy.principal_id,
            dataset_id=request.dataset_id, question=request.question,
            prior_questions=request.prior_questions,
            prior_answers=request.prior_answers,
            prior_context_event_ids=request.prior_context_event_ids,
            prior_human_decisions=request.prior_human_decisions,
            incident_memory=request.incident_memory,
            followup_explicit_time=request.followup_explicit_time,
            followup_explicit_service=request.followup_explicit_service,
            search_retries=request.search_retries,
            incident_time=request.incident_time, timezone=request.timezone,
            service_hint=request.service_hint, environment=request.environment,
        )
        thread_id = thread_id or str(uuid4())
        config = {"configurable": {"thread_id": thread_id}}
        result = await self.graph.ainvoke(request, config)
        return thread_id, result

    async def resume(self, thread_id: str, answer):
        config = {"configurable": {"thread_id": thread_id}}
        snapshot = await self.graph.aget_state(config)
        if not snapshot.values:
            raise LookupError("Investigation thread not found")
        state = IncidentState.model_validate(snapshot.values)
        validate_request(state, self.policy)
        if not snapshot.interrupts:
            raise ValueError("Investigation is not awaiting a response")
        prompt = snapshot.interrupts[0].value
        kind = prompt.get("type") if isinstance(prompt, dict) else None
        allowed_keys = {
            "remediation_review": {"proposal_id", "decision", "comment", "confirmation_runbook_id"},
            "runbook_gap": {"action", "text"},
            "report_review": {"report_id", "decision", "edited_text", "cited_event_ids", "comment"},
            "confirm_report_edit": {"report_id", "decision"},
        }
        if kind == "clarification":
            if not isinstance(answer, str) or not answer.strip():
                raise ValueError("Clarification must be nonempty text")
        elif kind == "followup_consent":
            if not isinstance(answer, dict) or set(answer) != {"decision"} or answer["decision"] not in {"yes", "no"}:
                raise ValueError("Follow-up decision must be yes or no")
        elif kind == "runbook_publication":
            if not isinstance(answer, dict) or set(answer) != {"decision"} or answer.get("decision") not in {"approve", "reject"}:
                raise ValueError("Runbook publication decision must be approve or reject")
        elif kind in allowed_keys:
            if not self.policy.can_review:
                raise PermissionError("Reviewer is not authorized")
            if not isinstance(answer, dict) or not set(answer) <= allowed_keys[kind]:
                raise ValueError("Invalid review response")
            if kind == "remediation_review" and (
                    answer.get("proposal_id") != prompt.get("proposal_id") or
                    answer.get("decision") not in {"approved", "rejected", "changes_requested"}):
                raise ValueError("Invalid review or stale proposal")
            if kind == "remediation_review" and answer.get("decision") == "approved":
                runbook = prompt.get("runbook") or {}
                if str(runbook.get("risk", "")).lower() == "high" and answer.get("confirmation_runbook_id") != runbook.get("id"):
                    raise ValueError("High-risk approval requires the runbook ID")
            if kind == "report_review" and (
                    answer.get("report_id") != prompt.get("report_id") or
                    answer.get("decision") not in {"approve", "reject", "edit_and_approve"}):
                raise ValueError("Invalid report review or stale report")
            if kind == "confirm_report_edit" and (
                    answer.get("report_id") != prompt.get("report_id") or
                    answer.get("decision") not in {"confirm", "cancel"}):
                raise ValueError("Invalid report confirmation or stale report")
            if kind == "runbook_gap" and answer.get("action") not in {"provide", "skip"}:
                raise ValueError("Invalid solution response")
            for key in ("comment", "text", "edited_text"):
                if key in answer and answer[key] is not None and not isinstance(answer[key], str):
                    raise ValueError("Review text must be a string")
            if kind == "remediation_review" and answer["decision"] == "changes_requested" and not (answer.get("comment") or "").strip():
                raise ValueError("A reason is required for requested changes")
            if kind == "runbook_gap" and answer["action"] == "provide" and not (answer.get("text") or "").strip():
                raise ValueError("Solution is required")
            if kind == "report_review":
                edited = answer.get("edited_text")
                if answer["decision"] == "edit_and_approve":
                    if not isinstance(edited, str) or not edited.strip():
                        raise ValueError("Edited report text is required")
                    ids = answer.get("cited_event_ids", state.report.cited_event_ids)
                    if (not isinstance(ids, list) or any(not isinstance(i, str) for i in ids)
                            or not set(ids) <= {event.event_id for event in state.timeline}):
                        raise ValueError("Edited report cites unknown evidence")
                elif edited is not None or answer.get("cited_event_ids") is not None:
                    raise ValueError("Edited content is only allowed when editing a report")
        else:
            raise ValueError("Unsupported investigation interrupt")
        # Command(resume=...) may itself be persisted before the interrupted
        # node resumes; validate human text at the service boundary as well.
        if isinstance(answer, str):
            reject_secret_exfiltration(answer)
            await self.guardrails.check(answer)
        elif isinstance(answer, dict):
            for key in ("comment", "text", "edited_text"):
                value = answer.get(key)
                if isinstance(value, str) and value:
                    reject_secret_exfiltration(value)
                    await self.guardrails.check(value)
        return await self.graph.ainvoke(Command(resume=answer), config)

    async def continue_checkpoint(self, thread_id: str):
        """Continue graph work from its last durable checkpoint after restart."""
        return await self.graph.ainvoke(None, {"configurable": {"thread_id": thread_id}})
