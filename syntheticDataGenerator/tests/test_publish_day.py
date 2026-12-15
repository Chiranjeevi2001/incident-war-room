"""Offline acceptance tests for the single-day PayLoom command."""
import base64
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta
import hashlib
from io import StringIO
import json
import os
import sys
import unittest
from unittest.mock import Mock, patch

from payloom.__main__ import main
from payloom.events import IST, SERVICES
from payloom.generator import iter_events
from payloom.json_logs import json_line
from tests.test_upload import DESTINATION_ENV, FakeStorage, ServiceError


class DailyPublishTests(unittest.TestCase):
    def setUp(self):
        self.env = {**DESTINATION_ENV, "PAYLOOM_TENANCY_OCID": "expected-tenancy"}
        self.storage = FakeStorage()
        self.sdk = Mock()
        self.sdk.config.from_file.return_value = {"tenancy": "expected-tenancy"}
        self.sdk.exceptions.ServiceError = ServiceError
        self.sdk.exceptions.ClientError = RuntimeError
        self.sdk.object_storage.ObjectStorageClient.return_value = self.storage

    def invoke(self, *args, env=None, offline=False):
        out, err = StringIO(), StringIO()
        with patch.dict(os.environ, self.env if env is None else env, clear=True), \
                patch.dict(sys.modules, {"oci": None if offline else self.sdk}), \
                patch.object(sys, "argv", ["payloom", "publish-day", *args]), \
                redirect_stdout(out), redirect_stderr(err):
            code = main()
        return code, out.getvalue(), err.getvalue()

    def test_daily_requires_matching_tenancy_before_creating_storage_client(self):
        code, _, _ = self.invoke("--date", "2026-12-14", env=DESTINATION_ENV)
        self.assertNotEqual(code, 0)
        self.sdk.config.from_file.assert_not_called()
        self.sdk.config.from_file.return_value = {"tenancy": "unrelated-tenancy"}
        code, _, _ = self.invoke("--date", "2026-12-14")
        self.assertNotEqual(code, 0)
        self.sdk.object_storage.ObjectStorageClient.assert_not_called()
        self.assertFalse(self.storage.storage)

    def small_cycle(self, start, count, seed, cycle):
        self.assertEqual((count, seed), (300_000, 42))
        return iter_events(start, 10_000, seed, cycle)

    def test_preview_selects_only_requested_day_of_reproducible_cycle(self):
        # Independently split the same batch by timestamp and service to verify
        # both the date selection and the exact bytes supplied to the SDK.
        epoch = datetime(2026, 12, 14, tzinfo=IST)
        for offset in (0, 1, 2):
            requested = (epoch + timedelta(days=offset)).date()
            first = epoch + timedelta(days=2 * (offset // 2))
            expected = {s: bytearray() for s in SERVICES}
            for row in iter_events(first, 10_000, 42, offset // 2):
                if row.timestamp.date() == requested:
                    expected[row.service].extend((json_line(row) + "\n").encode("utf-8"))
            with self.subTest(day=requested), patch("payloom.upload.iter_events", self.small_cycle):
                code, out, err = self.invoke("--date", str(requested), "--dry-run", env={}, offline=True)
                self.assertEqual(code, 0, err)
                receipt = json.loads(out)
                self.assertEqual((receipt["mode"], receipt["day"], receipt["objects"]),
                                 ("dry-run", str(requested), len(SERVICES)))
                parts = {p["key"]: p for p in receipt["partitions"]}
                for service, body in expected.items():
                    key = f"synthetic/payloom/{service}/{requested}_log.jsonl"
                    self.assertEqual(parts[key]["bytes"], len(body))
                    self.assertEqual(parts[key]["records"], body.count(b"\n"))
                    self.assertEqual(parts[key]["sha256_base64"],
                                     base64.b64encode(hashlib.sha256(body).digest()).decode("ascii"))
                self.assertEqual(receipt["records"], sum(p["records"] for p in parts.values()))

    def test_publish_day_matches_preview_and_handles_retries_and_conflicts(self):
        args = ("--date", "2026-12-15")
        with patch("payloom.upload.iter_events", self.small_cycle):
            code, out, err = self.invoke(*args, "--dry-run", env={}, offline=True)
            self.assertEqual(code, 0, err)
            preview = json.loads(out)
            code, out, err = self.invoke(*args)
            self.assertEqual(code, 0, err)
            first = json.loads(out)
            self.assertEqual(first["partitions"], preview["partitions"])
            self.assertEqual((first["created"], first["already_present"]), (8, 0))
            for p in first["partitions"]:
                digest = hashlib.sha256(self.storage.storage[p["key"]]).digest()
                self.assertEqual(base64.b64encode(digest).decode("ascii"), p["sha256_base64"])

            code, out, err = self.invoke(*args)
            self.assertEqual(code, 0, err)
            second = json.loads(out)
            self.assertEqual((second["created"], second["already_present"]), (0, 8))
            key = first["partitions"][0]["key"]
            self.storage.storage[key] = b"changed independently"
            before = dict(self.storage.storage)
            code, _, _ = self.invoke(*args)
            self.assertNotEqual(code, 0)
            self.assertEqual(self.storage.storage, before)
            self.assertEqual(len(self.storage.created), 8)
