"""Generate, stream and trace synthetic PayLoom logs."""
import argparse
import json
from contextlib import nullcontext
from datetime import date, datetime, time, timedelta
from itertools import islice
import math
import os
import sqlite3
from pathlib import Path
import re
import sys
from tempfile import NamedTemporaryFile
from time import monotonic, sleep

from .events import IST, SERVICES
from .generator import iter_events
from .json_logs import json_line
from .service_files import write_service_files
from .trace_index import lookup_citations, prepare
from .upload import add_storage_options, preview_day, run_oci_command


def cli(prog="python3 -m payloom"):
    parser = argparse.ArgumentParser(prog=prog, description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    batch = commands.add_parser("generate", help="write a complete two-day dataset")
    stream = commands.add_parser("stream", help="publish batches until stopped")
    cloud = commands.add_parser("publish", help="generate redacted daily logs directly in OCI Object Storage")
    cloud.add_argument("--run-id", help="object prefix identifier (default: <start-date>-seed<seed>)")
    add_storage_options(cloud)
    daily = commands.add_parser("publish-day", help="publish one simulated IST date to stable service keys")
    daily.add_argument("--date", type=date.fromisoformat, default=datetime.now(IST).date(),
                       help="IST date to publish (default: today)")
    daily.add_argument("--dry-run", action="store_true", help="compute the receipt offline")
    add_storage_options(daily, daily=True)
    for command in (batch, stream, cloud):
        command.add_argument("--start-date", type=date.fromisoformat, default=date(2026, 10, 13),
                             help="first simulated day in India, YYYY-MM-DD (default: 2026-10-13)")
        command.add_argument("--lines", type=int, default=300_000,
                             help="events per two-day cycle, 10000 to 500000 (default: 300000)")
        command.add_argument("--seed", type=int, default=42, help="background traffic seed (default: 42)")
    for command in (batch, stream):
        dest = command.add_mutually_exclusive_group()
        dest.add_argument("--run-id", help="write daily JSONL to synthetic/payloom/<run-id>")
        dest.add_argument("--service-dir", type=Path, help="custom run root for <service>/YYYY-MM-DD_log.jsonl")
        dest.add_argument("--output", default="-", help="one combined redacted JSONL file, or - for stdout (default)")
    stream.add_argument("--rate", type=float, default=20.0, help="target events per wall-clock second")
    stream.add_argument("--batch-size", type=int, default=10, help="number of events to flush together")
    stream.add_argument("--max-events", type=int, help="stop after publishing this many events")
    index = commands.add_parser("index", help="validate a daily JSONL run or index a combined log")
    index.add_argument("log", type=Path, help="combined log file or service directory")
    index.add_argument("--rebuild", action="store_true", help="rescan from the beginning")
    trace = commands.add_parser("trace", help="show a trace timeline with source line numbers")
    trace.add_argument("log", type=Path, help="combined log file or service directory")
    trace.add_argument("trace_id")
    trace.add_argument("--service", choices=SERVICES, help="only show events from this service")
    args, unknown = parser.parse_known_args()
    if unknown:
        parser.error("Unrecognized arguments. See --help for supported options.")
    if args.command in {"index", "trace", "publish-day"}:
        return args
    if args.command == "publish" and args.run_id is None:
        args.run_id = f"{args.start_date.isoformat()}-seed{args.seed}"
    if args.run_id is not None:
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}", args.run_id):
            parser.error("--run-id must be one directory name containing letters, digits, dots, dashes or underscores")
        if args.command != "publish":
            args.service_dir = Path("synthetic", "payloom", args.run_id)
    if not 10_000 <= args.lines <= 500_000:
        parser.error("--lines must be between 10000 and 500000")
    if args.start_date > date.max - timedelta(days=2):
        parser.error("--start-date must leave room for a two-day cycle")
    if args.command == "stream":
        if not math.isfinite(args.rate) or args.rate <= 0:
            parser.error("--rate must be a finite positive number")
        if not 1 <= args.batch_size <= 10_000:
            parser.error("--batch-size must be between 1 and 10000")
        if args.max_events is not None and args.max_events < 1:
            parser.error("--max-events must be positive")
    return args


def write_corpus(events, path):
    if path is None:
        sys.stdout.writelines(json_line(event) + "\n" for event in events)
        sys.stdout.flush()
        return
    if path.exists():
        raise FileExistsError(path)
    # Publish the completed file atomically, even when two producers pick the same name.
    pending = NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", delete=False)
    temporary = Path(pending.name)
    try:
        with pending as output:
            output.writelines(json_line(event) + "\n" for event in events)
        os.link(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def successive_events(start, lines, seed):
    cycle = 0
    while True:
        yield from iter_events(start, lines, seed, cycle)
        start += timedelta(days=2)
        cycle += 1


def paced_batches(events, rate, batch_size, limit):
    published = 0
    while limit is None or published < limit:
        count = batch_size if limit is None else min(batch_size, limit - published)
        started = monotonic()
        batch = list(islice(events, count))
        if not batch:
            return
        yield batch
        published += len(batch)
        if len(batch) < count:
            return
        if limit is None or published < limit:
            sleep(max(0, count / rate - (monotonic() - started)))


def publish(events, output, rate, batch_size, limit):
    for batch in paced_batches(events, rate, batch_size, limit):
        output.writelines(json_line(event) + "\n" for event in batch)
        output.flush()


def main(prog="python3 -m payloom"):
    args = cli(prog)
    try:
        if args.command == "publish-day" and args.dry_run:
            print(json.dumps(preview_day(args.date)))
            return 0
        if args.command in {"publish", "publish-day"}:
            return run_oci_command(args)
        if args.command == "index":
            print(f"{prepare(args.log, args.rebuild):,} complete lines ready for trace lookup from {args.log}")
            return 0
        if args.command == "trace":
            matches = 0
            for citation, raw in lookup_citations(args.log, args.trace_id, args.service):
                print(f"[{citation}] {raw}")
                matches += 1
            if not matches:
                print("No matching events in this log and service scope.", file=sys.stderr)
                return 1
            return 0
        start = datetime.combine(args.start_date, time.min, tzinfo=IST)
        if args.service_dir is not None:
            if args.command == "generate":
                events = iter_events(start, args.lines, args.seed)
                write_service_files(args.service_dir, [events])
            else:
                events = successive_events(start, args.lines, args.seed)
                batches = paced_batches(events, args.rate, args.batch_size, args.max_events)
                write_service_files(args.service_dir, batches, live=True)
            return 0
        path = None if args.output == "-" else Path(args.output)
        if path is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
        if args.command == "generate":
            write_corpus(iter_events(start, args.lines, args.seed), path)
        else:
            destination = nullcontext(sys.stdout) if path is None else path.open("x", encoding="utf-8")
            with destination as output:
                publish(successive_events(start, args.lines, args.seed), output,
                        args.rate, args.batch_size, args.max_events)
    except BrokenPipeError:
        # Avoid a second flush error during interpreter shutdown when a reader exits.
        with open(os.devnull, "w") as sink:
            os.dup2(sink.fileno(), sys.stdout.fileno())
    except KeyboardInterrupt:
        return 130
    except FileExistsError as exc:
        print(f"Destination already exists: {exc.filename or exc}. Choose a new path for this run.", file=sys.stderr)
        return 1
    except (OSError, OverflowError, ValueError, sqlite3.Error) as exc:
        print(f"PayLoom: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
