import base64
from datetime import datetime
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, patch

from payloom.events import Event, IST, SERVICES
from payloom.json_logs import json_line
from payloom.upload import main, upload_run


DESTINATION_ENV = {
    "OCI_BUCKET_NAME": "fixture-bucket",
    "PAYLOOM_COMPARTMENT_OCID": "expected",
    "OCI_NAMESPACE": "fixture-namespace",
    "OCI_REGION": "fixture-region",
}


class ServiceError(Exception):
    def __init__(self, status):
        self.status = status


class FakeStorage:
    def __init__(self):
        self.bucket = SimpleNamespace(compartment_id="expected", public_access_type="NoPublicAccess")
        self.storage = {}
        self.created = []
        self.competing_write = None

    def get_bucket(self, namespace, bucket):
        return SimpleNamespace(data=self.bucket)

    def head_object(self, namespace, bucket, key):
        if key not in self.storage:
            raise ServiceError(404)
        body = self.storage[key]
        checksum = base64.b64encode(hashlib.sha256(body).digest()).decode("ascii")
        return SimpleNamespace(headers={"content-length": str(len(body)), "opc-content-sha256": checksum})

    def put_object(self, namespace, bucket, key, body, **args):
        assert args["if_none_match"] == "*"
        assert args["opc_checksum_algorithm"] == "SHA256"
        assert args["opc_content_sha256"] == base64.b64encode(hashlib.sha256(body).digest()).decode("ascii")
        assert args["content_length"] == len(body)
        if self.competing_write:
            self.storage[key] = self.competing_write(body)
        if key in self.storage:
            raise ServiceError(412)
        self.storage[key] = body
        self.created.append(key)


class UploadTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        for service in SERVICES:
            (self.root / service).mkdir()
            row = Event(datetime(2026, 10, 13, 12, tzinfo=IST), "INFO", service, "a1", "sample",
                        {"authorization": "fake credentials"})
            (self.root / service / "2026-10-13_log.jsonl").write_text(json_line(row) + "\n")
        self.storage = FakeStorage()

    def upload(self, run_id="demo"):
        return upload_run(self.storage, ServiceError, self.root, run_id, "ns", "logs", "expected")

    def test_allowlisted_files_conditional_upload_and_retry(self):
        (self.root/"answer_key.json").write_text("test ground truth")
        (self.root/"rogue-svc").mkdir()
        (self.root/"rogue-svc"/"2026-10-13_log.jsonl").write_text("unrelated file")
        result = self.upload()
        self.assertEqual(result["created"], 8)
        self.assertEqual(result["records"], 8)
        self.assertEqual(result["prefix"], "synthetic/payloom/demo/")
        self.assertEqual(set(self.storage.created),
                         {f"synthetic/payloom/demo/{s}/2026-10-13_log.jsonl" for s in SERVICES})
        self.assertTrue(all(b"fake credentials" not in body for body in self.storage.storage.values()))
        self.assertEqual(self.upload()["already_present"], 8)
        self.assertEqual(len(self.storage.created), 8)
        key=self.storage.created[-1]
        self.storage.storage[key] = b"different"
        with self.assertRaisesRegex(ValueError, "SHA-256 differs"):
            self.upload()
        self.assertEqual(self.storage.storage[key], b"different")

    def test_private_bucket_and_compartment(self):
        self.storage.bucket.public_access_type = "ObjectRead"
        with self.assertRaises(ValueError):
            self.upload()
        self.storage.bucket.public_access_type = "NoPublicAccess"
        self.storage.bucket.compartment_id = "elsewhere"
        with self.assertRaises(ValueError):
            self.upload()
        self.assertFalse(self.storage.storage)

    def test_validates_whole_run_before_creating_any_object(self):
        last = self.root / SERVICES[-1] / "2026-10-13_log.jsonl"
        row = json.loads(last.read_text())
        row["fields"]["authorization"] = "unredacted"
        last.write_text(json.dumps(row) + "\n")
        with self.assertRaisesRegex(ValueError, "unredacted"):
            self.upload()
        self.assertFalse(self.storage.storage)
        with self.assertRaisesRegex(ValueError, "Run ID"):
            self.upload("../other")
        last.unlink()
        with self.assertRaisesRegex(ValueError, "No daily JSONL"):
            self.upload()

    def test_racing_create_must_match_server_checksum(self):
        self.storage.competing_write = lambda body: body
        self.assertEqual(self.upload()["already_present"], 8)
        self.storage.storage.clear()
        self.storage.competing_write = lambda body: b"other"
        with self.assertRaisesRegex(ValueError, "SHA-256 differs"):
            self.upload()

    def test_existing_bytes_checked_if_sha256_header_is_missing(self):
        self.upload()
        head = self.storage.head_object

        def no_checksum(*args):
            result = head(*args)
            result.headers.pop("opc-content-sha256")
            result.headers["etag"] = "current"
            return result

        def get_object(namespace, bucket, key, if_match):
            self.assertEqual(if_match, "current")
            content = MagicMock()
            content.__enter__.return_value.iter_content.return_value = [self.storage.storage[key]]
            return SimpleNamespace(data=content)

        with patch.object(self.storage, "head_object", side_effect=no_checksum), patch.object(
                self.storage, "get_object", create=True, side_effect=get_object):
            self.assertEqual(self.upload()["already_present"], 8)

    def test_security_token_profile_and_custom_config(self):
        fake = Mock()
        fake.exceptions.ServiceError = ServiceError
        token_path = self.root / "synthetic-session"
        token_path.write_text("synthetic-session-for-mock")
        cfg = {"security_token_file":str(token_path), "key_file":str(self.root/"fixture-key")}
        fake.config.from_file.return_value = cfg
        fake.object_storage.ObjectStorageClient.return_value = self.storage
        with patch.dict("sys.modules", oci=fake), patch.dict("os.environ", DESTINATION_ENV, clear=True), patch("sys.stdout"):
            result = main([str(self.root), "--run-id", "demo", "--profile", "test-profile", "--auth", "security_token",
                           "--config-file", str(self.root/"config")])
        self.assertEqual(result, 0)
        fake.config.from_file.assert_called_once_with(str(self.root/"config"),"test-profile")
        fake.auth.signers.SecurityTokenSigner.assert_called_once_with("synthetic-session-for-mock",
                fake.signer.load_private_key_from_file.return_value)
        fake.object_storage.ObjectStorageClient.assert_called_once_with(cfg,
                signer=fake.auth.signers.SecurityTokenSigner.return_value)
