import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from payloom.events import SERVICES
from payloom.trace_index import lookup, lookup_citations, prepare


class DailyLookupTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for service in SERVICES:
            (self.root / service).mkdir()

    def put(self, service, day, stamp, trace="t1", end="\n", **overrides):
        row = dict(timestamp=stamp, level="INFO", service=service, trace_id=trace,
                   message='Price is ₹5\nplus tax', fields={"planted": True})
        row.update(overrides)
        text = json.dumps(row, ensure_ascii=False)
        path = self.root / service / (day + "_log.jsonl")
        with path.open("a", encoding="utf-8") as f:
            f.write(text + end)
        return path, text

    def test_daily_partitions_across_midnight_and_tied_instants(self):
        _, first = self.put("api-gateway", "2026-10-13", "2026-10-13T23:59:59.500+05:30")
        _, fraud = self.put("fraud-svc", "2026-10-14", "2026-10-13T18:30:00.500+00:00")
        path, late = self.put("payments-svc", "2026-10-14", "2026-10-14T00:01:00.500+05:30")
        self.put("payments-svc", "2026-10-14", "2026-10-14T00:01:00.600+05:30", trace="other")
        _, retry = self.put("payments-svc", "2026-10-14", "2026-10-14T00:00:00.500+05:30")
        self.assertEqual(prepare(self.root), 5)
        self.assertEqual(prepare(path), 3)
        self.assertEqual(list(lookup(path, "t1")), [(3, retry), (1, late)])
        self.assertEqual(list(lookup_citations(path, "t1", "auth-svc")), [])
        self.assertEqual(list(lookup_citations(path, "t1")), [
            ("payments-svc/2026-10-14_log.jsonl:L3", retry),
            ("payments-svc/2026-10-14_log.jsonl:L1", late),
        ])
        self.assertEqual(list(lookup_citations(self.root, "t1")), [
            ("api-gateway/2026-10-13_log.jsonl:L1", first),
            ("fraud-svc/2026-10-14_log.jsonl:L1", fraud),
            ("payments-svc/2026-10-14_log.jsonl:L3", retry),
            ("payments-svc/2026-10-14_log.jsonl:L1", late),
        ])
        self.assertEqual(list(self.root.rglob("*.sqlite3")), [])
        (self.root/"fraud-svc"/"2026-10-14_log.jsonl").write_text("invalid\n")
        filtered = list(lookup_citations(self.root, "t1", "payments-svc"))
        self.assertEqual([s for s, _ in filtered], ["payments-svc/2026-10-14_log.jsonl:L3",
                                                  "payments-svc/2026-10-14_log.jsonl:L1"])

    def test_combined_json_with_log_extension_from_empty_through_append(self):
        from tests.test_cli import invoke

        combined = self.root / "payments-svc" / "combined.log"
        result = invoke("generate", "--lines", "10000", "--output", combined)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(prepare(combined), 10000)
        self.assertEqual(len(list(lookup(combined, "e0000000000014"))), 5)

        live = self.root / "growing.log"
        live.touch()
        self.assertEqual(prepare(live), 0)
        self.assertEqual(list(lookup(live, "t1")), [])
        _, row = self.put("auth-svc", "2026-10-13", "2026-10-13T10:00:00+05:30")
        live.write_text(" " + row, encoding="utf-8")
        self.assertEqual(prepare(live), 0)
        with live.open("a") as out:
            out.write("\n")
        self.assertEqual(list(lookup_citations(live, "t1")), [("L1", " " + row)])
        self.assertEqual(prepare(live), 1)

    def test_incomplete_tail_then_append(self):
        path, row = self.put("auth-svc", "2026-10-13", "2026-10-13T10:00:00+05:30", end="")
        self.assertEqual(prepare(self.root), 0)
        self.assertEqual(list(lookup_citations(self.root, "t1")), [])
        with path.open("a") as out:
            out.write("\n")
        self.assertEqual(list(lookup_citations(self.root, "t1")),
                         [("auth-svc/2026-10-13_log.jsonl:L1", row)])

    def test_malformed_records_and_misfiled_events(self):
        path, valid = self.put("payments-svc", "2026-10-14", "2026-10-14T02:05:31+05:30")
        for key, value in [("trace_id", "../other"), ("service", "fraud-svc"), ("level", "DEBUG"),
                           ("message", 3), ("fields", None), ("timestamp", "2026-10-14T02:05:31"),
                           ("timestamp", "2026-10-13T18:20:00+00:00")]:
            with self.subTest(key=key, value=value):
                material = json.loads(valid)
                material[key] = value
                path.write_text(valid + "\n" + json.dumps(material) + "\n")
                with self.assertRaisesRegex(ValueError, r"payments-svc/2026-10-14_log.jsonl on line 2"):
                    prepare(self.root)
        path.write_bytes(b'\xff\n')
        with self.assertRaisesRegex(ValueError, "line 1"):
            list(lookup(path, "t1"))

    def test_rejects_bad_partition_name_and_symlink(self):
        path, _ = self.put("auth-svc", "2026-02-30", "2026-10-14T02:05:31+05:30")
        with self.assertRaisesRegex(ValueError, "partition filename"):
            prepare(self.root)
        path.unlink()
        file = self.root / "auth-svc" / "2026-10-14_log.jsonl"
        file.symlink_to(self.root / "secret")
        with self.assertRaisesRegex(ValueError, "symlink"):
            list(lookup_citations(self.root, "t1", "auth-svc"))
