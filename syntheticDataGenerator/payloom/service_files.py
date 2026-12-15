"""Write redacted events to <service>/YYYY-MM-DD_log.jsonl under a run root."""
from collections import defaultdict
from itertools import islice
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from .events import IST, SERVICES
from .json_logs import json_line


def _append_lines(path, lines):
    if path.parent.is_symlink() or path.is_symlink():
        raise ValueError("A service log path must not be a symbolic link")
    flags = os.O_CREAT | os.O_APPEND | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
    with os.fdopen(os.open(path, flags, 0o600), "w", encoding="utf-8") as output:
        output.writelines(lines)


def _write_batches(directory, batches):
    for batch in batches:
        events = iter(batch)
        # Batch generation can supply the full corpus as a single iterator.
        # Bound memory and close each file before opening the next.
        while chunk := list(islice(events, 1024)):
            groups = defaultdict(list)
            for event in chunk:
                line = json_line(event)
                day = event.timestamp.astimezone(IST).date().isoformat()
                groups[event.service, day + "_log.jsonl"].append(line + "\n")
            for (service, name), lines in groups.items():
                _append_lines(directory / service / name, lines)


def write_service_files(directory: Path, batches, *, live=False):
    """Publish a finished tree or make the service directories visible for live playback."""
    if os.path.lexists(directory):
        raise FileExistsError(directory)
    directory.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=directory.parent) as staging:
        pending = Path(staging) / "logs"
        pending.mkdir(mode=0o700)
        for service in SERVICES:
            (pending / service).mkdir()
        if not live:
            _write_batches(pending, batches)
        if os.path.lexists(directory):
            raise FileExistsError(directory)
        pending.rename(directory)
    if live:
        _write_batches(directory, batches)
