"""Atomic local catalog writes for explicitly approved engineer runbooks."""
from __future__ import annotations

import fcntl
import json
import os
from datetime import datetime, timezone
from pathlib import Path


def publish_runbook(path, *, runbook_id, title, procedure, services, principal_id):
    """Append one approved runbook idempotently while holding a process lock."""
    catalog_path = Path(path)
    lock_path = catalog_path.with_suffix(catalog_path.suffix + ".lock")
    with lock_path.open("a+", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
            if not isinstance(catalog, list):
                raise ValueError("Runbook catalog must contain a JSON list")
            existing = next((item for item in catalog if item.get("id") == runbook_id), None)
            if existing:
                return existing
            item = {
                "id": runbook_id,
                "title": title,
                "risk": "unassessed",
                "applies_to": sorted(set(services)),
                "procedure": procedure,
                "status": "approved",
                "approved_by": principal_id,
                "approved_at": datetime.now(timezone.utc).isoformat(),
            }
            catalog.append(item)
            temp = catalog_path.with_name(f".{catalog_path.name}.{os.getpid()}.tmp")
            with temp.open("w", encoding="utf-8") as stream:
                json.dump(catalog, stream, ensure_ascii=False, indent=2)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp, catalog_path)
            return item
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
