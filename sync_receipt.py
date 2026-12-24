"""Private run receipts for read-only reporting after the scheduled sync."""

import json
import os
import stat
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

# Allow the five-minute watchdog and its bounded cleanup time to elapse.
STALE_AFTER = timedelta(minutes=6)
RUN_STATUSES = {"running", "success", "failure", "timeout", "interrupted"}
ERROR_CODES = {
    "lock_held", "lock_setup", "missing_venv", "missing_secrets_helper", "receipt_start",
    "process_failure", "watchdog_timeout", "interrupted", "command_failed",
}
COUNT_NAMES = {"created", "linked", "duplicates"}


def state_directory():
    return Path.home() / ".local" / "state" / "famzoo-ynab-sync"


def utc_now():
    return datetime.now(timezone.utc)


def prepare_directory():
    directory = state_directory()
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise PermissionError("Receipt directory must be private.")
    return directory


def write_receipt(path, payload):
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as output:
            temporary = Path(output.name)
            json.dump(payload, output, separators=(",", ":"))
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def completion_status(receipt, now=None):
    """Interpret an unfinished receipt without modifying it."""
    status = receipt["status"]
    if status == "running":
        started = datetime.fromisoformat(receipt["started_at"])
        if (now or utc_now()) - started >= STALE_AFTER:
            return "stale_or_interrupted"
    return status


def _safe_receipt(receipt, kind):
    """Read only the versioned receipt fields used by the reporter."""
    if receipt["schema_version"] != 1 or receipt["command"] != "sync":
        raise ValueError("Unsupported receipt.")
    statuses = RUN_STATUSES if kind == "run" else {"skipped"}
    status, trigger = receipt["status"], receipt["trigger"]
    code, error = receipt["exit_code"], receipt["error_code"]
    if (status not in statuses or trigger not in {"scheduled", "manual"}
            or (code is not None and (type(code) is not int or not 0 <= code <= 255))
            or (error is not None and error not in ERROR_CODES)):
        raise ValueError("Invalid receipt outcome.")
    started = datetime.fromisoformat(receipt["started_at"])
    finished = datetime.fromisoformat(receipt["finished_at"]) if receipt["finished_at"] is not None else None
    if (started.utcoffset() != timedelta(0) or (finished is not None and finished.utcoffset() != timedelta(0))
            or (status == "running") != (finished is None)):
        raise ValueError("Invalid receipt timestamps.")
    counts = {key: value for key, value in receipt["counts"].items()
              if key in COUNT_NAMES and type(value) is int and 0 <= value <= 999999}
    return {"schema_version": 1, "command": "sync", "status": status, "trigger": trigger,
            "started_at": started.isoformat(), "finished_at": finished.isoformat() if finished else None,
            "exit_code": code, "error_code": error, "counts": counts}


def status_snapshot(now=None):
    """Read the most recent attempt and the separate contention marker."""
    snapshot = {}
    for key in ("run", "skip"):
        try:
            path = state_directory() / f"last-{key}.json"
            with path.open() as source:
                receipt = _safe_receipt(json.load(source), key)
            snapshot[key] = {"status": completion_status(receipt, now), "receipt": receipt}
        except FileNotFoundError:
            snapshot[key] = {"status": "missing", "receipt": None}
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            snapshot[key] = {"status": "unreadable", "receipt": None}
    return snapshot


if __name__ == "__main__":
    print(json.dumps(status_snapshot(), separators=(",", ":")))
