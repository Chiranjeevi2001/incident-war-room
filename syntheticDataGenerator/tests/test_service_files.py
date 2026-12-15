from collections import defaultdict
from datetime import datetime, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from payloom.events import Event, IST, SERVICES
from payloom.json_logs import event_record
from payloom.service_files import write_service_files
from tests.test_cli import invoke


class ServiceFilesTests(unittest.TestCase):
    def test_daily_jsonl_matches_the_combined_output_byte_for_byte(self):
        for args in [("generate",), ("stream", "--rate", "1000000", "--batch-size", "50",
                                     "--max-events", "10010")]:
            with self.subTest(command=args[0]), TemporaryDirectory() as tmp:
                directory = Path(tmp) / "services"
                combined_file = Path(tmp) / "combined.log"
                common = (*args, "--lines", "10000", "--seed", "7")
                combined = invoke(*common, "--output", combined_file)
                self.assertEqual(combined.returncode, 0, combined.stderr)
                split = invoke(*common, "--service-dir", directory)
                self.assertEqual(split.returncode, 0, split.stderr)

                expected = defaultdict(bytearray)
                with combined_file.open("rb") as records:
                    for row in records:
                        record = json.loads(row)
                        day = datetime.fromisoformat(record["timestamp"]).astimezone(IST).date()
                        path = directory / record["service"] / f"{day}_log.jsonl"
                        expected[path].extend(row)

                self.assertEqual(set(directory.iterdir()), {directory / name for name in SERVICES})
                self.assertEqual(set(directory.glob("*/*")), set(expected))
                for path, content in expected.items():
                    self.assertEqual(path.read_bytes(), content, str(path.relative_to(directory)))

    def test_existing_directory_untouched_and_outputs_are_exclusive(self):
        with TemporaryDirectory() as tmp:
            directory = Path(tmp) / "services"
            directory.mkdir()
            file = directory / "api-gateway.log"
            file.write_text("previous run")
            for command in (("generate",), ("stream", "--max-events", "1")):
                result = invoke(*command, "--service-dir", directory)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(file.read_text(), "previous run")
                self.assertEqual(list(directory.iterdir()), [file])
            self.assertEqual(invoke("generate", "--service-dir", directory, "--output", "-").returncode, 2)

    def test_live_batches_roll_over_at_ist_midnight(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "live"
            before = datetime(2026, 10, 13, 18, 29, 59, tzinfo=timezone.utc)
            midnight = datetime(2026, 10, 13, 18, 30, tzinfo=timezone.utc)
            request = Event(before, "INFO", "payments-svc", "abc", "score requested")
            score = Event(midnight, "INFO", "fraud-svc", "abc", "risk scored")
            retry = Event(midnight, "WARN", "payments-svc", "abc", "retrying")
            other = Event(midnight, "INFO", "payments-svc", "def", "new payment")
            first_day = root / "payments-svc/2026-10-13_log.jsonl"
            next_day = root / "payments-svc/2026-10-14_log.jsonl"
            fraud_file = root / "fraud-svc/2026-10-14_log.jsonl"

            def read_between_batches():
                self.assertTrue(all((root / name).is_dir() for name in SERVICES))
                yield [request]
                self.assertEqual(json.loads(first_day.read_text()), event_record(request))
                self.assertFalse(next_day.exists())
                yield [score, retry]
                self.assertEqual(json.loads(fraud_file.read_text()), event_record(score))
                self.assertEqual(json.loads(next_day.read_text()), event_record(retry))
                yield [other]

            write_service_files(root, read_between_batches(), live=True)
            self.assertEqual([json.loads(line) for line in next_day.read_text().splitlines()],
                             [event_record(retry), event_record(other)])
            self.assertEqual(json.loads(first_day.read_text()), event_record(request))

    def test_invalid_service_or_trace_cannot_write_another_location(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "run"
            untouched = Path(tmp) / "previous.log"
            untouched.write_text("old evidence\n")
            for service, trace in [("unknown-svc", "abc"), ("payments-svc", "../previous"),
                                   ("payments-svc", str(untouched.with_suffix("")))]:
                with self.subTest(service=service, trace=trace):
                    event = Event(datetime(2026, 10, 13, tzinfo=IST), "INFO", service, trace, "request")
                    with self.assertRaises(ValueError):
                        write_service_files(root, [[event]])
                    self.assertEqual(untouched.read_text(), "old evidence\n")
                    self.assertFalse(root.exists())

    def test_interrupted_batch_is_unpublished_and_live_keeps_flushed_records(self):
        event = Event(datetime(2026, 10, 13, tzinfo=IST), "INFO", "api-gateway", "abc", "request")

        def interrupted():
            yield [event]
            raise OSError("reader interrupted")

        with TemporaryDirectory() as tmp:
            directory = Path(tmp) / "services"
            with self.assertRaises(OSError):
                write_service_files(directory, interrupted())
            self.assertFalse(directory.exists())
            with self.assertRaises(OSError):
                write_service_files(directory, interrupted(), live=True)
            self.assertEqual(json.loads((directory / "api-gateway/2026-10-13_log.jsonl").read_text()), event_record(event))
