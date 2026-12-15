"""The raw PayLoom line format consumed by the incident investigator."""
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import json
import re

SERVICES = (
    "api-gateway", "auth-svc", "payments-svc", "fraud-svc", "ledger-svc",
    "notification-svc", "deploy-svc", "db-proxy",
)
IST = timezone(timedelta(hours=5, minutes=30))
_TRACE_ID = re.compile(r"[A-Za-z0-9_]{1,128}")
_BARE = re.compile(r"^[A-Za-z0-9_.:/+@-]+$")


def trace_filename(trace_id: str) -> str:
    """Use one literal path component for a PayLoom trace ID."""
    if not _TRACE_ID.fullmatch(trace_id):
        raise ValueError("Invalid trace ID")
    return f"{trace_id}.log"


def _value(value):
    if isinstance(value, str) and _BARE.fullmatch(value):
        return value
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


@dataclass(frozen=True)
class Event:
    timestamp: datetime
    level: str
    service: str
    trace_id: str
    message: str
    fields: dict = field(default_factory=dict)

    def to_line(self) -> str:
        msg = json.dumps(self.message, ensure_ascii=False)
        line = (f"{self.timestamp.isoformat(timespec='milliseconds')} {self.level} "
                f"{self.service} trace={self.trace_id} msg={msg}")
        if self.fields:
            line += " " + " ".join(f"{key}={_value(value)}" for key, value in self.fields.items())
        return line
