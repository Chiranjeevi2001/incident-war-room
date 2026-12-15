"""Serialize synthetic PayLoom events for the redacted storage feed."""
import json
import re

from .events import Event, IST, SERVICES, trace_filename


REDACTED = "[REDACTED]"
# Match key spelling independently of separators, casing and common qualifiers
# such as customer_email, accessToken or x-api-key.
_PRIVATE_SUFFIXES = (
    "apikey", "accesskey", "authorization", "password", "passwd", "secret", "token",
    "secretkey", "phonecountrycode", "email", "emailaddress", "phone", "phonenumber",
    "mobile", "mobilenumber",
)
_ASSIGNMENT = re.compile(
    r"""(?ix)
    (?P<label>\b[\w.-]*?(?:api[_-]?key|access[_-]?key|authorization|password|passwd|secret|token|
                    email(?:[_-]?address)?|phone(?:[_-]?number)?|mobile(?:[_-]?number)?)
    ["']?\s*[=:]\s*)
    (?:"[^"\r\n]*"|'[^'\r\n]*'|(?:bearer\s+|basic\s+)?(?:\[REDACTED\]|[^\s,;&}\]]+))
    """
)
_BEARER = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]+")
_API_KEY = re.compile(r"(?i)\bsk_(?:live|test)_[A-Za-z0-9_-]+")
_EMAIL = re.compile(r"(?i)[\w.+%-]+@[\w.-]+\.[a-z]{2,}")
_PHONE = re.compile(r"(?<![\w-])\(?(?:\+?\d[ .()-]*){9,14}\d(?![\w-])")


def _redact_text(value):
    value = _PHONE.sub(REDACTED, value)
    value = _ASSIGNMENT.sub(lambda m: m["label"] + REDACTED, value)
    value = _BEARER.sub(REDACTED, value)
    value = _API_KEY.sub(REDACTED, value)
    return _EMAIL.sub(REDACTED, value)


def _redact_value(value):
    if isinstance(value, dict):
        clean = {}
        for key, item in value.items():
            normalized = re.sub(r"[^a-z0-9]", "", key.lower())
            if normalized.endswith(_PRIVATE_SUFFIXES):
                clean[key] = REDACTED
            elif normalized == "paymentid" and isinstance(item, str) and item.isdecimal():
                # A numeric transaction identifier can resemble a phone number.
                clean[key] = item
            else:
                clean[key] = _redact_value(item)
        return clean
    if isinstance(value, (list, tuple)):
        return [_redact_value(item) for item in value]
    return _redact_text(value) if isinstance(value, str) else value


def event_record(event: Event) -> dict:
    """Make a detached, JSON-compatible storage record with a stable trace ID."""
    if event.service not in SERVICES or event.level not in {"INFO", "WARN", "ERROR"}:
        raise ValueError("Invalid service or log level")
    if event.timestamp.utcoffset() is None:
        raise ValueError("A log timestamp must include its timezone")
    trace_filename(event.trace_id)
    return {
        "timestamp": event.timestamp.astimezone(IST).isoformat(timespec="milliseconds"),
        "level": event.level,
        "service": event.service,
        "trace_id": event.trace_id,
        "message": _redact_text(event.message),
        "fields": _redact_value(event.fields),
    }


def json_line(event: Event) -> str:
    """Encode one redacted UTF-8-compatible JSON line without a terminator."""
    return json.dumps(event_record(event), ensure_ascii=False, separators=(",", ":"), allow_nan=False)
