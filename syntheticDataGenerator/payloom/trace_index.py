"""Map a trace ID to its cited lines in a combined log or service log directory."""
from contextlib import closing, contextmanager
from datetime import date, datetime, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
import stat

from .events import IST, SERVICES, trace_filename


_HEADER = re.compile(rb'^(\S+)\s+(?:INFO|WARN|ERROR)\s+([\w-]+)\s+trace=(\w+)\s+msg="')
_COLUMNS = """line_id INTEGER PRIMARY KEY, trace_id TEXT NOT NULL, service TEXT NOT NULL,
              event_time TEXT NOT NULL, byte_offset INTEGER NOT NULL, byte_count INTEGER NOT NULL"""


def _read_rows(source, stop, line_id=0):
    """Only advance the checkpoint past newline-terminated records in this snapshot."""
    while (offset := source.tell()) < stop:
        raw = source.readline(stop - offset)
        if not raw.endswith(b"\n"):
            break
        line_id += 1
        header = _HEADER.match(raw)
        if not header:
            raise ValueError(f"Invalid log header on line {line_id}")
        stamp, service, trace = (field.decode("ascii") for field in header.groups())
        try:
            timestamp = datetime.fromisoformat(stamp)
        except ValueError as exc:
            raise ValueError(f"Invalid timestamp on line {line_id}") from exc
        if timestamp.tzinfo is None or service not in SERVICES:
            raise ValueError(f"Invalid timezone or service on line {line_id}")
        sort_time = timestamp.astimezone(timezone.utc).isoformat(timespec="microseconds")
        yield (line_id, trace, service, sort_time, offset, len(raw)), raw


def _refresh(db, source, rebuild):
    db.execute(f"CREATE TABLE IF NOT EXISTS log_lines ({_COLUMNS})")
    db.execute("""CREATE INDEX IF NOT EXISTS by_trace_time
                  ON log_lines(trace_id, event_time, line_id)""")
    db.execute("""CREATE TABLE IF NOT EXISTS checkpoint (
        id INTEGER PRIMARY KEY CHECK (id = 1), device INTEGER, inode INTEGER,
        observed_size INTEGER, mtime_ns INTEGER, ctime_ns INTEGER, complete_bytes INTEGER
    )""")
    stat = os.fstat(source.fileno())
    identity = (stat.st_dev, stat.st_ino)
    times = (stat.st_mtime_ns, stat.st_ctime_ns)
    state = db.execute("SELECT device, inode, observed_size, mtime_ns, ctime_ns, complete_bytes "
                       "FROM checkpoint WHERE id = 1").fetchone()
    if state and state[:2] == identity and not rebuild:
        old_size = state[2]
        if stat.st_size == old_size and state[3:5] == times:
            return
        if stat.st_size > old_size:
            source.seek(state[5])
        else:
            rebuild = True
    else:
        rebuild = True
    if rebuild:
        db.execute("DELETE FROM log_lines")
    last_id = db.execute("SELECT coalesce(max(line_id), 0) FROM log_lines").fetchone()[0]
    db.executemany("INSERT INTO log_lines VALUES (?, ?, ?, ?, ?, ?)",
                   (row for row, _ in _read_rows(source, stat.st_size, last_id)))
    # readline may have consumed an incomplete tail. Restart at the last committed record.
    end = db.execute("SELECT byte_offset + byte_count FROM log_lines "
                     "ORDER BY line_id DESC LIMIT 1").fetchone()
    db.execute("INSERT OR REPLACE INTO checkpoint VALUES (1, ?, ?, ?, ?, ?, ?)",
               (*identity, stat.st_size, *times, end[0] if end else 0))


@contextmanager
def indexed_log(path: Path, rebuild=False):
    """Pin the open log and its index to the same local snapshot."""
    with path.open("rb") as source, closing(sqlite3.connect(str(path) + ".trace.sqlite3", timeout=30)) as db:
        with db:
            db.execute("BEGIN IMMEDIATE")
            _refresh(db, source, rebuild)
            yield source, db


def _service_files(directory, service=None):
    """Resolve only the requested services, including older flat-file datasets."""
    if service is not None and service not in SERVICES:
        raise ValueError(f"Unknown PayLoom service: {service}")
    for name in SERVICES if service is None else (service,):
        folder = directory / name
        if folder.is_symlink():
            raise ValueError(f"Unexpected service directory symlink: {folder}")
        if folder.is_dir():
            yield name, folder
            continue
        flat = directory / f"{name}.log"
        if flat.is_symlink():
            raise ValueError(f"Unexpected service log symlink: {flat}")
        if not flat.is_file():
            raise FileNotFoundError(f"Missing service logs: {folder} or {flat}")
        yield name, flat


def _trace_files(directory, trace_id):
    # Old partitions use the trace as a file name. Daily JSONL partitions can
    # contain any trace, and are enumerated only within the requested service.
    selected = trace_filename(trace_id) if trace_id is not None else None
    with os.scandir(directory) as entries:
        for entry in entries:
            if entry.name.endswith(".jsonl"):
                yield entry.name
            elif selected is None and entry.name.endswith(".log"):
                yield trace_filename(entry.name[:-4])
    if selected:
        yield selected


def _partition_day(name):
    day, suffix = name[:10], name[10:]
    try:
        calendar_day = date.fromisoformat(day)
    except ValueError:
        calendar_day = None
    if not calendar_day or calendar_day.isoformat() != day or suffix != "_log.jsonl":
        raise ValueError(f"Invalid daily partition filename: {name}")
    return calendar_day


def _invalid_constant(_):
    raise ValueError("Expected a JSON value")


def _daily_rows(source, size, path, trace_id=None, service=None, *, partitioned=False):
    partitioned = partitioned or path.name.endswith("_log.jsonl")
    expected_service = path.parent.name if partitioned and path.parent.name in SERVICES else None
    day = _partition_day(path.name) if partitioned else None
    line_id = 0
    while (offset := source.tell()) < size:
        raw = source.readline(size - offset)
        if not raw.endswith(b"\n"):
            break
        line_id += 1
        try:
            row = json.loads(raw.decode("utf-8"), parse_constant=_invalid_constant)
            stamp = datetime.fromisoformat(row["timestamp"])
            found_trace = row["trace_id"]
            trace_filename(found_trace)
            found_service = row["service"]
            if (stamp.tzinfo is None or found_service not in SERVICES
                    or row["level"] not in ("INFO", "WARN", "ERROR")
                    or not isinstance(row["message"], str) or not isinstance(row["fields"], dict)):
                raise ValueError
            if expected_service and found_service != expected_service:
                raise ValueError
            if day and stamp.astimezone(IST).date() != day:
                raise ValueError
        except (KeyError, TypeError, ValueError, OverflowError) as exc:
            raise ValueError(f"Invalid JSONL record in {path.parent.name}/{path.name} on line {line_id}") from exc
        if (trace_id is None or trace_id == found_trace) and (service is None or service == found_service):
            yield stamp.astimezone(timezone.utc).isoformat(timespec="microseconds"), line_id, raw


@contextmanager
def _open_log(path, dir_fd=None):
    if path.is_symlink():
        raise ValueError(f"Unexpected trace log symlink: {path}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path.name, flags, dir_fd=dir_fd) if dir_fd is not None else os.open(path, flags)
    with os.fdopen(fd, "rb") as source:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"Expected a regular trace log: {path}")
        yield source, info.st_size


def _is_jsonl(path):
    """Combined outputs may use any extension. Recheck when a live file grows."""
    if path.suffix == ".jsonl":
        return True
    with _open_log(path) as (source, size):
        return size == 0 or source.readline(size).lstrip().startswith(b"{")


def _partition_rows(directory, service, trace_id=None):
    """Read complete lines from daily JSONL and legacy per-trace partitions."""
    dir_fd = None
    if os.open in os.supports_dir_fd and hasattr(os, "O_NOFOLLOW"):
        dir_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        scan_dir = dir_fd if dir_fd is not None and os.scandir in os.supports_fd else directory
        for name in _trace_files(scan_dir, trace_id):
            path = directory / name
            try:
                with _open_log(path, dir_fd) as (source, size):
                    if name.endswith(".jsonl"):
                        for stamp, line_id, raw in _daily_rows(source, size, path, trace_id, partitioned=True):
                            yield stamp, f"{service}/{name}", line_id, raw
                    else:
                        for row, raw in _read_rows(source, size):
                            line_id, found_trace, found_service, stamp, _, _ = row
                            if found_service != service or found_trace != name[:-4]:
                                raise ValueError(f"Log header does not match {service}/{name} on line {line_id}")
                            yield stamp, f"{service}/{name}", line_id, raw
            except FileNotFoundError:
                if trace_id is None or name.endswith(".jsonl"):
                    raise
    finally:
        if dir_fd is not None:
            os.close(dir_fd)


def prepare(path, rebuild=False):
    path = Path(path)
    files = _service_files(path) if path.is_dir() else [(None, path)]
    total = 0
    for service, source_file in files:
        if source_file.is_dir():
            total += sum(1 for _ in _partition_rows(source_file, service))
        elif _is_jsonl(source_file):
            with _open_log(source_file) as (source, size):
                total += sum(1 for _ in _daily_rows(source, size, source_file))
        else:
            with indexed_log(source_file, rebuild) as (_, db):
                total += db.execute("SELECT coalesce(max(line_id), 0) FROM log_lines").fetchone()[0]
    return total


def _matching_lines(path, trace_id, service):
    path = Path(path)
    if service is not None and service not in SERVICES:
        raise ValueError(f"Unknown PayLoom service: {service}")
    if _is_jsonl(path):
        trace_filename(trace_id)
        with _open_log(path) as (source, size):
            for stamp, line_id, raw in sorted(_daily_rows(source, size, path, trace_id, service)):
                yield stamp, line_id, raw.decode("utf-8").rstrip("\r\n")
        return

    query = "SELECT event_time, line_id, service, byte_offset, byte_count FROM log_lines WHERE trace_id = ?"
    args = [trace_id]
    if service is not None:
        query += " AND service = ?"
        args.append(service)
    query += " ORDER BY event_time, line_id"
    with indexed_log(path) as (source, db):
        for event_time, line_id, saved_service, offset, size in db.execute(query, args):
            source.seek(offset)
            raw = source.read(size)
            header = _HEADER.match(raw)
            if (not header or header[2].decode("ascii") != saved_service
                    or header[3].decode("ascii") != trace_id or not raw.endswith(b"\n")):
                raise ValueError("Log contents changed at an indexed offset. Run index --rebuild.")
            yield event_time, line_id, raw.decode("utf-8").rstrip("\r\n")


def lookup(path, trace_id, service=None):
    """Return stable file line numbers and original event text in timestamp order."""
    for _, line_id, raw in _matching_lines(path, trace_id, service):
        yield line_id, raw


def lookup_citations(path, trace_id, service=None):
    """Return chronological (source citation, raw event) pairs for a single trace."""
    path = Path(path)
    if not path.is_dir():
        prefix = ""
        if path.suffix == ".jsonl" and path.parent.name in SERVICES:
            prefix = f"{path.parent.name}/{path.name}:"
        for line_id, raw in lookup(path, trace_id, service):
            yield f"{prefix}L{line_id}", raw
        return

    # Collect only this trace. Each file transaction closes before opening the next.
    matches = []
    for name, source_file in _service_files(path, service):
        if source_file.is_dir():
            for stamp, filename, line_id, raw in _partition_rows(source_file, name, trace_id):
                matches.append((stamp, filename, line_id, raw.decode("utf-8").rstrip("\r\n")))
        else:
            for stamp, line_id, raw in _matching_lines(source_file, trace_id, name):
                matches.append((stamp, source_file.name, line_id, raw))
    # Equal instants sort by source filename, then numeric line number.
    for _, filename, line_id, raw in sorted(matches):
        yield f"{filename}:L{line_id}", raw
