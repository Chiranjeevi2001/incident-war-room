"""Shared data contracts for the incident investigation graph."""
from __future__ import annotations

from datetime import timezone
from typing import Any, Literal

from pydantic import AwareDatetime, BaseModel, Field, TypeAdapter, field_validator, model_validator


class Window(BaseModel):
    start: AwareDatetime
    end: AwareDatetime

    @model_validator(mode="after")
    def ordered(self):
        if self.end.astimezone(timezone.utc) <= self.start.astimezone(timezone.utc):
            raise ValueError("window end must be after start")
        return self

    @property
    def minutes(self):
        return (self.end.astimezone(timezone.utc) - self.start.astimezone(timezone.utc)).total_seconds() / 60


class Plan(BaseModel):
    window: Window
    services: list[str] = Field(min_length=1)
    search_query: str = Field(min_length=1, max_length=8000)
    reason: str = ""

    @field_validator("search_query")
    @classmethod
    def query_is_not_blank(cls, value):
        if not value.strip():
            raise ValueError("search query must not be blank")
        return value


class Chunk(BaseModel):
    dataset_id: str
    chunk_id: str
    service: str
    window: Window
    event_ids: list[str] = Field(default_factory=list)
    sanitized_text: str
    retrieval_score: float | None = None
    rerank_score: float | None = None


class Event(BaseModel):
    dataset_id: str
    event_id: str
    timestamp: AwareDatetime
    original_timestamp: str | None = None
    service: str
    level: Literal["INFO", "WARN", "ERROR"]
    trace_id: str | None = None
    message: str
    fields: dict[str, Any] = Field(default_factory=dict)
    source_ref: dict[str, Any]

    @model_validator(mode="after")
    def original_time_matches(self):
        if self.original_timestamp is not None:
            original = TypeAdapter(AwareDatetime).validate_python(self.original_timestamp)
            if original != self.timestamp:
                raise ValueError("original timestamp does not match the event timestamp")
        return self


class EvidenceBatch(BaseModel):
    chunks: list[Chunk] = Field(default_factory=list)
    coverage: Literal["complete", "partial", "unknown"]
    truncated: bool = False
    warnings: list[str] = Field(default_factory=list)


class RankingBatch(BaseModel):
    chunks: list[Chunk] = Field(default_factory=list)
    groups: list[dict[str, Any]] = Field(default_factory=list, max_length=12)
    truncated: bool = False
    selection_truncated: bool = False


class TimelineBatch(BaseModel):
    events: list[Event] = Field(default_factory=list)
    selection_truncated: bool = False


class Hypothesis(BaseModel):
    summary: str
    supporting_event_ids: list[str] = Field(min_length=1)
    contradicting_event_ids: list[str] = Field(default_factory=list)
    unknowns: list[str] = Field(default_factory=list)
    confidence: Literal["low", "medium", "high"]
    confidence_reason: str


class CommanderResult(BaseModel):
    clarification_question: str | None = None
    resolved_incident_time: AwareDatetime | None = Field(
        default=None,
        description="Incident time explicitly provided in the question or clarification, including date and timezone; otherwise null.",
    )
    plan: Plan | None = None


class AnalystResult(BaseModel):
    hypotheses: list[Hypothesis] = Field(default_factory=list)


class SkepticResult(BaseModel):
    verdict: Literal["supported", "investigate_further", "insufficient_evidence"]
    reason: str
    missing_evidence: list[str] = Field(default_factory=list)
    suggested_next_search: str | None = None
    supported_hypothesis_index: int | None = Field(default=None, ge=0, strict=True,
        description="Zero-based supported hypothesis index; required when more than one hypothesis exists.")
    actionable_incident: bool = Field(default=False, strict=True,
        description="True only when supported evidence establishes an incident requiring remediation; ordinary observations are false.")


class RunbookResult(BaseModel):
    runbook_id: str | None = None
    reason: str


class Report(BaseModel):
    text: str
    cited_event_ids: list[str] = Field(default_factory=list)


class FollowupRoute(BaseModel):
    needs_investigation: bool
    reason: str = Field(min_length=1, max_length=500)
    new_scope: bool = False
    context_answer: Report | None = None


class PriorDecision(BaseModel):
    kind: Literal['remediation', 'report']
    decision: Literal['approved', 'rejected', 'changes_requested', 'approve', 'reject', 'edit_and_approve', 'confirm', 'cancel']
    runbook_id: str | None = Field(default=None, max_length=128, pattern=r'^[A-Za-z0-9_-]+$')


class IncidentState(BaseModel):
    ingestion_triggered: bool = False
    incident_id: str
    owner_id: str
    dataset_id: str
    question: str = Field(min_length=1, max_length=8000)
    prior_questions: list[str] = Field(default_factory=list, max_length=3)
    prior_answers: list[str] = Field(default_factory=list, max_length=3)
    prior_context_event_ids: list[str] = Field(default_factory=list, max_length=30)
    prior_human_decisions: list[PriorDecision] = Field(default_factory=list, max_length=6)
    incident_memory: dict[str, Any] | None = None
    followup_route: str | None = None
    answer_kind: str | None = None
    followup_new_scope: bool = False
    followup_explicit_time: bool = False
    followup_explicit_service: bool = False
    followup_declined: bool = False
    followup_draft: Report | None = None
    incident_time: AwareDatetime | None = None
    timezone: str | None = None
    service_hint: str | None = None
    environment: str
    clarification_question: str | None = None
    clarification_response: str | None = None
    retrieval_plan: Plan | None = None
    search_retries: int = Field(default=0, ge=0, le=2)
    investigation_round: int = Field(default=0, ge=0, le=2)
    candidates: list[Chunk] = Field(default_factory=list)
    ranked_chunks: list[Chunk] = Field(default_factory=list)
    ranked_groups: list[dict[str, Any]] = Field(default_factory=list, max_length=12)
    prior_event_ids: list[str] = Field(default_factory=list)
    timeline: list[Event] = Field(default_factory=list)
    coverage: str = "unknown"
    retrieval_warnings: list[str] = Field(default_factory=list)
    hypotheses: list[Hypothesis] = Field(default_factory=list)
    skeptic_review: SkepticResult | None = None
    runbook: dict[str, Any] | None = None
    runbook_basis_services: list[str] = Field(default_factory=list)
    proposal_id: str | None = None
    review_revision_count: int = Field(default=0, ge=0, le=2)
    review: dict[str, Any] | None = None
    human_solution: str | None = None
    runbook_draft: dict[str, Any] | None = None
    report: Report | None = None
    aggregate: dict[str, Any] | None = None
    report_id: str | None = None
    report_review: dict[str, Any] | None = None
    status: str = "received"

    @field_validator("question")
    @classmethod
    def question_is_not_blank(cls, value):
        if not value.strip():
            raise ValueError("incident question must not be blank")
        return value
