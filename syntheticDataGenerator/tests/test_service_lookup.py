from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from payloom.events import SERVICES
from payloom.trace_index import lookup, lookup_citations, prepare


class ServiceLookupTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        for service in SERVICES:
            (self.directory / f"{service}.log").touch()

    def append(self, service, time, trace="a1"):
        text = f'{time} INFO {service} trace={trace} msg="service observation"'
        with (self.directory / f"{service}.log").open("a", encoding="utf-8") as out:
            out.write(text + "\n")
        return text

    def test_merge_by_absolute_time_and_source_line(self):
        payments = self.append("payments-svc", "2026-10-14T02:05:00.100+05:30")
        gateway = self.append("api-gateway", "2026-10-13T20:34:59.900+00:00")
        self.append("fraud-svc", "2026-10-13T20:35:00.000+00:00", "other")
        fraud = self.append("fraud-svc", "2026-10-13T20:35:00.100+00:00")
        retry = self.append("payments-svc", "2026-10-14T02:05:00.100+05:30")
        (self.directory / "outside.log").write_text("unrelated log\n")
        self.assertEqual(prepare(self.directory), 5)
        self.assertEqual(list(lookup_citations(self.directory, "a1")), [
            ("api-gateway.log:L1", gateway), ("fraud-svc.log:L2", fraud),
            ("payments-svc.log:L1", payments), ("payments-svc.log:L2", retry),
        ])
        self.assertFalse((self.directory / "outside.log.trace.sqlite3").exists())
        self.assertEqual(list(lookup_citations(self.directory, "missing")), [])

    def test_filter_reads_only_selected_service_and_live_appends(self):
        first = self.append("payments-svc", "2026-10-14T02:05:01+05:30")
        self.assertEqual(list(lookup_citations(self.directory, "a1", "payments-svc")),
                         [("payments-svc.log:L1", first)])
        self.assertEqual({p.name for p in self.directory.glob("*.sqlite3")},
                         {"payments-svc.log.trace.sqlite3"})
        next_event = self.append("payments-svc", "2026-10-14T02:05:02+05:30")
        self.assertEqual(list(lookup_citations(self.directory, "a1", "payments-svc"))[-1],
                         ("payments-svc.log:L2", next_event))

    def test_requested_scope_is_explicit_when_a_file_is_missing(self):
        (self.directory / "fraud-svc.log").unlink()
        self.assertEqual(list(lookup_citations(self.directory, "a1", "auth-svc")), [])
        with self.assertRaisesRegex(FileNotFoundError, r"fraud-svc\.log"):
            prepare(self.directory)
        with self.assertRaisesRegex(FileNotFoundError, r"fraud-svc\.log"):
            list(lookup_citations(self.directory, "a1"))
        with self.assertRaisesRegex(FileNotFoundError, r"fraud-svc\.log"):
            list(lookup_citations(self.directory, "a1", "fraud-svc"))

    def test_individual_file_uses_original_citation_style_and_api(self):
        text = self.append("fraud-svc", "2026-10-14T02:05:01+05:30")
        path = self.directory / "fraud-svc.log"
        self.assertEqual(list(lookup(path, "a1")), [(1, text)])
        self.assertEqual(list(lookup_citations(path, "a1")), [("L1", text)])


class TraceDirectoryTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "logs"
        self.root.mkdir()
        for service in SERVICES:
            (self.root / service).mkdir()

    def append(self, service, trace, stamp="2026-10-14T02:05:31+05:30", *, end="\n"):
        text = f'{stamp} INFO {service} trace={trace} msg="trace event"'
        with (self.root / service / f"{trace}.log").open("a", encoding="utf-8") as out:
            out.write(text + end)
        return text

    def test_lookup_by_filename_merges_times_keeps_retries_and_skips_unrelated(self):
        payment = self.append("payments-svc", "abc", "2026-10-14T02:05:32+05:30")
        retry = self.append("payments-svc", "abc", "2026-10-13T20:35:32+00:00")
        fraud = self.append("fraud-svc", "abc", "2026-10-13T20:35:31+00:00")
        unrelated = self.root / "ledger-svc" / "def.log"
        unrelated.write_text("unrelated, unparseable record\n")
        self.assertEqual(list(lookup_citations(self.root, "abc")), [
            ("fraud-svc/abc.log:L1", fraud), ("payments-svc/abc.log:L1", payment),
            ("payments-svc/abc.log:L2", retry)])
        self.assertEqual(list(lookup_citations(self.root, "abc", "payments-svc")), [
            ("payments-svc/abc.log:L1", payment), ("payments-svc/abc.log:L2", retry)])
        self.assertEqual(list(lookup_citations(self.root, "unknown")), [])
        unrelated.write_text("")
        self.assertEqual(prepare(self.root, rebuild=True), 3)
        self.assertEqual(list(self.root.rglob("*.sqlite3")), [])

    def test_incomplete_tail_and_later_append(self):
        self.append("payments-svc", "abc", end="")
        self.assertEqual(prepare(self.root), 0)
        self.assertEqual(list(lookup_citations(self.root, "abc")), [])
        with (self.root / "payments-svc" / "abc.log").open("a") as out:
            out.write("\n")
        self.assertEqual(prepare(self.root), 1)
        self.assertEqual(len(list(lookup_citations(self.root, "abc"))), 1)

    def test_path_must_match_service_and_trace_in_header(self):
        file = self.root / "payments-svc" / "abc.log"
        for service, trace in [("fraud-svc", "abc"), ("payments-svc", "def")]:
            file.write_text(f'2026-10-14T02:00:00+05:30 WARN {service} trace={trace} msg="ok"\n')
            with self.assertRaisesRegex(ValueError, r"payments-svc/abc\.log on line 1"):
                list(lookup_citations(self.root, "abc"))
            with self.assertRaises(ValueError):
                prepare(self.root)

    def test_invalid_trace_and_symlinks(self):
        for trace in ("../abc", "folder/abc", "."):
            with self.assertRaises(ValueError):
                list(lookup_citations(self.root, trace))
        other = self.root.parent / "other"
        other.mkdir()
        file = self.root / "fraud-svc" / "abc.log"
        file.symlink_to(other / "secret.log")
        with self.assertRaisesRegex(ValueError, "symlink"):
            list(lookup_citations(self.root, "abc"))
        with self.assertRaisesRegex(ValueError, "symlink"):
            prepare(self.root)
        file.unlink()
        file.parent.rmdir()
        file.parent.symlink_to(other, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "symlink"):
            list(lookup_citations(self.root, "abc"))
        # Filtering must not touch the other services at all.
        self.assertEqual(list(lookup_citations(self.root, "abc", "payments-svc")), [])
