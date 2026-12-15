"""Stream a repeatable two-day PayLoom corpus with correlated payment traffic."""
from datetime import datetime, timedelta
from hashlib import blake2s
from heapq import merge
from operator import attrgetter
from random import Random
from typing import Iterator

from .events import Event, IST, SERVICES
from .incidents import incident_events


# Each path is a sample of one payment's lifecycle. Longer traces include
# accounting and receipt delivery. Short traces omit some service observations.
# Each four-path group has a fixed number of log lines.
_BASIC = ("checkout_started", "payment_created", "risk_scored", "authorized")
_VERIFIED = (_BASIC[0], "credential_verified", *_BASIC[1:])
_POSTED = (*_VERIFIED, "write_committed", "payment_completed")
_PATHS = (
    (_BASIC,),
    (_VERIFIED,),
    (_POSTED,),
    ((*_VERIFIED, "database_write", "write_committed", "payment_completed"),
     (*_POSTED, "receipt_sent")),
)

# Warning and error variants record transient failures and their recovery.
# The event field identifies the operation that ultimately succeeded.
_STAGES = {
    "checkout_started": ("api-gateway", (
        "Merchant checkout request received", "Merchant request waited for a worker",
        "First worker handoff failed; merchant request reassigned")),
    "credential_verified": ("auth-svc", (
        "Merchant credential verified", "Cache miss; merchant credential verified at origin",
        "Cache read failed; merchant credential verified at origin")),
    "payment_created": ("payments-svc", (
        "Payment created", "Payment created after idempotency lookup delay",
        "Idempotency cache read failed; payment created using durable lookup")),
    "risk_scored": ("fraud-svc", (
        "Fraud score returned", "Risk feature lookup delayed; fraud score returned",
        "Feature read failed; fallback cached risk score returned")),
    "authorized": ("payments-svc", (
        "Payment authorized after fraud check", "Payment authorization delayed by queue",
        "Authorization worker failed; retry authorized payment")),
    "database_write": ("db-proxy", (
        "Ledger write forwarded to primary", "Primary connection briefly busy; write forwarded",
        "Stale primary connection replaced; write forwarded")),
    "write_committed": ("ledger-svc", (
        "Payment entry committed to ledger", "Ledger entry committed after lock wait",
        "First lock acquisition failed; ledger entry committed on retry")),
    "payment_completed": ("payments-svc", (
        "Payment completed", "Payment completed after delayed posting acknowledgement",
        "Status persistence failed on first attempt; payment completion recorded on retry")),
    "receipt_sent": ("notification-svc", (
        "Payment receipt delivered", "Receipt delivery delayed; provider confirmed delivery",
        "First delivery attempt failed; provider confirmed delivery on retry")),
}
_OPS_MESSAGES = {
    "api-gateway": "route health sample recorded",
    "auth-svc": "session cache maintenance completed",
    "payments-svc": "payment worker heartbeat",
    "fraud-svc": "risk worker heartbeat",
    "ledger-svc": "posting batch metrics collected",
    "notification-svc": "receipt queue depth sampled",
    "deploy-svc": "deployment heartbeat; release unchanged",
    "db-proxy": "connection pool metrics collected",
}
_LEVELS = ("INFO", "WARN", "ERROR")
_DAY = 86_400
_FAILOVER_START = _DAY + 14 * 3600 + 30 * 60
_DEFERRED = {
    "database_write": ("primary_unavailable", "Ledger database primary is unavailable"),
    "write_committed": ("posting_pending", "Payment posting held for primary recovery"),
    "payment_completed": ("payment_pending", "Payment awaiting ledger posting"),
    "receipt_sent": ("receipt_pending", "Receipt waiting for payment completion"),
}
_PEAK_START = _DAY + 20 * 3600
_PEAK_LENGTH = 15 * 60
_WEIGHTED_SECONDS = 2 * _DAY + 3 * _PEAK_LENGTH


def _arrival_offset(index: int, total: int) -> float:
    # Map a uniform arrival clock to wall time, compressing the sale interval
    # fourfold. This makes the increase measurable from api-gateway records.
    weighted = index * _WEIGHTED_SECONDS / total
    if weighted < _PEAK_START:
        return weighted
    if weighted < _PEAK_START + 4 * _PEAK_LENGTH:
        return _PEAK_START + (weighted - _PEAK_START) / 4
    return weighted - 3 * _PEAK_LENGTH


def _payment_event(stamp, start, stage, trace, payment, rng, posting_deferred):
    # Classify by hop time in case a request straddles a window boundary.
    seconds = (stamp - start).total_seconds()
    daytime = seconds % _DAY
    quiet = 4.5 * 3600 <= daytime < 5.5 * 3600
    sale = _PEAK_START <= seconds < _PEAK_START + _PEAK_LENGTH
    roll = rng.random()
    level = 0
    if not quiet and roll < 0.119:
        level = 2 if roll < 0.023 and not sale else 1
    service, messages = _STAGES[stage]
    message = messages[level]
    # These are local work timings. End-to-end p95 is measured independently
    # by the checkout monitor and includes time waiting for a worker.
    fields = {"payment_id": payment, "local_work_ms": rng.randint(3, 25)}
    if stage == "credential_verified":
        fields["credential_kind"] = rng.choice(("merchant_api_key", "user_session"))
    elif stage == "risk_scored":
        fields.update(risk_score=rng.randint(1, 30), risk_decision="allow")
    elif stage == "receipt_sent":
        fields["channel"] = rng.choice(("sms", "email"))
    if posting_deferred and stage in _DEFERRED:
        stage, message = _DEFERRED[stage]
        level = 0
    fields["event"] = stage
    return Event(stamp, _LEVELS[level], service, trace, message, fields)


def _background(start, budget, seed, cycle):
    rows_per_group = sum(len(variants[0]) + 1 for variants in _PATHS)
    groups, tail = divmod(budget, rows_per_group)
    total = groups * 4
    salt = blake2s(f"{seed}:{cycle}".encode(), digest_size=4).hexdigest()
    namespace = f"{cycle:06x}{salt[:4]}"
    rng = Random(int(salt, 16))
    index = 0
    for _ in range(groups):
        paths = list(_PATHS)
        rng.shuffle(paths)
        for variants in paths:
            seconds = _arrival_offset(index, total)
            stamp = start + timedelta(seconds=seconds)
            # Bound offsets to the next arrival even for large custom corpora.
            path = rng.choice(variants)
            spacing = min(0.040, (_arrival_offset(index + 1, total) - seconds) / (len(path) + 1))
            trace = f"a{namespace}{index:05x}"
            payment = f"PAY-{namespace}-{index:05x}"
            # An unavailable primary delays downstream completion and receipts
            # for the entire trace, even if its last hop crosses the recovery time.
            posting_deferred = any(
                stage in ("database_write", "write_committed")
                and _FAILOVER_START <= seconds + hop * spacing < _FAILOVER_START + 90
                for hop, stage in enumerate(path)
            )
            for hop, stage in enumerate(path):
                when = stamp + timedelta(seconds=hop * spacing)
                yield _payment_event(when, start, stage, trace, payment, rng, posting_deferred)
            service = SERVICES[index % len(SERVICES)]
            yield Event(stamp + timedelta(seconds=len(path) * spacing), "INFO", service,
                        f"b{namespace}{index:05x}", _OPS_MESSAGES[service])
            index += 1

    # The final partial group contains independent heartbeat rows. Their trace
    # IDs cannot be mistaken for incomplete payment transactions.
    for i in range(tail):
        stamp = start + timedelta(days=2, milliseconds=i - tail)
        service = SERVICES[(index + i) % len(SERVICES)]
        yield Event(stamp, "INFO", service, f"b{namespace}{index+i:05x}", _OPS_MESSAGES[service])


def iter_events(start: datetime, count: int, seed: int, cycle: int = 0) -> Iterator[Event]:
    """Yield exactly count chronological records; start is this cycle's local midnight."""
    if not 10_000 <= count <= 500_000:
        raise ValueError("count must be between 10000 and 500000")
    if start.utcoffset() != IST.utcoffset(None) or cycle < 0:
        raise ValueError("use an India Standard Time start and a nonnegative cycle")
    if any((start.hour, start.minute, start.second, start.microsecond)):
        raise ValueError("start must be midnight")
    by_timestamp = attrgetter("timestamp")
    planted = incident_events(start, cycle)
    if len(planted) > count:
        raise ValueError("count is too small for the scheduled incidents")
    yield from merge(_background(start, count - len(planted), seed, cycle), planted, key=by_timestamp)
