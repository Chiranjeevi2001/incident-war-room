"""Internal backend evidence interface. Construct authorization contexts server-side."""
from .cloud import create_runtime
from .models import (
    EvidenceGroup, EvidenceSelection, EventEvidence, RetrievalContext, RetrievalError,
    RetrievalRequest, TimeWindow, TimelineResult,
)
from .pipeline import (
    build_timeline, get_chunk_events, get_trace_events, resolve_events,
    retrieve_evidence, search_chunks,
)

__all__ = [
    "create_runtime", "retrieve_evidence", "build_timeline", "search_chunks",
    "get_chunk_events", "get_trace_events", "resolve_events", "RetrievalContext",
    "RetrievalRequest", "TimeWindow", "EvidenceGroup", "EvidenceSelection",
    "EventEvidence", "TimelineResult", "RetrievalError",
]
