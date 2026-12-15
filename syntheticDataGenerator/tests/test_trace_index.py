from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from payloom.trace_index import lookup, prepare
from tests.test_cli import invoke


def line(trace, service, sec, message="synthetic sample"):
    return (f'2026-10-14T02:05:{sec:02}.100+05:30 INFO {service} '
            f'trace={trace} msg="{message}"\n').encode()


class TraceIndexTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "test.log"
        self.lines = [
            line("a1", "payments-svc", 34, "UPI retry ₹500"),
            line("a2", "payments-svc", 32),
            line("a1", "fraud-svc", 31),
            line("a1", "api-gateway", 35),
            line("a1", "payments-svc", 34, "another retry"),
        ]
        self.path.write_bytes(b"".join(self.lines))

    def test_cli_preserves_lines_repeated_hops_and_service_scope(self):
        self.assertEqual(invoke("index", self.path).returncode, 0)
        result = invoke("trace", self.path, "a1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "".join(f"[L{i}] {self.lines[i-1].decode()}" for i in (3, 1, 5, 4)))
        self.assertEqual([n for n, _ in lookup(self.path, "a1", "payments-svc")], [1, 5])
        miss = invoke("trace", self.path, "a1", "--service", "db-proxy")
        self.assertEqual(miss.returncode, 1)
        self.assertFalse(miss.stdout)
        self.assertEqual(self.path.read_bytes(), b"".join(self.lines))
        self.assertFalse(list(lookup(self.path, "unknown")))

    def test_appended_partial_line_and_repeated_or_concurrent_indexing(self):
        self.assertEqual(prepare(self.path), 5)
        last = line("a2", "db-proxy", 36)
        with self.path.open("ab") as out:
            out.write(last[:-1])
        self.assertEqual(prepare(self.path), 5)
        with self.path.open("ab") as out:
            out.write(b"\n")
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(list(pool.map(prepare, [self.path, self.path])), [6, 6])
        self.assertEqual([n for n, _ in lookup(self.path, "a2")], [2, 6])

    def test_source_replacement_and_truncation(self):
        self.assertEqual(prepare(self.path), 5)
        replacement = self.path.with_name("replacement.log")
        replacement.write_bytes(line("a3", "fraud-svc", 31) * 10)
        replacement.replace(self.path)
        self.assertEqual(prepare(self.path), 10)
        self.assertEqual(list(lookup(self.path, "a1")), [])
        self.path.write_bytes(line("a4", "fraud-svc", 31))
        self.assertEqual(prepare(self.path), 1)
        self.assertEqual(list(lookup(self.path, "a3")), [])

    def test_refresh_failure_rolls_back_appended_lines(self):
        initial = self.path.read_bytes()
        self.assertEqual(prepare(self.path), 5)
        with self.path.open("ab") as out:
            out.write(line("a3", "fraud-svc", 31) + b"broken record\n")
        with self.assertRaisesRegex(ValueError, "line 7"):
            prepare(self.path)
        with closing(sqlite3.connect(str(self.path) + ".trace.sqlite3")) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM log_lines").fetchone(), (5,))
        self.path.write_bytes(initial + line("a3", "fraud-svc", 31))
        self.assertEqual(prepare(self.path, rebuild=True), 6)
        self.assertEqual([n for n, _ in lookup(self.path, "a3")], [6])
