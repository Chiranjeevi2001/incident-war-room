"""Materialize the reproducible October replay inputs from the PayLoom generator."""
import argparse
from collections import Counter
from datetime import datetime, timedelta
import json
import os
from pathlib import Path

from Application.proactive_rules import build_windows
from RAG.ingestion.pilot.pilot_db import digest
from syntheticDataGenerator.payloom.events import IST, SERVICES
from syntheticDataGenerator.payloom.generator import iter_events
from syntheticDataGenerator.payloom.json_logs import event_record


START = datetime(2026, 10, 13, tzinfo=IST)
RANGES = ((115,136), (298,306), (1198,1206))


def intervals():
    day = START + timedelta(days=1)
    return [dict(start=(day + timedelta(minutes=a)).isoformat(), end=(day + timedelta(minutes=b)).isoformat())
            for a,b in RANGES]


def sample_records():
    lines, source_ids = Counter(), {}
    day = (START + timedelta(days=1)).date()
    for event in iter_events(START, 300_000, 42):
        local = event.timestamp.astimezone(IST)
        minute = local.hour * 60 + local.minute
        key = f'synthetic/payloom/{event.service}/{local.date()}_log.jsonl'
        lines[key] += 1
        if local.date() != day or not any(a <= minute < b for a,b in RANGES):
            continue
        if key not in source_ids:
            source_ids[key] = digest(['seed=42, count=300000, cycle=0, 2026-10-13; synthetic replay',key])
        source_id, line = source_ids[key], lines[key]
        yield dict(source_id=source_id,object_key=key,line=line,event_id=digest([source_id,line]),record=event_record(event))


def write_sample(events_path, windows_path):
    selected = []
    with events_path.open('x') as stream:
        for row in sample_records():
            stream.write(json.dumps(row,separators=(',',':'))+'\n')
            selected.append(row)
    windows = build_windows(selected,coverage=intervals(),services=SERVICES)
    with windows_path.open('x') as output:
        json.dump(windows,output,separators=(',',':'))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--directory',required=True,type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    args.directory.mkdir(parents=True,exist_ok=True)
    write_sample(args.directory/'events.jsonl',args.directory/'windows.json')
