"""Bounded macOS wrapper and private sync status reporting."""

from contextlib import ExitStack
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

from sync_receipt import prepare_directory, utc_now, write_receipt

SYNC_SECONDS = 300
KILL_GRACE_SECONDS = 3
NETWORK_COMMANDS = {"bind-card-replacement", "bind-destination", "reconcile-legacy", "register-independent-card", "sync", "status", "list-budgets", "list-accounts", "skip", "test-famzoo"}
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
    r"Existing YNAB transfer link evidence is ambiguous\.|"
    r"Multiple transactions share a YNAB import ID\. Review them before syncing\."
)
SAFE_PROGRESS = re.compile(
    r"Loading configuration\.\.\.|Connecting to FamZoo \(\d+ account\(s\)\)\.\.\.|"
    r"Signing in to FamZoo\.\.\.|Downloading FamZoo export \d+ of \d+\.\.\.|"
    r"FamZoo (?:sign-in page|sign-in|account bootstrap page|transactions page|filtered transactions page|spreadsheet download) "
    r"(?:timed out|request failed|failed \(HTTP \d+\))\.|"
    r"FamZoo (?:navigation redirect limit reached|refused an unsafe navigation redirect)\.|"
    r"FamZoo sign-in (?:page is missing its session field|returned an unexpected response|did not return a valid session URL)\.|"
    r"FamZoo card selection changed\. Verify and bind the replacement or register an independent card before syncing\.|"
    r"A configured FamZoo card does not have a unique four-digit suffix\.|"
    r"No FamZoo account is configured\.|FamZoo refused sign-in\.|A configured FamZoo account matched \d+ accounts \(expected one\)\.|"
    r"FamZoo did not confirm (?:the requested account|both requested dates)\.|"
    r"FamZoo start date is after the end date\.|"
    r"FamZoo did not confirm the requested export row limit\.|"
    r"FamZoo export request limit reached before the full history was verified\.|"
    r"A single FamZoo export day reached the row limit\.|"
    r"FamZoo export \d+ returned \d+ transactions\.|Recognized \d+ previously imported settled charges\.|"
    r"FamZoo (?:sign-in page|account bootstrap page|transactions page|filtered transactions page|spreadsheet download) did not return (?:HTML|CSV)\.|"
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


COUNT_LINE = re.compile(
    r"(Created|Linked|Skipped) ([0-9]{1,6}) (?:new transactions in YNAB|"
    r"transfers already imported by the bank feed|duplicate transactions)"
)
COUNT_FIELDS = {"Created": "created", "Linked": "linked", "Skipped": "duplicates"}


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
                        if scheduled:
                            print(message if safe else "Error details withheld.", flush=True)
                    elif safe:
                        if scheduled:
                            print(message, flush=True)
                        count = COUNT_LINE.fullmatch(message)
                        if count:
                            results[COUNT_FIELDS[count[1]]] = int(count[2])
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


def interrupt_job(_signal, _frame):
    raise KeyboardInterrupt


def finish_receipt(path, receipt, status, code, error_code=None, counts=None):
    if path is None:
        return code
    payload = {**receipt, "status": status, "finished_at": utc_now().isoformat(),
               "exit_code": code, "error_code": error_code, "counts": {
                   name: value for name, value in (counts or {}).items()
                   if name in COUNT_FIELDS.values() and type(value) is int and 0 <= value <= 999999
               }}
    try:
        write_receipt(path, payload)
    except OSError:
        print("FamZoo Sync Error: Could not save the sync receipt.", flush=True)
        return code or 1
    return code


def main(args):
    missing_venv = args[:1] == ["--missing-venv"]
    if missing_venv:
        args = args[1:]
    scheduled = args[:1] == ["--scheduled"]
    if scheduled:
        args = args[1:]
        if args != ["sync"]:
            print("FamZoo Sync Error: The scheduled wrapper requires the sync command.", flush=True)
            return 2

    cli_args = args
    if args[:1] == ["--env-file"]:
        cli_args = args[2:]
    elif args and args[0].startswith("--env-file="):
        cli_args = args[1:]
    actual_sync = (cli_args[:1] == ["sync"] and "--dry-run" not in cli_args
                   and "--help" not in cli_args)
    needs_secrets = cli_args and cli_args[0] in NETWORK_COMMANDS and "--help" not in cli_args
    wants_confirmation = ("--help" not in cli_args
                          and (cli_args[:1] == ["skip"]
                               or (cli_args[:1] == ["reset"] and "--yes" not in cli_args)))
    if wants_confirmation and not (sys.stdin.isatty() and sys.stdout.isatty()):
        print("FamZoo Sync Error: This confirmation requires an interactive terminal.", flush=True)
        return 2
    receipt = {"schema_version": 1, "command": "sync", "trigger": "scheduled" if scheduled else "manual",
               "started_at": utc_now().isoformat()}
    directory = path = None

    def fail(reason, error_code):
        print(f"FamZoo Sync Error: {reason}", flush=True)
        return finish_receipt(path, receipt, "failure", 1, error_code)

    def skip_lock():
        print("FamZoo Sync: Skipped because another wrapper command holds the sync lock.", flush=True)
        marker = directory / "last-skip.json" if directory is not None else None
        return finish_receipt(marker, receipt, "skipped", 75, "lock_held")

    print(f"FamZoo Sync: {datetime.now():%Y-%m-%d %H:%M:%S}", flush=True)
    with ExitStack() as locks:
        if actual_sync:
            try:
                directory = prepare_directory()
                fd = os.open(directory / "receipt.lock", os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
                state_lock = locks.enter_context(os.fdopen(fd, "w"))
                fcntl.flock(state_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return skip_lock()
            except OSError:
                return fail("Could not prepare the private sync receipt.", "receipt_setup")
            path = directory / "last-run.json"
        try:
            lock = locks.enter_context(open(".famzoo-sync.lock", "a"))
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return skip_lock()
        except OSError:
            return fail("Could not open or acquire the sync lock.", "lock_setup")

        if missing_venv:
            return fail("Virtual environment not found. Install the project dependencies.", "missing_venv")
        helper = shutil.which("with-secrets")
        if scheduled and not helper:
            return fail("with-secrets is unavailable.", "missing_secrets_helper")

        command = [sys.executable, "-u", str(Path(__file__).with_name("main.py")), *args]
        env = {**os.environ, "NO_COLOR": "1"}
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

        if path is not None:
            try:
                write_receipt(path, {**receipt, "status": "running", "finished_at": None,
                                     "exit_code": None, "error_code": None, "counts": {}})
            except OSError:
                return fail("Could not record the sync start.", "receipt_start")

        previous_handler = signal.signal(signal.SIGTERM, interrupt_job)
        try:
            if wants_confirmation:
                # Click owns the prompt. The child inherits the terminal while this process holds the lock.
                code, results = subprocess.run(command, env=env, check=False).returncode, {}
            else:
                code, results = run_cli(command, env, scheduled)
        except KeyboardInterrupt:
            code, results = 130, {}
        except (OSError, subprocess.SubprocessError):
            return fail("Could not start the command or finish process cleanup.", "process_failure")
        finally:
            signal.signal(signal.SIGTERM, previous_handler)

        if code == 124:
            return finish_receipt(path, receipt, "timeout", code, "watchdog_timeout")
        if code in (130, -signal.SIGTERM, -signal.SIGINT, -signal.SIGKILL):
            return finish_receipt(path, receipt, "interrupted", 128 - code if code < 0 else code, "interrupted")
        if code < 0:
            code = 128 - code
        if code:
            print(f"FamZoo Sync Error: Command failed (exit {code}).", flush=True)
            return finish_receipt(path, receipt, "failure", code, "command_failed")
        return finish_receipt(path, receipt, "success", 0, counts=results)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
