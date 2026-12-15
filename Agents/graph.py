"""LangGraph investigation workflow. Dependencies are injected by the backend."""
import json
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from .models import AnalystResult, CommanderResult, IncidentState, Report, RunbookResult, SkepticResult, Window
from .policy import validate_citations, validate_plan, validate_request

CATALOG = Path(__file__).resolve().parents[1] / "syntheticDataGenerator/data/runbooks.json"
SERVICE_MAP = Path(__file__).resolve().parents[1] / "syntheticDataGenerator/data/service_map.json"


def build_graph(*, agent, guardrails, evidence, processing, policy, checkpointer):
    """Compile a graph bound to one trusted principal and authorized scope."""
    catalog = json.loads(CATALOG.read_text())
    service_map = json.loads(SERVICE_MAP.read_text())

    async def guard(state):
        validate_request(state, policy)
        await guardrails.check(state.question)
        return {"status": "investigating"}

    async def commander(state):
        validate_request(state, policy)
        if state.incident_time is None and not state.clarification_response:
            return {"status": "clarification_needed", "clarification_question": "When did the incident start? Please include the date and timezone."}
        result = await agent.invoke("commander", {
            "question": state.question, "incident_time": state.incident_time,
            "timezone": state.timezone, "service_hint": state.service_hint,
            "clarification": state.clarification_response, "round": state.investigation_round,
            "prior_plan": state.retrieval_plan.model_dump(mode="json") if state.retrieval_plan else None,
            "skeptic": state.skeptic_review.model_dump(mode="json") if state.skeptic_review else None,
            "service_map": service_map, "allowed_services": sorted(policy.services),
            "authorized_window": policy.permitted_window.model_dump(mode="json"),
            "initial_window_minutes_each_side": 15, "max_window_minutes": 360,
        }, CommanderResult)
        if result.clarification_question:
            return {"status": "clarification_needed", "clarification_question": result.clarification_question}
        if not result.plan:
            raise ValueError("Commander returned neither a plan nor a clarification")
        if state.investigation_round == 0 and state.incident_time is not None:
            result.plan.window = Window(start=state.incident_time - timedelta(minutes=15),
                                        end=state.incident_time + timedelta(minutes=15))
        validate_plan(result.plan, policy)
        return {"retrieval_plan": result.plan, "status": "investigating"}

    async def clarify(state):
        answer = interrupt({"type": "clarification", "question": state.clarification_question})
        if not isinstance(answer, str) or not answer.strip():
            raise ValueError("Clarification must be nonempty text")
        await guardrails.check(answer)
        return {"clarification_response": answer}

    async def retrieve(state):
        validate_request(state, policy)
        validate_plan(state.retrieval_plan, policy)
        chunks, coverage = await evidence.search(state.dataset_id, state.retrieval_plan, policy)
        return {"candidates": chunks, "ranked_chunks": [], "timeline": [], "hypotheses": [], "coverage": coverage}

    async def rank(state):
        chunks = await processing.rank(state.question, state.candidates)
        allowed = {chunk.chunk_id: chunk for chunk in state.candidates}
        if any(chunk.chunk_id not in allowed or chunk.dataset_id != state.dataset_id for chunk in chunks):
            raise ValueError("Ranking returned unknown chunks")
        return {"ranked_chunks": [allowed[chunk.chunk_id] for chunk in chunks]}

    async def timeline(state):
        events = await processing.timeline(state.dataset_id, state.ranked_chunks, state.retrieval_plan, policy)
        ids = [event.event_id for event in events]
        verified = await evidence.resolve(state.dataset_id, ids, state.retrieval_plan, policy)
        if set(ids) != {event.event_id for event in verified}:
            raise PermissionError("Timeline includes unresolved or unauthorized evidence")
        return {"timeline": sorted(verified, key=lambda event: (event.timestamp, event.event_id))}

    async def analyst(state):
        validate_request(state, policy)
        await guardrails.check(json.dumps([e.model_dump(mode="json") for e in state.timeline]))
        result = await agent.invoke("analyst", {"question": state.question, "timeline": [e.model_dump(mode="json") for e in state.timeline], "coverage": state.coverage}, AnalystResult)
        validate_citations(result.hypotheses, state.timeline)
        return {"hypotheses": result.hypotheses}

    async def skeptic(state):
        result = await agent.invoke("skeptic", {"question": state.question, "hypotheses": [h.model_dump(mode="json") for h in state.hypotheses], "timeline": [e.model_dump(mode="json") for e in state.timeline], "coverage": state.coverage}, SkepticResult)
        if result.verdict == "supported" and (not state.hypotheses or state.coverage != "complete"):
            result = SkepticResult(verdict="insufficient_evidence", reason="Evidence or dataset coverage is insufficient for a supported conclusion.")
        return {"skeptic_review": result}

    def after_skeptic(state):
        if state.skeptic_review.verdict == "supported":
            return "runbook"
        if state.skeptic_review.verdict == "investigate_further" and state.investigation_round < 2:
            return "retry"
        return "scribe"

    def retry(state):
        return {"investigation_round": state.investigation_round + 1}

    async def runbook(state):
        result = await agent.invoke("runbook", {"hypotheses": [h.model_dump(mode="json") for h in state.hypotheses], "catalog": catalog, "review": state.review}, RunbookResult)
        chosen = next((item for item in catalog if item["id"] == result.runbook_id), None)
        if chosen and "*" not in chosen["applies_to"] and not set(chosen["applies_to"]) & set(state.retrieval_plan.services):
            chosen = None
        return {"runbook": chosen, "proposal_id": str(uuid4()) if chosen else None}

    async def review(state):
        validate_request(state, policy)
        if not policy.can_review:
            raise PermissionError("Reviewer is not authorized")
        answer = interrupt({"type": "remediation_review", "proposal_id": state.proposal_id, "runbook": state.runbook})
        if not isinstance(answer, dict) or answer.get("proposal_id") != state.proposal_id or answer.get("decision") not in {"approved", "rejected", "changes_requested"}:
            raise ValueError("Invalid review or stale proposal")
        comment = answer.get("comment", "")
        if comment:
            await guardrails.check(comment)
        if answer["decision"] == "changes_requested" and not comment.strip():
            raise ValueError("A reason is required for requested changes")
        return {"review": {"decision": answer["decision"], "comment": comment, "reviewer_id": policy.principal_id, "proposal_id": state.proposal_id}, "review_revision_count": state.review_revision_count + (answer["decision"] == "changes_requested")}

    async def gap(state):
        validate_request(state, policy)
        if not policy.can_review:
            raise PermissionError("Reviewer is not authorized")
        answer = interrupt({"type": "runbook_gap", "message": "No applicable runbook. Supply a solution or skip."})
        if not isinstance(answer, dict) or answer.get("action") not in {"provide", "skip"}:
            raise ValueError("Invalid solution response")
        solution = answer.get("text", "").strip() if answer["action"] == "provide" else ""
        if answer["action"] == "provide" and not solution:
            raise ValueError("Solution is required")
        if solution:
            await guardrails.check(solution)
        return {"human_solution": solution or None}

    def draft(state):
        answer = interrupt({"type": "create_runbook_draft", "solution": state.human_solution})
        if not isinstance(answer, bool):
            raise ValueError("Draft confirmation must be true or false")
        return {"runbook_draft": {"id": str(uuid4()), "incident_id": state.incident_id, "author_id": policy.principal_id, "status": "pending_owner_review", "solution": state.human_solution} if answer else None}

    async def scribe(state):
        report = await agent.invoke("scribe", {"question": state.question, "timeline": [e.model_dump(mode="json") for e in state.timeline], "hypotheses": [h.model_dump(mode="json") for h in state.hypotheses], "skeptic": state.skeptic_review.model_dump(mode="json") if state.skeptic_review else None, "runbook": state.runbook, "review": state.review, "human_solution": state.human_solution}, Report)
        if not set(report.cited_event_ids) <= {e.event_id for e in state.timeline}:
            raise ValueError("Report cites unknown evidence")
        await guardrails.check(report.text)
        return {"report": report, "report_id": str(uuid4()), "status": "awaiting_report_review"}

    async def report_review(state):
        validate_request(state, policy)
        if not policy.can_review:
            raise PermissionError("Reviewer is not authorized")
        answer = interrupt({"type": "report_review", "report_id": state.report_id, "report": state.report.model_dump()})
        if not isinstance(answer, dict) or answer.get("report_id") != state.report_id or answer.get("decision") not in {"approve", "reject"}:
            raise ValueError("Invalid report review or stale report")
        return {"report_review": {"decision": answer["decision"], "reviewer_id": policy.principal_id}, "status": "completed"}

    g = StateGraph(IncidentState)
    for name, fn in [("guard", guard), ("commander", commander), ("clarify", clarify), ("retrieve", retrieve), ("rank", rank), ("timeline", timeline), ("analyst", analyst), ("skeptic", skeptic), ("retry", retry), ("runbook", runbook), ("review", review), ("gap", gap), ("draft", draft), ("scribe", scribe), ("report_review", report_review)]:
        g.add_node(name, fn)
    g.add_edge(START, "guard")
    g.add_edge("guard", "commander")
    g.add_conditional_edges("commander", lambda s: "clarify" if s.status == "clarification_needed" else "retrieve")
    g.add_edge("clarify", "commander")
    for first, second in [("retrieve", "rank"), ("rank", "timeline"), ("timeline", "analyst"), ("analyst", "skeptic"), ("retry", "commander")]:
        g.add_edge(first, second)
    g.add_conditional_edges("skeptic", after_skeptic)
    g.add_conditional_edges("runbook", lambda s: "review" if s.runbook else "gap")
    g.add_conditional_edges("review", lambda s: "runbook" if s.review["decision"] == "changes_requested" and s.review_revision_count < 2 else "scribe")
    g.add_conditional_edges("gap", lambda s: "draft" if s.human_solution else "scribe")
    g.add_edge("draft", "scribe")
    g.add_edge("scribe", "report_review")
    g.add_edge("report_review", END)
    return g.compile(checkpointer=checkpointer)
