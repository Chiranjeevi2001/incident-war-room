"""Contracts shared by the evidence adapter and investigation graph."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, JsonValue, TypeAdapter, field_validator, model_validator


class RetrievalError(Exception):
    """A safe error code for callers; credentials and database messages stay private."""

    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, revalidate_instances="always")


class TimeWindow(Model):
    start: AwareDatetime
    end: AwareDatetime

    @model_validator(mode="after")
    def ordered(self):
        if self.start.astimezone(timezone.utc) >= self.end.astimezone(timezone.utc):
            raise ValueError("Window end must follow start")
        return self

    @property
    def minutes(self) -> float:
        return (self.end.astimezone(timezone.utc) - self.start.astimezone(timezone.utc)).total_seconds() / 60

    def contains(self, value: datetime) -> bool:
        return self.start <= value.astimezone(timezone.utc) < self.end


class RetrievalRequest(Model):
    dataset_id: str = Field(min_length=1, max_length=128)
    question: str = Field(min_length=1, max_length=8000)
    search_query: str = Field(min_length=1, max_length=8000)
    affected_services: list[str] = Field(min_length=1)
    services: list[str] = Field(min_length=1)
    window: TimeWindow


class SourceReference(Model):
    source_id: str
    object_key: str
    line_number: int = Field(ge=1)
    etag: str
    version_id: str | None = None
    sha256: str | None = None


class EventEvidence(Model):
    dataset_id: str
    event_id: str
    # Keep the exact original ISO string, including its offset and precision.
    timestamp: str = Field(json_schema_extra={"format": "date-time"})
    service: str
    level: Literal["INFO", "WARN", "ERROR"]
    trace_id: str | None = None
    message: str
    fields: dict[str, JsonValue] = Field(default_factory=dict)
    source_ref: SourceReference

    @field_validator("timestamp")
    @classmethod
    def aware(cls, value):
        TypeAdapter(AwareDatetime).validate_python(value)
        return value

    @property
    def when(self) -> datetime:
        return datetime.fromisoformat(self.timestamp.replace("Z", "+00:00")).astimezone(timezone.utc)


def event_order(event: EventEvidence):
    return (event.when, event.service, event.source_ref.object_key,
            event.source_ref.line_number, event.event_id)


class Coverage(Model):
    status: Literal["complete_for_requested_scope", "partial", "unknown"]
    warnings: list[str] = Field(default_factory=list)


class DatasetInfo(Model):
    dataset_id: str
    model: str
    dimensions: int
    region: str
    services: list[str]
    window: TimeWindow | None = None
    coverage_verified: bool = False
    coverage_windows: list[TimeWindow] = Field(default_factory=list)

    @model_validator(mode="after")
    def windows_within_dataset(self):
        for index, window in enumerate(self.coverage_windows):
            if self.window is None or window.start < self.window.start or window.end > self.window.end:
                raise ValueError("Coverage window is outside the dataset bounds")
            if index and self.coverage_windows[index - 1].end > window.start:
                raise ValueError("Coverage windows must be ordered and nonoverlapping")
        return self


class RetrievedChunk(Model):
    dataset_id: str
    chunk_id: str
    service: str
    parent_window: TimeWindow
    first_event_at: AwareDatetime
    last_event_at: AwareDatetime
    event_ids: list[str] = Field(default_factory=list)
    sanitized_text: str = ""
    retrieval_score: float
    vector_distance: float
    retrieval_score_type: Literal["rrf"] = "rrf"


class ChunkSearch(Model):
    chunks: list[RetrievedChunk]
    events: list[EventEvidence] = Field(default_factory=list)
    coverage: Coverage
    truncated: bool = False


class EventResult(Model):
    events: list[EventEvidence]
    truncated: bool = False
    unresolved_ids: list[str] = Field(default_factory=list)
    memberships: dict[str, list[str]] = Field(default_factory=dict)


class Repeat(Model):
    representative_event_id: str
    event_ids: list[str]
    count: int = Field(ge=1)


class EvidenceGroup(Model):
    dataset_id: str
    group_id: str
    kind: Literal["request", "change", "observation"]
    services: list[str]
    trace_ids: list[str]
    start: AwareDatetime
    end: AwareDatetime
    event_ids: list[str]
    successful_event_ids: list[str] = Field(default_factory=list)
    text: str
    text_truncated: bool = False
    repeats: list[Repeat] = Field(default_factory=list)
    retrieval_score: float = 0
    rerank_score: float | None = Field(default=None, ge=0, le=1)


class SignalGrade(Model):
    level: Literal["none", "partial", "strong", "unknown"]
    reason: str = Field(min_length=1)
    event_ids: list[str] = Field(default_factory=list)


class Signals(Model):
    specificity: SignalGrade
    affected_match: SignalGrade
    corroboration: SignalGrade
    timing: SignalGrade


class LeadCandidate(Model):
    group_id: str
    summary: str = Field(min_length=1)
    signals: Signals
    supporting_event_ids: list[str]
    impact_event_ids: list[str]
    counter_event_ids: list[str] = Field(default_factory=list)
    unknowns: list[str] = Field(default_factory=list)


class FollowUp(Model):
    search_query: str = Field(min_length=1, max_length=8000)
    services: list[str] = Field(min_length=1)
    reason: str = Field(min_length=1)


class Assessment(Model):
    candidates: list[LeadCandidate] = Field(default_factory=list, max_length=3)
    unknowns: list[str] = Field(default_factory=list)
    follow_up: FollowUp | None = None


class InvestigationLead(LeadCandidate):
    score: float = Field(ge=0, le=100)
    score_breakdown: dict[str, float]
    rerank_score: float = Field(ge=0, le=1)


class EvidenceSelection(Model):
    request: RetrievalRequest
    groups: list[EvidenceGroup] = Field(max_length=12)
    lead: InvestigationLead | None = None
    coverage: Coverage
    unknowns: list[str] = Field(default_factory=list)
    follow_up: FollowUp | None = None
    timings: dict[str, float] = Field(default_factory=dict)
    candidates_count: int = 0
    groups_count: int = 0
    search_order: list[str] = Field(default_factory=list)
    candidate_chunk_ids: list[str] = Field(default_factory=list)
    shortlist: list[EvidenceGroup] = Field(default_factory=list, max_length=30)
    truncated: bool = False


class TimelineResult(EventResult):
    coverage: Coverage
    timings: dict[str, float] = Field(default_factory=dict)


@dataclass(frozen=True)
class RetrievalContext:
    """Construct on the server from authenticated policy, never from model JSON.

    Store/model clients are shared for connection reuse. Each request gets its own
    immutable authorization context. Implementations are injectable for tests.
    """

    store: Any
    ai: Any
    principal_id: str
    allowed_datasets: frozenset[str]
    allowed_services: frozenset[str]
    permitted_window: TimeWindow
    service_map: dict[str, list[str]]
    max_window_minutes: int = 360
    deadline_seconds: float = 55
