"""Shared data contracts for the incident investigation graph."""
from __future__ import annotations

from datetime import timezone
from typing import Any, Literal

from pydantic import AwareDatetime, BaseModel, Field, model_validator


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
    search_query: str = Field(min_length=1)
    reason: str = ""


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
    service: str
    level: Literal["INFO", "WARN", "ERROR"]
    trace_id: str | None = None
    message: str
    fields: dict[str, Any] = Field(default_factory=dict)
    source_ref: dict[str, Any]


class Hypothesis(BaseModel):
    summary: str
    supporting_event_ids: list[str] = Field(min_length=1)
    contradicting_event_ids: list[str] = Field(default_factory=list)
    unknowns: list[str] = Field(default_factory=list)
    confidence: Literal["low", "medium", "high"]
    confidence_reason: str


class CommanderResult(BaseModel):
    clarification_question: str | None = None
    plan: Plan | None = None


class AnalystResult(BaseModel):
    hypotheses: list[Hypothesis] = Field(default_factory=list)


class SkepticResult(BaseModel):
    verdict: Literal["supported", "investigate_further", "insufficient_evidence"]
    reason: str
    missing_evidence: list[str] = Field(default_factory=list)
    suggested_next_search: str | None = None


class RunbookResult(BaseModel):
    runbook_id: str | None = None
    reason: str


class Report(BaseModel):
    text: str
    cited_event_ids: list[str] = Field(default_factory=list)


class IncidentState(BaseModel):
    incident_id: str
    owner_id: str
    dataset_id: str
    question: str
    incident_time: AwareDatetime | None = None
    timezone: str | None = None
    service_hint: str | None = None
    environment: str
    clarification_question: str | None = None
    clarification_response: str | None = None
    retrieval_plan: Plan | None = None
    investigation_round: int = Field(default=0, ge=0, le=2)
    candidates: list[Chunk] = Field(default_factory=list)
    ranked_chunks: list[Chunk] = Field(default_factory=list)
    timeline: list[Event] = Field(default_factory=list)
    coverage: str = "unknown"
    hypotheses: list[Hypothesis] = Field(default_factory=list)
    skeptic_review: SkepticResult | None = None
    runbook: dict[str, Any] | None = None
    proposal_id: str | None = None
    review_revision_count: int = Field(default=0, ge=0, le=2)
    review: dict[str, Any] | None = None
    human_solution: str | None = None
    runbook_draft: dict[str, Any] | None = None
    report: Report | None = None
    report_id: str | None = None
    report_review: dict[str, Any] | None = None
    status: str = "received"
