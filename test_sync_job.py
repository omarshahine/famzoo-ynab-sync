import contextlib
import io
import os
import sys
import unittest
from tempfile import TemporaryDirectory
from unittest.mock import patch

import sync_job


class SyncJobTests(unittest.TestCase):
    def test_scheduled_timeout_streams_safe_progress_and_cleans_up_child_group(self):
        # Exercise cleanup of a descendant with its own process group.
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


    def test_error_logging_and_notifications_keep_only_safe_reasons(self):
        errors = (
            "Held 2 ambiguous settled purchases for review; Held 1 unverified transfer legs for review",
            "Invalid YNAB API token.",
            "Missing required environment variables: FAMZOO_PASSWORD, YNAB_API_TOKEN",
            "Cannot read sync state; restore a valid backup before syncing",
            "YNAB request timed out. The write outcome is unknown.",
            "YNAB did not acknowledge every submitted import ID. The write outcome is unknown.",
            "private-account synthetic-payee 23.45",
        )
        for error in errors:
            with self.subTest(error=error), contextlib.redirect_stdout(io.StringIO()) as log:
                command = [sys.executable, "-c", f"print('[ERROR] ' + {error!r}); raise SystemExit(1)"]
                code, results = sync_job.run_cli(command, {}, scheduled=True)
                with patch("sync_job.subprocess.run") as shortcut:
                    shortcut.return_value.stdout = "FamZoo Notification\n"
                    sync_job.notify(code, results)
                payload = shortcut.call_args.kwargs["input"]
                expected = "Error details withheld." if error.startswith("private") else error
                self.assertIn(expected, log.getvalue())
                self.assertIn(expected, payload)
                self.assertNotIn("synthetic-payee", log.getvalue() + payload)


class WrapperMainTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        cwd = os.getcwd()
        os.chdir(directory.name)
        self.addCleanup(os.chdir, cwd)
        output = contextlib.redirect_stdout(io.StringIO())
        self.output = output.__enter__()
        self.addCleanup(output.__exit__, None, None, None)
        for replacement in (patch.object(sync_job, "run_cli", return_value=(0, {})),
                            patch.object(sync_job, "notify"),
                            patch.object(sync_job.shutil, "which", return_value="/mock/with-secrets")):
            mock = replacement.start()
            self.addCleanup(replacement.stop)
            setattr(self, replacement.attribute, mock)
        environment = patch.dict(os.environ, {"PATH": "/mock", "YNAB_API_KEY": "test-key",
                                               "FAMZOO_PASSWORD": "test-password"}, clear=True)
        environment.start()
        self.addCleanup(environment.stop)

    def test_scheduled_uses_exact_helper_names_and_removes_inherited_values(self):
        os.environ["YNAB_API_TOKEN"] = "test-inherited-token"
        self.assertEqual(sync_job.main(["--scheduled", "sync"]), 0)
        command, env, scheduled = self.run_cli.call_args.args
        self.assertTrue(scheduled)
        self.assertEqual(command[:6], ["/mock/with-secrets", "FAMZOO_PASSWORD", "YNAB_API_KEY",
                                       "--", "/bin/bash", "-c"])
        self.assertIn('export YNAB_API_TOKEN="$YNAB_API_KEY"; unset YNAB_API_KEY;', command[6])
        self.assertEqual(command[-1], "sync")
        self.assertEqual(env, {"PATH": "/mock", "NO_COLOR": "1"})
        self.assertEqual(os.environ["YNAB_API_TOKEN"], "test-inherited-token")
        self.notify.assert_called_once_with(0, {})

    def test_legacy_key_maps_to_child_environment_without_helper(self):
        self.which.return_value = None
        self.assertEqual(sync_job.main(["--env-file=example", "sync"]), 0)
        command, env, scheduled = self.run_cli.call_args.args
        self.assertFalse(scheduled)
        self.assertEqual(command[0], sys.executable)
        self.assertEqual(env["YNAB_API_TOKEN"], "test-key")
        self.assertEqual(env["FAMZOO_PASSWORD"], "test-password")
        self.assertNotIn("YNAB_API_KEY", env)
        self.assertNotIn("YNAB_API_TOKEN", os.environ)
        self.assertEqual(os.environ["YNAB_API_KEY"], "test-key")

    def test_invalid_schedule_and_missing_helper_do_not_run_cli(self):
        self.which.return_value = None
        self.assertEqual(sync_job.main(["--scheduled", "skip"]), 2)
        self.assertEqual(sync_job.main(["--scheduled", "sync"]), 1)
        self.run_cli.assert_not_called()
        self.notify.assert_called_once_with(1, {"error": "with-secrets is unavailable."})

    def test_setup_start_and_cleanup_failures_notify_without_raw_details(self):
        self.assertEqual(sync_job.main(["--missing-venv"]), 1)
        self.notify.assert_called_with(1, {"error": "Virtual environment not found. Install the project dependencies."})
        with patch("sync_job.open", side_effect=OSError("private path")):
            self.assertEqual(sync_job.main(["--scheduled", "sync"]), 1)
        self.notify.assert_called_with(1, {"error": "Could not open the sync lock."})
        for failure in (OSError("private process"), sync_job.subprocess.TimeoutExpired(["private"], 1)):
            with self.subTest(failure=type(failure)):
                self.run_cli.side_effect = failure
                self.assertEqual(sync_job.main(["--scheduled", "sync"]), 1)
                self.notify.assert_called_with(1, {"error": "Could not start the command or finish process cleanup."})
        self.assertNotIn("private", self.output.getvalue())

    def test_lock_contention_exits_75_without_running_cli(self):
        with open(".famzoo-sync.lock", "a") as lock:
            sync_job.fcntl.flock(lock, sync_job.fcntl.LOCK_EX | sync_job.fcntl.LOCK_NB)
            self.assertEqual(sync_job.main(["--scheduled", "sync"]), 75)
        self.run_cli.assert_not_called()
        self.notify.assert_not_called()
        self.assertIn("Skipped", self.output.getvalue())

    def test_normal_and_signal_exit_codes_are_forwarded(self):
        for child, expected in [(0, 0), (4, 4), (124, 124), (-15, 143)]:
            with self.subTest(child=child):
                results = {"error": "Invalid YNAB API token."}
                self.run_cli.return_value = child, results
                self.assertEqual(sync_job.main(["--scheduled", "sync"]), expected)
                self.notify.assert_called_with(expected, results)
