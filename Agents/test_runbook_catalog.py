"""Runbook catalog publication tests."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from .runbook_catalog import publish_runbook


class RunbookCatalogTests(unittest.TestCase):
    def test_approved_procedure_is_appended_with_approval_metadata(self):
        original = [{"id": "RB-01", "title": "Existing", "risk": "low", "applies_to": ["payments-svc"]}]
        with TemporaryDirectory() as directory:
            path = Path(directory) / "runbooks.json"
            path.write_text(json.dumps(original), encoding="utf-8")

            item = publish_runbook(path, runbook_id="RB-NEW", title="Restore pool", procedure="Check capacity.\nRestore the prior setting.",
                                   services=["fraud-svc", "payments-svc"], principal_id="local-demo")

            saved = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(len(saved), 2)
            self.assertEqual(saved[0], original[0])
            self.assertEqual(saved[1], item)
            self.assertEqual(item["procedure"], "Check capacity.\nRestore the prior setting.")
            self.assertEqual(item["status"], "approved")
            self.assertEqual(item["approved_by"], "local-demo")
            self.assertEqual(item["applies_to"], ["fraud-svc", "payments-svc"])
            self.assertTrue(item["approved_at"])

    def test_retry_with_same_id_does_not_duplicate_or_replace_approval(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "runbooks.json"
            path.write_text("[]", encoding="utf-8")
            first = publish_runbook(path, runbook_id="RB-NEW", title="First", procedure="First procedure.",
                                    services=["payments-svc"], principal_id="local-demo")
            retried = publish_runbook(path, runbook_id="RB-NEW", title="Changed", procedure="Changed procedure.",
                                      services=["fraud-svc"], principal_id="different-principal")

            self.assertEqual(retried, first)
            self.assertEqual(len(json.loads(path.read_text(encoding="utf-8"))), 1)

    def test_concurrent_publications_do_not_lose_catalog_entries(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "runbooks.json"
            path.write_text("[]", encoding="utf-8")

            def publish(index):
                return publish_runbook(path, runbook_id=f"RB-{index:02d}", title=f"Runbook {index}", procedure="Procedure.",
                                       services=["payments-svc"], principal_id="local-demo")

            with ThreadPoolExecutor(max_workers=8) as pool:
                items = list(pool.map(publish, range(16)))

            self.assertEqual(len(items), 16)
            saved = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(len(saved), 16)
            self.assertEqual({item["id"] for item in saved}, {f"RB-{index:02d}" for index in range(16)})


if __name__ == "__main__":
    unittest.main()
