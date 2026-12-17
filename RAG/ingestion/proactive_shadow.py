"""Train a new Oracle shadow model on a declared healthy day and score held-out windows.

Run python -m RAG.ingestion.proactive_shadow --help for input shapes. The scorer in
Application.proactive_svm uses the same versioned features on published datasets.
"""
import argparse
from datetime import datetime, time, timedelta
from itertools import takewhile
import json
import os
from pathlib import Path
from uuid import uuid4

from Application.proactive_rules import build_windows, instant
from Application.proactive_svm import OracleShadowScorer, heldout_inputs_digest, train_shadow_model
from syntheticDataGenerator.payloom.events import IST, SERVICES
from syntheticDataGenerator.payloom.generator import iter_events
from syntheticDataGenerator.payloom.json_logs import event_record


def connect_shadow():
    import oracledb

    prefix = "PAYLOOM_SVM_DB_"
    user, password, dsn = (os.environ.get(prefix + k) for k in ("USER", "PASSWORD", "DSN"))
    if not all((user, password, dsn)):
        raise ValueError("Configure the dedicated PayLoom SVM database connection")
    if user.strip().upper() in {"SYS", "SYSTEM", "ADMIN"}:
        raise ValueError("Use a scoped model schema")
    options = {}
    if wallet := os.environ.get(prefix + "WALLET_DIR"):
        options.update(config_dir=wallet, wallet_location=wallet,
                       wallet_password=os.environ.get(prefix + "WALLET_PASSWORD"))
    return oracledb.connect(user=user, password=password, dsn=dsn, retry_count=0,
                            tcp_connect_timeout=8, **options)


def synthetic_baseline(day, *, seed=42, lines=300_000):
    """The generator places its checkout incidents on day two. Use day one's daytime slice."""
    start = datetime.combine(day, time(), IST)
    left, right = start + timedelta(hours=8), start + timedelta(hours=18)
    events = iter_events(start, lines, seed)
    normalized = ({"event_id": str(index), "record": event_record(e)}
                  for index, e in enumerate(takewhile(lambda e: e.timestamp < right, events))
                  if e.timestamp >= left)
    windows = build_windows(normalized, services=SERVICES,
                            coverage=[{"start": left.isoformat(), "end": right.isoformat()}])
    # In a complete input partition a service can have no observed rows. Such
    # windows have no count vector and must stay outside the learned baseline.
    return [w for w in windows if w["coverage"] == "observed"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--training-day", type=lambda s: datetime.strptime(s, "%Y-%m-%d").date(),
                        required=True, help="Healthy generator day one (IST), before all held-out intervals")
    parser.add_argument("--evaluation-start", required=True, help="Start of held-out period, including UTC offset")
    parser.add_argument("--windows", required=True, type=Path, help="JSON list of held-out build_windows outputs")
    parser.add_argument("--out", required=True, type=Path, help="New JSON receipt path")
    parser.add_argument("--model", default=None, help="New uppercase PLSVM_ model; default uses a unique suffix")
    parser.add_argument("--seed", default=42, type=int)
    parser.add_argument("--lines", default=300_000, type=int)
    args = parser.parse_args()
    cutoff = instant(args.evaluation_start)
    if args.training_day >= cutoff.astimezone(IST).date():
        parser.error("The training day must precede the evaluation day")
    windows = json.loads(args.windows.read_text())
    if not windows or any(instant(w["start"]) < cutoff for w in windows):
        parser.error("Provide held-out windows at or after the evaluation cutoff")
    heldout_digest = heldout_inputs_digest(windows)
    baseline = synthetic_baseline(args.training_day, seed=args.seed, lines=args.lines)
    name = args.model or "PLSVM_" + uuid4().hex[:16].upper()
    if args.out.exists():
        parser.error("Choose a fresh receipt path")
    with connect_shadow() as connection:
        result = train_shadow_model(connection, baseline, model_name=name, evaluation_start=cutoff)
        scores = OracleShadowScorer(connection, name).score_windows(windows)
    result.update(seed=args.seed, synthetic_cycle_lines=args.lines, training_day_ist=args.training_day.isoformat(),
                  heldout_inputs_sha256=heldout_digest,
                  windows=[dict(service=w["service"], start=w["start"], **s) for w, s in zip(windows, scores)])
    with args.out.open("x", encoding="utf-8") as receipt:
        json.dump(result, receipt, indent=2, allow_nan=False)
        receipt.write("\n")
    if any(s["verdict"] == "unavailable" and s["reason"] != "insufficient_window_coverage" for s in scores):
        raise SystemExit("Oracle did not score every eligible window; see the receipt")


if __name__ == "__main__":
    main()
