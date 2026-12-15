from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from payloom.events import SERVICES
from tests.test_upload import DESTINATION_ENV, FakeStorage, ServiceError


class PublishCommandTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        previous = Path.cwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, previous)
        self.storage = FakeStorage()
        env = patch.dict(os.environ, DESTINATION_ENV, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.sdk = Mock()
        self.sdk.config.from_file.return_value = {}
        self.sdk.exceptions.ServiceError = ServiceError
        self.sdk.exceptions.ClientError = RuntimeError
        self.sdk.object_storage.ObjectStorageClient.return_value = self.storage

    def invoke(self, *args):
        from payloom.__main__ import main

        out, err = StringIO(), StringIO()
        with patch.dict(sys.modules, {"oci": self.sdk}), patch.object(sys, "argv", ["payloom", *args]), \
                redirect_stdout(out), redirect_stderr(err):
            code = main()
        return code, out.getvalue(), err.getvalue()

    def publish(self, *extra):
        return self.invoke("publish", "--run-id", "demo", "--lines", "10000", *extra)

    def test_destinations_are_required_before_sdk_initialization_in_both_cloud_commands(self):
        from payloom.upload import main as upload_main

        for key in DESTINATION_ENV:
            for value in (None, "  "):
                with self.subTest(key=key, value=value), patch.dict(os.environ):
                    if value is None:
                        del os.environ[key]
                    else:
                        os.environ[key] = value
                    status, _, err = self.publish()
                    self.assertEqual(status, 1)
                    self.assertIn(key, err)
                    out = StringIO()
                    with patch.dict(sys.modules, {"oci": None}), redirect_stderr(out):
                        self.assertEqual(upload_main([str(self.root)]), 1)
                    self.assertIn(key, out.getvalue())
                    for configured in DESTINATION_ENV.values():
                        self.assertNotIn(configured, err + out.getvalue())
        self.sdk.config.from_file.assert_not_called()
        self.sdk.object_storage.ObjectStorageClient.assert_not_called()
        self.assertFalse(self.storage.created)

    def test_cloud_destinations_cannot_be_overridden_on_the_cli(self):
        from payloom.upload import main as upload_main
        from payloom.__main__ import main

        for flag in ("--bucket", "--compartment-id", "--namespace", "--region"):
            for command, argv in [(main, ["payloom", "publish"]), (upload_main, ["upload", str(self.root)])]:
                error = StringIO()
                with self.subTest(flag=flag, command=command), redirect_stderr(error), \
                        patch.object(sys, "argv", [*argv, flag, "should-stay-private"]), \
                        self.assertRaises(SystemExit) as ex:
                    command()
                self.assertEqual(ex.exception.code, 2)
                self.assertNotIn("should-stay-private", error.getvalue())

    def test_local_stream_needs_no_oci_environment(self):
        with patch.dict(os.environ, {}, clear=True):
            status, out, err = self.invoke("stream", "--lines", "10000", "--max-events", "1")
        self.assertEqual(status, 0, err)
        self.assertEqual(len(out.splitlines()), 1)
        self.assertIn("trace_id", json.loads(out))
        self.sdk.object_storage.ObjectStorageClient.assert_not_called()

    def test_direct_objects_match_local_generator_and_contain_only_redacted_jsonl(self):
        # Local generation must not be a hidden intermediate step. The fake OCI
        # client needs no config files, so any attempt to create output is a failure.
        with patch.object(self.storage, "get_bucket", wraps=self.storage.get_bucket) as bucket, \
                patch("payloom.__main__.write_service_files", side_effect=AssertionError("local output")), \
                patch("tempfile.mkstemp", side_effect=AssertionError("temporary file")), \
                patch("tempfile.mkdtemp", side_effect=AssertionError("temporary directory")):
            status, out, err = self.publish()
        self.assertEqual(status, 0, err)
        self.assertEqual(list(self.root.iterdir()), [])
        bucket.assert_called_once_with(DESTINATION_ENV["OCI_NAMESPACE"], DESTINATION_ENV["OCI_BUCKET_NAME"])
        self.assertEqual(self.sdk.config.from_file.return_value["region"], DESTINATION_ENV["OCI_REGION"])
        report = json.loads(out)
        self.assertEqual(report["records"], 10000)
        self.assertEqual(report["created"], 16)
        days = ["2026-10-13", "2026-10-14"]
        expected_keys = {f"synthetic/payloom/demo/{service}/{day}_log.jsonl"
                         for service in SERVICES for day in days}
        self.assertEqual(set(self.storage.storage), expected_keys)

        status, _, err = self.invoke("generate", "--run-id", "demo", "--lines", "10000")
        self.assertEqual(status, 0, err)
        total = 0
        fixture = None
        for key, content in self.storage.storage.items():
            self.assertEqual(content, (self.root / key).read_bytes(), key)
            self.assertTrue(content.endswith(b"\n"))
            for marker in (b"sk_live_", b"Bearer eyJ", b"demo-customer@example.invalid", b"6505550142"):
                self.assertNotIn(marker, content)
            for line in content.splitlines():
                row = json.loads(line)
                total += 1
                self.assertEqual(key, f"synthetic/payloom/demo/{row['service']}/{row['timestamp'][:10]}_log.jsonl")
                if row["fields"].get("event") == "auth_test_context":
                    fixture = row
        self.assertEqual(total, 10000)
        self.assertIsNotNone(fixture)
        for field in ("api_key", "authorization", "email", "phone"):
            self.assertEqual(fixture["fields"][field], "[REDACTED]")

    def test_retry_after_partial_failure_preserves_existing_objects(self):
        put = self.storage.put_object

        def interrupt(*args, **kwargs):
            if len(self.storage.created) == 3:
                error = ServiceError(503)
                error.code = "FixtureUnavailable"
                raise error
            return put(*args, **kwargs)

        with patch.object(self.storage, "put_object", side_effect=interrupt):
            status, _, _ = self.publish()
        self.assertNotEqual(status, 0)
        first = dict(self.storage.storage)
        self.assertEqual(len(first), 3)
        self.assertEqual(list(self.root.iterdir()), [])
        status, out, err = self.publish()
        self.assertEqual(status, 0, err)
        report = json.loads(out)
        self.assertEqual((report["created"], report["already_present"]), (13, 3))
        self.assertEqual(len(self.storage.created), len(set(self.storage.created)))
        for key, body in first.items():
            self.assertEqual(self.storage.storage[key], body)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_existing_run_with_different_seed_fails_without_replacing_objects(self):
        self.assertEqual(self.publish()[0], 0)
        before = dict(self.storage.storage)
        status, _, err = self.publish("--seed", "99")
        self.assertNotEqual(status, 0)
        self.assertIn("differs", err)
        self.assertEqual(self.storage.storage, before)
        self.assertEqual(len(self.storage.created), 16)

    def test_compartment_mismatch_rejected_before_remote_writes(self):
        self.storage.bucket.compartment_id = "another"
        with patch.object(self.storage, "put_object", wraps=self.storage.put_object) as put:
            status, _, err = self.publish()
        self.assertNotEqual(status, 0)
        self.assertIn("compartment", err.lower())
        put.assert_not_called()
        self.assertEqual(self.storage.storage, {})
        self.assertEqual(list(self.root.iterdir()), [])
