"""Verify cron argument forwarding, private receipts and publisher exit status offline."""
from pathlib import Path
import os
import subprocess
from tempfile import TemporaryDirectory
import unittest


COMPONENT = Path(__file__).resolve().parents[1]
WRAPPER = COMPONENT / "scripts" / "run-daily.sh"


class CronWrapperTests(unittest.TestCase):
    def test_wrapper_loads_config_and_records_each_attempt(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            interpreter = root / "test interpreter"
            interpreter.write_text(
                '#!/bin/sh\n'
                'printf "%s\\n" "$PWD" "$@"\n'
                'printf "simulated diagnostic\\n" >&2\n'
                'exit "$FIXTURE_EXIT"\n'
            )
            interpreter.chmod(0o700)
            env_file = root / "private.env"
            # The interpreter path contains a space and is supplied by the env file.
            env_file.write_text(
                'PAYLOOM_PYTHON="$TEST_ROOT/test interpreter"\n'
                'PAYLOOM_LOG_DIR="$TEST_ROOT/receipts"\n'
            )
            for status in (0, 17):
                env = {"HOME": directory, "PATH": os.defpath, "TEST_ROOT": directory,
                       "PAYLOOM_ENV_FILE": str(env_file), "FIXTURE_EXIT": str(status)}
                run = subprocess.run([str(WRAPPER), "--date", "2026-12-15", "--dry-run"],
                                     cwd=root, env=env, capture_output=True, text=True)
                self.assertEqual(status, run.returncode, run.stderr)
                self.assertIn(f"{COMPONENT}\n-m\npayloom\npublish-day\n--date\n2026-12-15\n--dry-run", run.stdout)
                self.assertIn("simulated diagnostic", run.stdout)
                self.assertIn(f"publish-day exited {status}", run.stdout)
            receipts = list((root / "receipts").glob("*.log"))
            text = "".join(receipt.read_text() for receipt in receipts)
            self.assertEqual(2, text.count("publish-day started"))
            self.assertTrue(all(p.stat().st_mode & 0o077 == 0 for p in receipts))
