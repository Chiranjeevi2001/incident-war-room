"""Collect execution timings in the active investigation task."""

from contextlib import contextmanager
from contextvars import ContextVar
from time import monotonic

from langgraph.errors import GraphInterrupt


stage_timings: ContextVar[list[dict] | None] = ContextVar("stage_timings", default=None)


@contextmanager
def time_stage(name: str):
    timings = stage_timings.get()
    if timings is None:
        yield
        return
    started = monotonic()
    status = "completed"
    try:
        yield
    except GraphInterrupt:
        status = "paused"
        raise
    except Exception:
        status = "failed"
        raise
    finally:
        timings.append({"name": name, "status": status, "duration_ms": round((monotonic() - started) * 1000)})
