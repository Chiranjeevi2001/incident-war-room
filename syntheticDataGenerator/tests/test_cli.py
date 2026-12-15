import json
from pathlib import Path
from subprocess import run
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from io import StringIO
from itertools import repeat

from payloom.__main__ import publish
from datetime import datetime
from payloom.events import Event, IST, SERVICES


def invoke(*args):
    return run([sys.executable, "-m", "payloom", *map(str, args)],
               capture_output=True, text=True, timeout=30)


class ProducerCLI(unittest.TestCase):
    def test_batch_replays_and_never_overwrites(self):
        with TemporaryDirectory() as tmp:
            destination = Path(tmp) / "output" / "events.jsonl"
            args = ("generate", "--lines", "10000", "--start-date", "2026-11-23")
            written = invoke(*args, "--output", destination)
            self.assertEqual(written.returncode, 0, written.stderr)
            original = destination.read_text(encoding="utf-8")
            self.assertEqual(len(original.splitlines()), 10_000)
            self.assertEqual(json.loads(original.splitlines()[0])["timestamp"], "2026-11-23T00:00:00.000+05:30")
            self.assertNotIn("sk_live_", original)
            self.assertEqual(invoke(*args).stdout, original)
            for command in (("generate",), ("stream", "--max-events", "1")):
                duplicate = invoke(*command, "--output", destination)
                self.assertNotEqual(duplicate.returncode, 0)
                self.assertEqual(destination.read_text(encoding="utf-8"), original)

    def test_stream_crosses_cycles_and_does_not_repeat_traces(self):
        feed = invoke("stream", "--lines", "10000", "--max-events", "10001", "--rate", "1000000",
                      "--batch-size", "64")
        self.assertEqual(feed.returncode, 0, feed.stderr)
        rows = feed.stdout.splitlines()
        self.assertEqual(len(rows), 10_001)
        last = json.loads(rows[-1])
        self.assertEqual(last["timestamp"], "2026-10-15T00:00:00.000+05:30")
        self.assertNotIn(last["trace_id"], {json.loads(row)["trace_id"] for row in rows[:-1]})

    def test_flush_and_pacing_on_partial_last_batch(self):
        class Consumer(StringIO):
            def __init__(self):
                super().__init__()
                self.snapshots = []

            def flush(self):
                self.snapshots.append(len(self.getvalue().splitlines()))

        sample = Event(datetime(2026, 10, 13, tzinfo=IST), "INFO", "payments-svc", "demo", "demo")

        output = Consumer()
        with patch("payloom.__main__.monotonic", return_value=0), patch("payloom.__main__.sleep") as sleep:
            publish(repeat(sample), output, rate=20, batch_size=4, limit=9)
        self.assertEqual(output.snapshots, [4, 8, 9])
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [0.2, 0.2])

    def test_bad_inputs_fail_before_opening_file(self):
        with TemporaryDirectory() as tmp:
            for i, args in enumerate([("--lines", "100"), ("--rate", "nan"), ("--rate", "0"),
                                      ("--batch-size", "0"), ("--max-events", "-5")]):
                target = Path(tmp) / str(i)
                result = invoke("stream", *args, "--output", target)
                self.assertEqual(result.returncode, 2)
                self.assertFalse(target.exists())

    def test_run_id_rejects_paths(self):
        self.assertEqual(invoke("generate", "--run-id", "../another-run").returncode, 2)
        self.assertEqual(invoke("generate", "--run-id", "run", "--output", "-").returncode, 2)

    def test_catalogs_resolve(self):
        base = Path(__file__).resolve().parents[1]
        services = json.loads((base / "data/service_map.json").read_text())["services"]
        self.assertEqual(set(services), set(SERVICES))
        for svc in services.values():
            self.assertTrue(set(svc["calls"]) <= set(SERVICES))
        runbooks = {row["id"]: row for row in json.loads((base / "data/runbooks.json").read_text())}
        self.assertEqual(set(runbooks), {"RB-03", "RB-07", "RB-09", "RB-12", "RB-15"})
        for case in json.loads((base / "evaluation/answer_key.json").read_text())["cases"]:
            if ref := case.get("runbook"):
                approved = runbooks[ref["id"]]
                self.assertEqual(ref["risk"], approved["risk"])
                self.assertTrue(ref["target"] in approved["applies_to"] or "*" in approved["applies_to"])
