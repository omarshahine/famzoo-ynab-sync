"""Bounded macOS wrapper for the FamZoo CLI and its optional notification."""

import fcntl
import os
import re
import selectors
import shutil
import signal
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

SYNC_SECONDS = 300
KILL_GRACE_SECONDS = 3
SHORTCUT_SECONDS = 5
SHORTCUT = "FamZoo Notification"
NETWORK_COMMANDS = {"sync", "status", "list-budgets", "list-accounts", "skip", "test-famzoo"}
CONFIG_NAMES = (
    r"FAMZOO_(?:FAMILY_NAME|MEMBER_NAME|PASSWORD|ACCOUNT_NAME)|"
    r"YNAB_(?:API_TOKEN|BUDGET_ID|ACCOUNT_ID)"
)
SAFE_ERRORS = re.compile(
    rf"Missing required environment variables: (?:{CONFIG_NAMES})(?:, (?:{CONFIG_NAMES}))*|"
    r"Held \d+ (?:ambiguous settled purchases for review|unverified transfer legs for review|"
    r"purchases with unverified legacy card identity)"
    r"(?:; Held \d+ (?:unverified transfer legs for review|purchases with unverified legacy card identity))*|"
    r"Sync state is bound to a different YNAB destination|"
    r"(?:Cannot read|Invalid) sync state; restore a valid backup before syncing|"
    r"Invalid YNAB API token\.|YNAB budget or account not found\.|"
    r"Failed to connect to YNAB\. Check your API token and budget ID\.|"
    r"YNAB did not acknowledge every submitted import ID\. The write outcome is unknown\.|"
    r"Multiple transactions share a YNAB import ID\. Review them before syncing\."
)
SAFE_PROGRESS = re.compile(
    r"Loading configuration\.\.\.|Connecting to FamZoo \(\d+ account\(s\)\)\.\.\.|"
    r"Signing in to FamZoo\.\.\.|Downloading FamZoo export \d+ of \d+\.\.\.|"
    r"FamZoo (?:sign-in page|sign-in|transactions page|filtered transactions page|spreadsheet download) "
    r"(?:timed out|request failed|failed \(HTTP \d+\))\.|"
    r"FamZoo sign-in (?:page is missing its session field|returned an unexpected response|did not return a valid session URL)\.|"
    r"No FamZoo account is configured\.|FamZoo refused sign-in\.|A configured FamZoo account matched \d+ accounts \(expected one\)\.|"
    r"FamZoo did not confirm (?:the requested account|both requested dates)\.|"
    r"FamZoo start date is after the end date\.|"
    r"FamZoo did not confirm the requested export row limit\.|"
    r"FamZoo export request limit reached before the full history was verified\.|"
    r"A single FamZoo export day reached the row limit\.|"
    r"FamZoo export \d+ returned \d+ transactions\.|Recognized \d+ previously imported settled charges\.|"
    r"FamZoo (?:sign-in page|transactions page|filtered transactions page|spreadsheet download) did not return (?:HTML|CSV)\.|"
    r"FamZoo transactions page is missing its (?:spreadsheet download|account selector)\.|"
    r"Invalid FamZoo CSV (?:row|near row) \d+|"
    r"FamZoo CSV (?:is not valid UTF-8|is missing required transaction columns|repeats a column|"
    r"includes a transaction outside the confirmed dates)\.|"
    r"YNAB (?:request timed out|connection failed|request failed \(HTTP \d+\)|returned an invalid response)"
    r"\.(?: The write outcome is unknown\.)?|"
    r"Found \d+ (?:new )?transactions(?: in FamZoo| to sync)|"
    r"Connecting to YNAB\.\.\.|Successfully connected to YNAB!|Syncing transactions to YNAB\.\.\.|"
    r"Created \d+ new transactions in YNAB|Linked \d+ transfers already imported by the bank feed|"
    r"Skipped \d+ duplicate transactions|No new transactions to sync\.|No transactions found in FamZoo\."
)


def stop_tree(process):
    # Include any subprocesses that started a separate process group.
    groups = {process.pid: [process.pid]}
    try:
        snapshot = subprocess.check_output(
            ["/bin/ps", "-ax", "-o", "pid=,ppid=,pgid="], text=True, timeout=2
        )
    except (OSError, subprocess.SubprocessError):
        snapshot = ""
        print("WARNING: Could not inspect separate child process groups.", flush=True)
    children = {}
    for line in snapshot.splitlines():
        pid, parent, group = map(int, line.split())
        children.setdefault(parent, []).append((pid, group))

    descendants = children.get(process.pid, []).copy()
    for pid, group in descendants:
        descendants.extend(children.get(pid, []))
        if pid == group:
            groups[group] = []
    for pid, group in descendants:
        if group in groups:
            groups[group].append(pid)

    for sig in (signal.SIGTERM, signal.SIGKILL):
        for group, members in groups.items():
            try:
                os.killpg(group, sig)
            except ProcessLookupError:
                pass
            except PermissionError:
                # macOS can return EPERM for a group with only unreaped zombies.
                for pid in members:
                    try:
                        os.kill(pid, sig)
                    except ProcessLookupError:
                        pass
        if sig == signal.SIGTERM:
            time.sleep(KILL_GRACE_SECONDS)
            process.poll()
    process.wait(timeout=2)


def run_cli(command, env, scheduled, seconds=SYNC_SECONDS):
    results = {}
    deadline = time.monotonic() + seconds
    process = subprocess.Popen(command, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               start_new_session=True)
    with process.stdout, selectors.DefaultSelector() as selector:
        selector.register(process.stdout, selectors.EVENT_READ)
        pending = b""
        truncated = False
        try:
            while time.monotonic() < deadline:
                if not selector.select(max(0, deadline - time.monotonic())):
                    break
                chunk = os.read(process.stdout.fileno(), 4096)
                lines = (pending + chunk).split(b"\n")
                pending = lines.pop()
                if not chunk and pending:
                    lines.append(pending)
                for raw in lines:
                    line = raw.decode(errors="replace")
                    if not scheduled:
                        print(line, flush=True)
                    message = re.sub(r"^\[[A-Z]+\] ", "", line)
                    safe = not truncated and (SAFE_PROGRESS.fullmatch(message) or SAFE_ERRORS.fullmatch(message))
                    if line.startswith("[ERROR] "):
                        reason = message if safe else "Error details withheld."
                        if safe or "error" not in results:
                            results["error"] = reason
                        if scheduled:
                            print(reason, flush=True)
                    elif safe:
                        if scheduled:
                            print(message, flush=True)
                        for prefix in ("Created", "Linked", "Skipped", "No new", "No transactions"):
                            if message.startswith(prefix):
                                results[prefix] = message
                    truncated = False
                if len(pending) > 65536:
                    pending = b""
                    truncated = True
                if not chunk:
                    try:
                        return process.wait(timeout=max(0, deadline - time.monotonic())), results
                    except subprocess.TimeoutExpired:
                        break

        except KeyboardInterrupt:
            stop_tree(process)
            return 130, {}

        print(f"FamZoo Sync Error: Exceeded the {seconds}-second limit. "
              "Check the last completed stage and reconcile any YNAB writes before retrying.", flush=True)
        stop_tree(process)
        return 124, {}


def notify(code, results):
    if code == 124:
        message = "FamZoo Sync Error: Timed out. Check the sync log before retrying."
    elif code:
        reason = results.get("error") or f"Sync failed with exit code {code}."
        message = f"FamZoo Sync Error: {reason} Check the sync log."
    elif "Created" in results:
        message = "FamZoo Sync: " + ", ".join(
            results[key].removesuffix(" in YNAB") for key in ("Created", "Linked", "Skipped")
            if key in results
        )
    else:
        message = "FamZoo Sync: " + (
            "No new transactions" if "No new" in results else
            "No transactions found" if "No transactions" in results else "Completed successfully"
        )
    try:
        listing = subprocess.run(["shortcuts", "list"], capture_output=True, text=True,
                                 timeout=SHORTCUT_SECONDS, check=True)
        if SHORTCUT not in listing.stdout.splitlines():
            print(f"WARNING: macOS Shortcut '{SHORTCUT}' not installed.", flush=True)
            return
        subprocess.run(["shortcuts", "run", SHORTCUT], input=message + "\n", text=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       timeout=SHORTCUT_SECONDS, check=True)
    except (OSError, subprocess.SubprocessError):
        print("WARNING: macOS Shortcut notification was unavailable or timed out.", flush=True)


def interrupt_job(_signal, _frame):
    raise KeyboardInterrupt


def report_failure(reason, code=1):
    print(f"FamZoo Sync Error: {reason}", flush=True)
    notify(code, {"error": reason})
    return code


def main(args):
    if args == ["--missing-venv"]:
        return report_failure("Virtual environment not found. Install the project dependencies.")
    scheduled = args[:1] == ["--scheduled"]
    if scheduled:
        args = args[1:]
        if args != ["sync"]:
            print("FamZoo Sync Error: The scheduled wrapper requires the sync command.", flush=True)
            return 2

    command = [sys.executable, "-u", str(Path(__file__).with_name("main.py")), *args]
    env = {**os.environ, "NO_COLOR": "1"}
    cli_args = args
    if args[:1] == ["--env-file"]:
        cli_args = args[2:]
    elif args and args[0].startswith("--env-file="):
        cli_args = args[1:]
    needs_secrets = cli_args and cli_args[0] in NETWORK_COMMANDS and "--help" not in cli_args
    helper = shutil.which("with-secrets")
    if scheduled and not helper:
        return report_failure("with-secrets is unavailable.")
    if not scheduled:
        legacy_key = env.pop("YNAB_API_KEY", None)
        if legacy_key and not env.get("YNAB_API_TOKEN"):
            env["YNAB_API_TOKEN"] = legacy_key
    if scheduled or (needs_secrets and helper and not env.get("YNAB_API_TOKEN")):
        env.pop("YNAB_API_KEY", None)
        env.pop("YNAB_API_TOKEN", None)
        env.pop("FAMZOO_PASSWORD", None)
        command = [helper, "FAMZOO_PASSWORD", "YNAB_API_KEY", "--", "/bin/bash", "-c",
                   'export YNAB_API_TOKEN="$YNAB_API_KEY"; unset YNAB_API_KEY; exec "$@"',
                   "famzoo-job", *command]

    print(f"FamZoo Sync: {datetime.now():%Y-%m-%d %H:%M:%S}", flush=True)
    try:
        lock = open(".famzoo-sync.lock", "a")
    except OSError:
        return report_failure("Could not open the sync lock.")
    with lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("FamZoo Sync: Skipped because another wrapper command holds the sync lock.", flush=True)
            return 75
        except OSError:
            return report_failure("Could not acquire the sync lock.")
        previous_handler = signal.signal(signal.SIGTERM, interrupt_job)
        try:
            code, results = run_cli(command, env, scheduled)
        except (OSError, subprocess.SubprocessError):
            return report_failure("Could not start the command or finish process cleanup.")
        finally:
            signal.signal(signal.SIGTERM, previous_handler)
        if code < 0:
            code = 128 - code
        if code and code != 124:
            print(f"FamZoo Sync Error: Command failed (exit {code}).", flush=True)
        notify(code, results)
        return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
