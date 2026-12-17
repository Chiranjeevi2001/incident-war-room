import json
import os
from datetime import datetime, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from API.daily_upload_receipt import scheduled_upload
from API.proactive import router


class DailyUploadTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.env = patch.dict(os.environ, PAYLOOM_UPLOAD_RECEIPT_DIR=directory.name)
        self.env.start()
        self.addCleanup(self.env.stop)
        app = FastAPI()
        app.include_router(router)
        self.client = TestClient(app)
        self.addCleanup(self.client.close)
        self.api = "/api/v1/proactive/daily-upload"
        self.day = "2026-12-17"
        self.now = datetime.fromisoformat(self.day + "T12:00:00+05:30")

    def emit(self, time, event, day=None, mode="publish", exec_day=None, **more):
        exec_day = exec_day or self.day
        with (self.directory / (exec_day + ".jsonl")).open("a") as out:
            out.write(json.dumps(dict(at=exec_day + "T" + time + "+05:30",
                                      event=event, day=day or exec_day, mode=mode, **more)) + "\n")

    def history(self, **params):
        response = self.client.get(self.api + "/history", params=params)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["cache-control"], "no-store")
        return response.json()

    def test_failed_scheduled_upload_is_distinct_from_manual_retry_dry_run_and_backfill(self):
        self.emit("09:00:01", "start", mode="dry-run")
        self.emit("09:00:02", "complete", mode="dry-run")
        self.emit("09:00:03", "start", day="2026-12-15")
        self.emit("09:00:04", "complete", day="2026-12-15")
        self.emit("09:00:23", "start")
        self.emit("09:00:43", "failed", http_status=401, code="NotAuthenticated", error="private-detail")
        self.emit("09:00:49", "start")
        self.emit("09:00:58", "complete", objects=8, records=0)
        scheduled = scheduled_upload(self.now)
        self.assertEqual(scheduled["status"], "failed")
        self.assertEqual(scheduled["error"], "OCI authentication failed (401 NotAuthenticated)")
        self.assertIsNone(scheduled["objects"])
        rows = self.history()["runs"]
        self.assertEqual([r["scheduled"] for r in rows], [False, True, False])
        self.assertEqual([r["day"] for r in rows], [self.day, self.day, "2026-12-15"])
        self.assertNotIn("private-detail", str(rows))

    def test_receipt_times_and_counts_and_utc_to_ist_midnight(self):
        self.emit("09:00:00", "start")
        self.emit("09:01:02", "complete", objects=8, records=10000)
        # The API supplies the current IST date with exactly the receipt's values.
        with patch("API.daily_upload_receipt.datetime", wraps=datetime) as clock:
            clock.now.return_value = self.now
            result = self.client.get(self.api)
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.headers["cache-control"], "no-store")
        self.assertEqual(result.json(), dict(status="succeeded", day=self.day, objects=8, records=10000,
                        started_at="2026-12-17T09:00:00+05:30", finished_at="2026-12-17T09:01:02+05:30", error=None))
        midnight = datetime(2026, 12, 17, 18, 31, tzinfo=timezone.utc)
        self.assertEqual(scheduled_upload(midnight)["day"], "2026-12-18")
        self.assertEqual(scheduled_upload(midnight)["status"], "scheduled")

    def test_missing_unconfigured_and_unreadable(self):
        self.assertEqual(scheduled_upload(self.now)["status"], "missing")
        self.assertEqual(self.history(), dict(available=True, runs=[], next_cursor=None))
        with patch.dict(os.environ, PAYLOOM_UPLOAD_RECEIPT_DIR=""):
            self.assertEqual(scheduled_upload(self.now)["status"], "unavailable")
            self.assertFalse(self.history()["available"])
        (self.directory / (self.day + ".jsonl")).write_text("unreadable\n")
        self.assertEqual(scheduled_upload(self.now)["status"], "unavailable")
        self.assertFalse(self.history()["available"])

    def test_incomplete_ignores_partial_last_record_and_cross_attempt_terminals(self):
        self.emit("09:00:12", "start")
        self.emit("09:05:00", "start", mode="dry-run")
        self.emit("09:05:09", "complete", mode="dry-run")
        self.emit("09:06:12", "complete", day="2026-12-15")
        with (self.directory / (self.day + ".jsonl")).open("a") as out:
            out.write('{"event":')
        self.assertEqual(scheduled_upload(self.now)["status"], "incomplete")
        self.assertIsNone(scheduled_upload(self.now)["finished_at"])

    def test_overlapping_same_target_attempts_remain_ambiguous_until_drained(self):
        self.emit("09:00:01", "start")
        self.emit("09:00:10", "start")
        self.emit("09:00:12", "start", day="2026-12-15")
        self.emit("09:00:15", "start", mode="dry-run")
        self.emit("09:00:19", "complete", mode="dry-run")
        self.emit("09:00:20", "failed", http_status=401)
        self.emit("09:00:30", "complete", day="2026-12-15", objects=8, records=99)
        self.emit("09:00:40", "complete", objects=8, records=111)
        self.emit("09:00:45", "start")
        self.emit("09:00:59", "complete", objects=8, records=222)
        scheduled = scheduled_upload(self.now)
        self.assertEqual(scheduled["status"], "incomplete")
        self.assertIsNone(scheduled["finished_at"])
        resolved, backfill, earlier, first = self.history()["runs"]
        self.assertEqual((resolved["status"], resolved["records"]), ("succeeded", 222))
        self.assertEqual((backfill["status"], backfill["records"]), ("succeeded", 99))
        for unconfirmed in (earlier, first):
            self.assertEqual(unconfirmed["status"], "incomplete")
            self.assertIsNone(unconfirmed["finished_at"])
            self.assertIsNone(unconfirmed["error"])

    def test_history_pages_across_files_stably_with_new_receipts(self):
        for day in ("2026-12-14", "2026-12-15", self.day):
            self.emit("09:00:01", "start", exec_day=day)
            self.emit("09:01:20", "complete", exec_day=day, records=54, objects=8)
        first = self.history(limit=1)
        self.emit("12:01:11", "start")
        self.emit("12:02:11", "failed", http_status=503, code="secret-note", error="sensitive")
        more = self.history(limit=2, cursor=first["next_cursor"])
        self.assertEqual([r["day"] for r in more["runs"]], ["2026-12-15", "2026-12-14"])
        self.assertIsNone(more["next_cursor"])
        all_rows = self.history()["runs"]
        self.assertEqual(all_rows[0]["error"], "OCI returned HTTP 503")
        self.assertEqual(len({r["id"] for r in all_rows}), 4)
        self.assertNotIn("secret-note", str(all_rows))
        for cursor in ("../foo", "2026-12-17:77", "2026-99-12:34"):
            response = self.client.get(self.api + "/history", params={"cursor": cursor})
            self.assertEqual(response.status_code, 422)

    def test_history_rejects_symlinks_and_noncanonical_names(self):
        (self.directory / "secret").write_text("private-note")
        (self.directory / "test.jsonl").write_text("private-note")
        self.assertEqual(self.history()["runs"], [])
        (self.directory / (self.day + ".jsonl")).symlink_to(self.directory / "secret")
        self.assertFalse(self.history()["available"])
        self.assertEqual(scheduled_upload(self.now)["status"], "unavailable")


if __name__ == "__main__":
    unittest.main()
