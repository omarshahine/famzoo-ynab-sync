"""Transaction tracking to prevent duplicate imports."""

import json
import os
import tempfile
import re
from collections import Counter
from dataclasses import dataclass, asdict, field
from datetime import datetime
from pathlib import Path
from typing import Optional

from famzoo import FamZooTransaction


@dataclass
class SyncState:
    """State of the last sync operation."""

    last_sync_date: str  # ISO format datetime
    last_transaction_date: str  # Date of most recent transaction
    imported_transaction_ids: list[str]  # List of imported transaction IDs
    total_imported: int
    first_sync_date: str = ""  # Fixed floor date for fetching (ISO format date)
    # One settle_key per imported purchase (with repeats), so a charge that FamZoo
    # re-describes when it settles isn't imported a second time. None = not seeded yet.
    imported_settle_keys: Optional[list[str]] = None

    destination: Optional[list[str]] = None
    untagged_transfer_claims: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict:
        """Convert to dictionary for JSON serialization."""
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "SyncState":
        """Create from dictionary."""
        return cls(
            last_sync_date=data.get("last_sync_date", ""),
            last_transaction_date=data.get("last_transaction_date", ""),
            imported_transaction_ids=data.get("imported_transaction_ids", []),
            total_imported=data.get("total_imported", 0),
            first_sync_date=data.get("first_sync_date", ""),
            imported_settle_keys=data.get("imported_settle_keys"),
            destination=data.get("destination"),
            untagged_transfer_claims=data.get("untagged_transfer_claims", {}),
        )

    @classmethod
    def empty(cls) -> "SyncState":
        """Create empty initial state."""
        return cls(
            last_sync_date="",
            last_transaction_date="",
            imported_transaction_ids=[],
            total_imported=0,
        )


LOCATION_SUFFIX = re.compile(r"\s+(USA|[A-Z]{2})$")


def settle_key(transaction: FamZooTransaction) -> str:
    """Identity that survives FamZoo re-describing a charge when it settles.

    A pending charge reads "MERCHANT SEATTLE USA"; once settled the same charge
    reads "MERCHANT SEATTLE WA". The transaction ID hashes the description, so
    the two looked like different purchases and both were imported.
    """
    description = LOCATION_SUFFIX.sub("", transaction.description.strip().upper())
    card = "".join(ch for ch in transaction.account if ch.isdigit())[-4:]  # labels change owners; digits don't
    return f"{card}|{transaction.date.strftime('%Y-%m-%d')}|{transaction.amount:.2f}|{description}"


class TransactionTracker:
    """Tracks imported transactions to prevent duplicates."""

    DEFAULT_STATE_FILE = ".famzoo_sync_state.json"
    MAX_TRACKED_IDS = 1000  # Keep last N transaction IDs to prevent file bloat

    def __init__(self, state_file: Optional[str] = None, *, read_only: bool = False):
        self.state_file = Path(state_file or self.DEFAULT_STATE_FILE)
        self.read_only = read_only
        self.settlement_holds = set()
        self.state = self._load_state()

    def _load_state(self) -> SyncState:
        """Load state from file."""
        try:
            with open(self.state_file, "r") as f:
                data = json.load(f)
        except FileNotFoundError:
            return SyncState.empty()
        except (ValueError, OSError) as exc:
            raise ValueError("Cannot read sync state; restore a valid backup before syncing") from exc
        if not isinstance(data, dict) or not isinstance(data.get("imported_transaction_ids"), list):
            raise ValueError("Invalid sync state; restore a valid backup before syncing")
        return SyncState.from_dict(data)

    def save(self):
        """Save state atomically unless this run is a preview."""
        if self.read_only:
            return
        tmp_path = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", dir=self.state_file.parent, delete=False) as f:
                tmp_path = Path(f.name)
                json.dump(self.state.to_dict(), f, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, self.state_file)
        finally:
            if tmp_path is not None:
                tmp_path.unlink(missing_ok=True)

    def check_destination(self, budget_id: str, account_id: str):
        bound = self.state.destination
        if bound is not None and bound != [budget_id, account_id]:
            raise ValueError("Sync state is bound to a different YNAB destination")

    def bind_destination(self, budget_id: str, account_id: str):
        """Record an explicitly verified destination without importing history."""
        self.check_destination(budget_id, account_id)
        if self.state.destination is None:
            self.state.destination = [budget_id, account_id]
            self.save()

    def is_imported(self, transaction: FamZooTransaction) -> bool:
        """Check if a transaction has already been imported."""
        return transaction.transaction_id in self.state.imported_transaction_ids

    def filter_new_transactions(
        self, transactions: list[FamZooTransaction]
    ) -> list[FamZooTransaction]:
        """Filter out transactions that have already been imported."""
        return self.split_new_transactions(transactions)[0]

    def split_new_transactions(
        self, transactions: list[FamZooTransaction], *, persist_seed: bool = True
    ) -> tuple[list[FamZooTransaction], list[FamZooTransaction]]:
        """Return (new, resettled) from a full fetch since the floor date.

        resettled are unseen IDs whose settle_key was already imported as often
        as it appears in this fetch: the settled form of a charge imported while
        pending. Callers mark them imported without creating them in YNAB.
        """
        if self.state.imported_settle_keys is None:
            # First run with settle keys: seed from what's already imported.
            self.state.imported_settle_keys = [settle_key(tx) for tx in transactions if self.is_imported(tx)]
            if persist_seed:
                self.save()
        imported = Counter(self.state.imported_settle_keys)
        known = Counter(settle_key(tx) for tx in transactions if self.is_imported(tx))
        unseen = Counter(settle_key(tx) for tx in transactions if not self.is_imported(tx))
        self.settlement_holds.clear()
        new, resettled = [], []
        for tx in transactions:
            if self.is_imported(tx):
                continue
            key = settle_key(tx)
            remaining = max(0, imported[key] - known[key])
            if 0 < remaining < unseen[key]:
                # A settled replacement and a new purchase share this signature.
                # Importing all duplicates a purchase; picking one arbitrarily
                # could attach the wrong date or memo to the new entry.
                self.settlement_holds.add(tx.transaction_id)
                continue
            (resettled if remaining else new).append(tx)
        return new, resettled

    def mark_imported(self, transactions: list[FamZooTransaction], resettled: bool = False,
                      untagged_transfer_claims: Optional[dict[str, str]] = None, *, persist: bool = True):
        """Mark transactions as imported.

        resettled=True records the IDs only: the purchase itself was already
        counted under its pending description.
        """
        if not transactions:
            return

        if untagged_transfer_claims:
            self.state.untagged_transfer_claims.update(untagged_transfer_claims)

        # Force may resubmit existing IDs to YNAB, but does not count them as new purchases.
        known_ids = set(self.state.imported_transaction_ids)
        if self.state.imported_settle_keys is None:
            self.state.imported_settle_keys = [settle_key(tx) for tx in transactions
                                               if tx.transaction_id in known_ids]
        new_transactions = []
        for tx in transactions:
            if tx.transaction_id not in known_ids:
                known_ids.add(tx.transaction_id)
                new_transactions.append(tx)
                self.state.imported_transaction_ids.append(tx.transaction_id)
        if not resettled:
            self.state.imported_settle_keys.extend(settle_key(tx) for tx in new_transactions)

        # Trim to max size (keep most recent)
        if len(self.state.imported_transaction_ids) > self.MAX_TRACKED_IDS:
            self.state.imported_transaction_ids = self.state.imported_transaction_ids[
                -self.MAX_TRACKED_IDS :
            ]

        # Update last transaction date
        latest = max(transactions, key=lambda tx: tx.date)
        self.state.last_transaction_date = latest.date.isoformat()

        # Update sync metadata
        self.state.last_sync_date = datetime.now().isoformat()
        if not resettled:
            self.state.total_imported += len(new_transactions)

        if persist:
            self.save()

    def get_last_sync_info(self) -> dict:
        """Get information about the last sync."""
        return {
            "last_sync": self.state.last_sync_date or "Never",
            "last_transaction_date": self.state.last_transaction_date or "N/A",
            "total_imported": self.state.total_imported,
            "tracked_ids": len(self.state.imported_transaction_ids),
        }

    def get_last_transaction_date(self) -> Optional[datetime]:
        """Get the date of the most recent imported transaction."""
        if not self.state.last_transaction_date:
            return None
        try:
            return datetime.fromisoformat(self.state.last_transaction_date)
        except ValueError:
            return None

    def get_first_sync_date(self) -> Optional[datetime]:
        """Get the fixed floor date for fetching transactions."""
        if not self.state.first_sync_date:
            return None
        try:
            return datetime.fromisoformat(self.state.first_sync_date)
        except ValueError:
            return None

    def set_first_sync_date(self, date: datetime):
        """Set the fixed floor date for fetching transactions (only if not already set)."""
        if not self.state.first_sync_date:
            self.state.first_sync_date = date.strftime("%Y-%m-%d")
            self.save()

    def reset(self):
        """Reset tracking state."""
        destination = self.state.destination
        self.state = SyncState.empty()
        self.state.destination = destination
        self.save()
