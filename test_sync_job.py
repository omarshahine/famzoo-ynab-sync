import contextlib
import io
import json
import os
import pty
import select
import subprocess
import sys
import stat
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import sync_job
import sync_receipt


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

    def test_error_logging_keeps_only_safe_reasons(self):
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
                self.assertEqual((code, results), (1, {}))
                expected = "Error details withheld." if error.startswith("private") else error
                self.assertIn(expected, log.getvalue())
                self.assertNotIn("synthetic-payee", log.getvalue())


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
        self.state = Path(directory.name) / "local-state"
        for replacement in (patch.object(sync_job, "run_cli", return_value=(0, {})),
                            patch.object(sync_receipt, "state_directory", return_value=self.state),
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
        self.assertEqual(self.receipt()["trigger"], "scheduled")
        self.assertEqual(self.receipt()["status"], "success")

    def test_unattended_commands_fail_before_running_a_confirmation(self):
        with patch.object(sys.stdin, "isatty", return_value=False):
            self.assertEqual(sync_job.main(["reset"]), 2)
            self.assertEqual(sync_job.main(["skip"]), 2)
        self.run_cli.assert_not_called()
        self.assertIn("requires an interactive terminal", self.output.getvalue())
        self.assertFalse(self.state.exists())
        self.assertEqual(sync_job.main(["reset", "--yes"]), 0)
        self.run_cli.assert_called_once()

    def test_bind_destination_uses_the_exact_scoped_helper(self):
        os.environ.pop("YNAB_API_KEY")
        os.environ.pop("FAMZOO_PASSWORD")
        self.assertEqual(sync_job.main(["bind-destination", "--budget-id", "dummy", "--account-id", "dummy"]), 0)
        command, env, scheduled = self.run_cli.call_args.args
        self.assertFalse(scheduled)
        self.assertEqual(command[:4], ["/mock/with-secrets", "FAMZOO_PASSWORD", "YNAB_API_KEY", "--"])
        self.assertEqual(env, {"PATH": "/mock", "NO_COLOR": "1"})
        self.assertFalse(self.state.exists())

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
        self.assertEqual(self.receipt()["error_code"], "missing_secrets_helper")

    def receipt(self, name="last-run.json"):
        return json.loads((self.state / name).read_text())

    def test_setup_start_and_cleanup_failures_record_codes_without_raw_details(self):
        self.assertEqual(sync_job.main(["--missing-venv", "--scheduled", "sync"]), 1)
        self.assertEqual(self.receipt()["error_code"], "missing_venv")
        with patch("sync_job.open", side_effect=OSError("private path")):
            self.assertEqual(sync_job.main(["--scheduled", "sync"]), 1)
        self.assertEqual(self.receipt()["error_code"], "lock_setup")
        for failure in (OSError("private process"), sync_job.subprocess.TimeoutExpired(["private"], 1)):
            with self.subTest(failure=type(failure)):
                self.run_cli.side_effect = failure
                self.assertEqual(sync_job.main(["--scheduled", "sync"]), 1)
                self.assertEqual(self.receipt()["error_code"], "process_failure")
        self.assertNotIn("private", self.output.getvalue())
        self.assertNotIn("private", (self.state / "last-run.json").read_text())

    def test_lock_contention_has_own_marker_and_preserves_real_result(self):
        self.assertEqual(sync_job.main(["--scheduled", "sync"]), 0)
        original = (self.state / "last-run.json").read_bytes()
        for lock_path in (Path(".famzoo-sync.lock"), self.state / "receipt.lock"):
            with self.subTest(lock=lock_path.name), lock_path.open("a") as lock:
                sync_job.fcntl.flock(lock, sync_job.fcntl.LOCK_EX | sync_job.fcntl.LOCK_NB)
                self.assertEqual(sync_job.main(["--scheduled", "sync"]), 75)
                self.assertEqual(self.receipt("last-skip.json")["status"], "skipped")
                self.assertEqual(self.receipt("last-skip.json")["error_code"], "lock_held")
                self.assertEqual((self.state / "last-run.json").read_bytes(), original)
        self.run_cli.assert_called_once()
        self.assertIn("Skipped", self.output.getvalue())
        snapshot = sync_receipt.status_snapshot()
        self.assertEqual(snapshot["run"]["status"], "success")
        self.assertEqual(snapshot["skip"]["status"], "skipped")

    def test_terminal_statuses_and_exit_codes(self):
        for child, expected, status, error in (
            (0, 0, "success", None), (4, 4, "failure", "command_failed"),
            (124, 124, "timeout", "watchdog_timeout"), (-15, 143, "interrupted", "interrupted"),
            (130, 130, "interrupted", "interrupted"),
        ):
            with self.subTest(child=child):
                self.run_cli.return_value = child, {"created": 3, "linked": 0, "duplicates": 9999999,
                                                   "payee": "synthetic-private", "error": "raw details"}
                self.assertEqual(sync_job.main(["--scheduled", "sync"]), expected)
                receipt = self.receipt()
                self.assertEqual((receipt["status"], receipt["exit_code"], receipt["error_code"]),
                                 (status, expected, error))
                self.assertEqual(receipt["counts"], {"created": 3, "linked": 0} if child == 0 else {})
                self.assertLessEqual(datetime.fromisoformat(receipt["started_at"]),
                                     datetime.fromisoformat(receipt["finished_at"]))
                self.assertNotIn("synthetic-private", json.dumps(receipt))
        self.assertEqual(stat.S_IMODE(self.state.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((self.state / "last-run.json").stat().st_mode), 0o600)

    def test_dry_run_help_and_other_commands_leave_receipts_untouched(self):
        self.assertEqual(sync_job.main(["sync"]), 0)
        original = (self.state / "last-run.json").read_bytes()
        for args in (["sync", "--dry-run"], ["--env-file", "dummy", "sync", "--dry-run"],
                     ["status"], ["sync", "--help"], ["test-famzoo"]):
            with self.subTest(args=args):
                self.run_cli.return_value = 1, {}
                self.assertEqual(sync_job.main(args), 1)
                self.assertEqual((self.state / "last-run.json").read_bytes(), original)
        self.assertFalse((self.state / "last-skip.json").exists())

    def test_abrupt_stop_leaves_running_receipt_that_ages_to_stale(self):
        self.run_cli.side_effect = SystemExit(137)
        with self.assertRaises(SystemExit):
            sync_job.main(["--scheduled", "sync"])
        original = (self.state / "last-run.json").read_bytes()
        receipt = self.receipt()
        started = datetime.fromisoformat(receipt["started_at"])
        self.assertIsNone(receipt["finished_at"])
        self.assertEqual(sync_receipt.completion_status(receipt, started), "running")
        self.assertEqual(sync_receipt.completion_status(receipt, started + timedelta(minutes=6)),
                         "stale_or_interrupted")
        self.assertEqual(sync_receipt.status_snapshot(started + timedelta(minutes=6))["run"]["status"],
                         "stale_or_interrupted")
        self.assertEqual((self.state / "last-run.json").read_bytes(), original)

    def test_status_read_is_side_effect_free_when_receipts_are_missing(self):
        self.assertEqual(sync_receipt.status_snapshot(), {
            "run": {"status": "missing", "receipt": None},
            "skip": {"status": "missing", "receipt": None},
        })
        self.assertFalse(self.state.exists())
        self.run_cli.assert_not_called()

    def test_status_reader_excludes_unknown_fields_and_handles_bad_receipts(self):
        self.assertEqual(sync_job.main(["--scheduled", "sync"]), 0)
        path = self.state / "last-run.json"
        receipt = self.receipt()
        receipt["unknown"] = "synthetic-private"
        receipt["counts"]["synthetic-private"] = 3
        path.write_text(json.dumps(receipt))
        self.assertNotIn("synthetic-private", json.dumps(sync_receipt.status_snapshot()))
        path.write_text("malformed")
        self.assertEqual(sync_receipt.status_snapshot()["run"], {"status": "unreadable", "receipt": None})

    def test_atomic_replacement_failure_keeps_previous_result(self):
        self.assertEqual(sync_job.main(["--scheduled", "sync"]), 0)
        original = (self.state / "last-run.json").read_bytes()
        with patch.object(sync_receipt.os, "replace", side_effect=OSError("synthetic error")):
            self.assertEqual(sync_job.main(["--scheduled", "sync"]), 1)
        self.assertEqual((self.state / "last-run.json").read_bytes(), original)
        self.assertEqual({path.name for path in self.state.iterdir()}, {"last-run.json", "receipt.lock"})
        self.run_cli.assert_called_once()


class TerminalConfirmationTests(unittest.TestCase):
    def test_real_click_prompts_are_visible_before_input_and_require_confirmation(self):
        script = """
import sys
import subprocess
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch
import main
import sync_job
from famzoo import FamZooTransaction
from tracker import TransactionTracker

if sys.argv[1] == "child":
    tx = FamZooTransaction(datetime(2026, 6, 1), "SYNTHETIC", -2, "", "synthetic-id")
    config = SimpleNamespace(famzoo_account_names=["example"], ynab_budget_id="test", ynab_account_id="test")
    if sys.argv[2] == "skip":
        # The synthetic child keeps bookkeeping in memory until a skip is confirmed.
        tracker = TransactionTracker()
        tracker.state.imported_settle_keys = []
        with patch("main.TransactionTracker", return_value=tracker), patch("main.Config.from_env", return_value=config), \
             patch("main.fetch_transactions", return_value=([tx], [])):
            main.cli(["skip"])
    main.cli(["reset"])

real_run = subprocess.run
def run_child(command, **kwargs):
    return real_run([sys.executable, "-c", sys.argv[2], "child", sys.argv[1]], **kwargs)
with patch("sync_job.subprocess.run", side_effect=run_child), patch("sync_job.shutil.which", return_value=None), \
     patch("sync_job.run_cli", side_effect=AssertionError("confirmation must inherit terminal")):
    sys.exit(sync_job.main([sys.argv[1]]))
"""
        root = str(Path(__file__).resolve().parent)
        for command, prompt, answer in (
            ("reset", b"Are you sure you want to reset the sync state?", b"n"),
            ("reset", b"Are you sure you want to reset the sync state?", b"y"),
            ("skip", b"Mark these 1 transactions as imported", b"n"),
            ("skip", b"Mark these 1 transactions as imported", b"y"),
        ):
            with self.subTest(command=command, answer=answer), TemporaryDirectory() as directory:
                master, slave = pty.openpty()
                try:
                    with subprocess.Popen([sys.executable, "-c", script, command, script], cwd=directory,
                                          env={"PYTHONPATH": root}, stdin=slave, stdout=slave, stderr=slave) as child:
                        try:
                            output = b""
                            until = time.monotonic() + 5
                            while b"[y/N]" not in output and child.poll() is None:
                                if not select.select([master], [], [], max(0, until - time.monotonic()))[0]:
                                    self.fail(output.decode(errors="replace"))
                                output += os.read(master, 4096)
                            self.assertIn(prompt, output)
                            self.assertIn(b"[y/N]", output)
                            self.assertFalse((Path(directory) / ".famzoo_sync_state.json").exists())
                            os.write(master, answer + b"\n")
                            expected = 1 if command == "reset" and answer == b"n" else 0
                            self.assertEqual(child.wait(timeout=5), expected)
                        finally:
                            if child.poll() is None:
                                child.kill()
                finally:
                    os.close(master)
                    os.close(slave)
                self.assertEqual((Path(directory) / ".famzoo_sync_state.json").exists(), answer == b"y")
