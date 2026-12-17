"""Read the operator's local uploader receipts. Never return raw provider messages."""
from dataclasses import dataclass
from datetime import date, datetime
import json
import os
from pathlib import Path
import re
from zoneinfo import ZoneInfo


IST = ZoneInfo("Asia/Kolkata")
FILENAME = re.compile(r"([0-9]{4}-[0-9]{2}-[0-9]{2})\.jsonl")
MAX_FILE_BYTES = 8 * 1024 * 1024


def _day(value):
    if not isinstance(value, str):
        return None
    try:
        day = date.fromisoformat(value)
    except ValueError:
        return None
    return day if day.isoformat() == value else None


def _time(value):
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value)
        if stamp.utcoffset() is not None:
            return stamp.astimezone(IST)
    except (ValueError, OverflowError):
        pass
    return None


def _count(value):
    return value if type(value) is int and value >= 0 else None


def _error(row):
    if row.get("http_status") == 401 and row.get("code") == "NotAuthenticated":
        return "OCI authentication failed (401 NotAuthenticated)"
    status = _count(row.get("http_status"))
    if status is not None and 400 <= status <= 599:
        return f"OCI returned HTTP {status}"
    return "Uploader reported a failure"


@dataclass
class _Pending:
    first_start: datetime
    count: int = 0
    attributable: dict | None = None


def _attempts(folder, execution_day):
    """Match publish terminals by target date; overlapping same-target starts have no receipt IDs."""
    path = folder / (execution_day.isoformat() + ".jsonl")
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError("Invalid receipt")
    with path.open("rb") as receipt:
        raw = receipt.read(MAX_FILE_BYTES + 1)
    if len(raw) > MAX_FILE_BYTES:
        raise ValueError("Oversized receipt")

    runs = []
    scheduled_seen = False
    pending = {}
    for line_number, line in enumerate(raw.splitlines(), 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except (ValueError, UnicodeError, RecursionError) as exc:
            # A writer may still be appending the terminal record.
            if runs and not raw.endswith(b"\n") and line == raw.rsplit(b"\n", 1)[-1]:
                break
            raise ValueError("Unreadable receipt") from exc
        if not isinstance(row, dict):
            continue
        event = row.get("event")
        if event not in ("start", "complete", "failed") or row.get("mode") != "publish":
            continue
        stamp = _time(row.get("at"))
        day = _day(row.get("day"))
        if stamp is None or day is None:
            continue
        if event == "start":
            if stamp.date() != execution_day:
                continue
            scheduled = not scheduled_seen and day == execution_day and (stamp.hour, stamp.minute) == (9, 0)
            scheduled_seen |= scheduled
            current = dict(id=f"{execution_day}:{line_number}", day=day.isoformat(), started_at=stamp.isoformat(),
                           finished_at=None, status="incomplete", error=None, objects=None, records=None,
                           scheduled=scheduled)
            runs.append(current)
            group = pending.setdefault(day, _Pending(stamp))
            group.count += 1
            group.attributable = current if group.count == 1 else None
            continue
        group = pending.get(day)
        if group is None or stamp < group.first_start:
            continue
        group.count -= 1
        if group.count == 0:
            del pending[day]
        # Once starts overlap, all their terminals are ambiguous, even the final one.
        current = group.attributable
        if current is not None:
            current["finished_at"] = stamp.isoformat()
            if event == "complete":
                current.update(status="succeeded", objects=_count(row.get("objects")), records=_count(row.get("records")))
            else:
                current.update(status="failed", error=_error(row))
    return runs


def _directory():
    configured = os.getenv("PAYLOOM_UPLOAD_RECEIPT_DIR")
    if configured:
        directory = Path(configured).expanduser()
        if directory.is_dir():
            return directory
    return None


def scheduled_upload(now=None):
    local = (now or datetime.now(IST)).astimezone(IST)
    result = dict(day=local.date().isoformat(), started_at=None, finished_at=None,
                  status="unavailable", error=None, objects=None, records=None)
    try:
        directory = _directory()
        if directory is None:
            return result
        runs = _attempts(directory, local.date())
    except FileNotFoundError:
        runs = []
    except (OSError, ValueError):
        return result
    scheduled = next((run for run in runs if run["scheduled"]), None)
    if scheduled:
        return {key: scheduled[key] for key in result}
    result["status"] = "scheduled" if local.hour < 9 else "missing"
    return result


def receipt_history(limit, cursor=None):
    result = dict(available=False, runs=[], next_cursor=None)
    try:
        directory = _directory()
        if directory is None:
            return result
        days = sorted((match.group(1) for p in directory.iterdir()
                       if (match := FILENAME.fullmatch(p.name)) and _day(match.group(1))), reverse=True)
        cursor_day = cursor.split(":")[0] if cursor else None
        if cursor_day and cursor_day not in days:
            raise LookupError("History cursor no longer exists")
        for file_day in days:
            if cursor_day and file_day > cursor_day:
                continue
            # Reverse first so starts in the same second follow their receipt order.
            attempts = sorted(reversed(_attempts(directory, date.fromisoformat(file_day))),
                              key=lambda run: run["started_at"], reverse=True)
            if file_day == cursor_day:
                pos = next((n for n, run in enumerate(attempts) if run["id"] == cursor), None)
                if pos is None:
                    raise LookupError("History cursor no longer exists")
                attempts = attempts[pos + 1:]
            for run in attempts:
                if len(result["runs"]) == limit:
                    result.update(available=True, next_cursor=result["runs"][-1]["id"])
                    return result
                result["runs"].append(run)
    except (OSError, ValueError):
        return result
    result["available"] = True
    return result
