import contextlib
import io
import os
import sys
import unittest
from unittest.mock import patch

import sync_job


class SyncJobTests(unittest.TestCase):
    def test_scheduled_timeout_streams_safe_progress_and_cleans_up_browser_group(self):
        # The grandchild uses a separate session, as the Playwright browser does.
        script = """
import subprocess, sys, time
subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
print("[INFO] Connecting to YNAB...", flush=True)
print("synthetic-secret", flush=True)
time.sleep(60)
"""
        output = io.StringIO()
        with contextlib.redirect_stdout(output), patch.object(sync_job, "KILL_GRACE_SECONDS", 0.05):
            code, results = sync_job.run_cli(
                [sys.executable, "-c", script], os.environ, scheduled=True, seconds=1
            )
        self.assertEqual((code, results), (124, {}))
        self.assertTrue(output.getvalue().startswith("Connecting to YNAB...\n"))
        self.assertIn("Exceeded the 1-second limit", output.getvalue())
        self.assertNotIn("synthetic-secret", output.getvalue())

    def test_timeout_notification_never_claims_success(self):
        with patch("sync_job.subprocess.run") as run:
            run.return_value.stdout = "FamZoo Notification\n"
            sync_job.notify(124, {"Created": "Created 1 new transactions in YNAB"})
        self.assertEqual(run.call_count, 2)
        self.assertIn("Timed out", run.call_args.kwargs["input"])
        self.assertNotIn("Created", run.call_args.kwargs["input"])
