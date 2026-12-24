"""Transaction tracking to prevent duplicate imports."""

import json
import os
import tempfile
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, asdict, field
from datetime import datetime
from pathlib import Path
from typing import Optional

from famzoo import FamZooTransaction, card_identity, card_suffix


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

    legacy_card_owners: dict[str, str] = field(default_factory=dict)
    unresolved_legacy_keys: list[str] = field(default_factory=list)
    resettled_transaction_ids: list[str] = field(default_factory=list)
    replay_transaction_ids: list[str] = field(default_factory=list)
    card_sources: list[str] = field(default_factory=list)
    card_replacements: dict[str, str] = field(default_factory=dict)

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
            legacy_card_owners=data.get("legacy_card_owners", {}),
            unresolved_legacy_keys=data.get("unresolved_legacy_keys", []),
            resettled_transaction_ids=data.get("resettled_transaction_ids", []),
            replay_transaction_ids=data.get("replay_transaction_ids", []),
            card_sources=data.get("card_sources", []),
            card_replacements=data.get("card_replacements", {}),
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


def legacy_settle_key(transaction: FamZooTransaction) -> str:
    """Identity that survives FamZoo re-describing a charge when it settles.

    A pending charge reads "MERCHANT SEATTLE USA"; once settled the same charge
    reads "MERCHANT SEATTLE WA". The transaction ID hashes the description, so
    the two looked like different purchases and both were imported.
    """
    description = LOCATION_SUFFIX.sub("", transaction.description.strip().upper())
    card = transaction.legacy_card_suffix or card_suffix(transaction.account)
    return f"{card}|{transaction.date.strftime('%Y-%m-%d')}|{transaction.amount:.2f}|{description}"


def settle_key(transaction: FamZooTransaction) -> str:
    key = legacy_settle_key(transaction)
    if not transaction.source_card:
        return key
    return f"{transaction.source_card}@{key.split('|', 1)[1]}"


class TransactionTracker:
    """Tracks imported transactions to prevent duplicates."""

    DEFAULT_STATE_FILE = ".famzoo_sync_state.json"

    def __init__(self, state_file: Optional[str] = None, *, read_only: bool = False):
        self.state_file = Path(state_file or self.DEFAULT_STATE_FILE)
        self.read_only = read_only
        self.settlement_holds = set()
        self.legacy_identity_holds = set()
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

    def _known_cards(self):
        sources = set(self.state.card_sources) | set(self.state.legacy_card_owners.values())
        for identity in self.state.imported_transaction_ids + self.state.replay_transaction_ids:
            if ":" in identity:
                sources.add(identity.rsplit(":", 1)[1])
        for key in self.state.imported_settle_keys or []:
            suffix = key.partition("|")[0]
            if re.fullmatch(r"[0-9]{4}", suffix):
                sources.add(card_identity(suffix))
        return sources

    def _original_suffix(self, suffix):
        while suffix in self.state.card_replacements:
            suffix = self.state.card_replacements[suffix]
        return suffix

    def check_card_sources(self, labels, transactions):
        """Keep history on the same canonical card across an explicitly bound replacement."""
        suffixes = {card_suffix(label) for label in labels if card_suffix(label)}
        original = {suffix: self._original_suffix(suffix) for suffix in suffixes}
        selected = {card_identity(suffix) for suffix in original.values()}
        known = self._known_cards()
        if len(selected) != len(suffixes) or (selected - known and known - selected):
            raise ValueError("FamZoo card selection changed. Verify and bind the replacement or register an independent card before syncing.")
        for tx in transactions:
            suffix = card_suffix(tx.account)
            if suffix in original and original[suffix] != suffix:
                tx.legacy_card_suffix = original[suffix]
                tx.source_card = card_identity(original[suffix])
                tx.transaction_id = f"{tx.legacy_transaction_id}:{tx.source_card}"
        if selected - known:
            self.state.card_sources = sorted(set(self.state.card_sources) | selected)
            self.save()

    def bind_replacement_card(self, previous, replacement, labels):
        selected = {card_suffix(label) for label in labels}
        if (previous in selected or replacement not in selected or previous == replacement
                or not re.fullmatch(r"[0-9]{4}", previous)
                or not re.fullmatch(r"[0-9]{4}", replacement)
                or card_identity(self._original_suffix(previous)) not in self._known_cards()
                or card_identity(self._original_suffix(replacement)) in self._known_cards()):
            raise ValueError("Replacement binding requires a known former card and a newly selected card.")
        self.state.card_replacements[replacement] = previous
        self.save()

    def register_independent_card(self, suffix, labels, transactions):
        """Admit a verified independent card without sharing a former card's import IDs."""
        selected = {card_suffix(label) for label in labels}
        if not re.fullmatch(r"[0-9]{4}", suffix) or suffix not in selected:
            raise ValueError("Independent registration requires a currently selected card.")
        source = card_identity(suffix)
        if source in self._known_cards() or suffix in self.state.card_replacements:
            raise ValueError("Independent registration requires a new card identity.")

        active = {card_identity(self._original_suffix(label)) for label in selected}
        retired_ids = set()
        for identity in self.state.imported_transaction_ids + self.state.replay_transaction_ids:
            base, separator, owner = identity.rpartition(":")
            if separator:
                if owner not in active:
                    retired_ids.add(base)
            else:
                # Older IDs may carry a last-four suffix, but may lack card ownership entirely.
                retired_ids.add(identity)
                if identity.count("_") >= 2:
                    retired_ids.add(identity.rsplit("_", 1)[0])
        retired_keys = set()
        keys = (self.state.imported_settle_keys or []) + self.state.unresolved_legacy_keys
        for key in keys:
            owner, separator, body = key.partition("@")
            if not separator:
                digits, _, body = key.partition("|")
                owner = card_identity(digits)
            if owner not in active:
                retired_keys.add(body)

        for tx in transactions:
            if tx.source_card == source and (tx.legacy_transaction_id in retired_ids
                                             or settle_key(tx).partition("@")[2] in retired_keys):
                raise ValueError("The selected card overlaps prior history. Verify a replacement binding instead.")
        self.state.card_sources = sorted(set(self.state.card_sources) | {source})
        self.save()

    def _resolve_legacy_sources(self, transactions):
        """Reuse an old import ID only when current rows and stored evidence identify its card."""
        self.legacy_identity_holds.clear()
        groups = defaultdict(list)
        for tx in transactions:
            if tx.source_card:
                groups[tx.legacy_transaction_id].append(tx)
        changed = False
        ids = set(self.state.imported_transaction_ids)
        historical_ids = ids | set(self.state.replay_transaction_ids)
        keys = Counter(self.state.imported_settle_keys or [])
        unresolved = set(self.state.unresolved_legacy_keys)
        legacy_suffixes = {identity.rsplit("_", 1)[0] for identity in historical_ids
                           if ":" not in identity and identity.count("_") == 2}

        evidence_uses = Counter(legacy_settle_key(tx) for known_id, candidates in groups.items()
                                if known_id in historical_ids and known_id not in self.state.legacy_card_owners
                                for tx in candidates if tx.legacy_card_unique)
        for known_id, candidates in groups.items():
            # Old suffixed entries may have shared one YNAB ID. Do not assume
            # which cards were actually written, even when the old tracker has both.
            if known_id in legacy_suffixes:
                for tx in candidates:
                    if tx.transaction_id not in historical_ids:
                        self.legacy_identity_holds.add(tx.transaction_id)
                        unresolved.add(legacy_settle_key(tx))
                continue
            if known_id not in historical_ids:
                continue
            owner = self.state.legacy_card_owners.get(known_id)
            if owner is None:
                matches = [tx for tx in candidates if tx.legacy_card_unique
                           and keys[legacy_settle_key(tx)] == evidence_uses[legacy_settle_key(tx)] == 1]
                # Scoped state already proves a distinct import, not ownership of an old one.
                if len(matches) == 1 and matches[0].transaction_id not in historical_ids:
                    tx = matches[0]
                    owner = self.state.legacy_card_owners[known_id] = tx.source_card
                    keys[legacy_settle_key(tx)] -= 1
                    keys[settle_key(tx)] += 1
                    changed = True
            for tx in candidates:
                if tx.source_card == owner:
                    tx.transaction_id = known_id
                    tx.use_legacy_import_id = True
                elif owner is None and tx.transaction_id not in historical_ids:
                    self.legacy_identity_holds.add(tx.transaction_id)
                    unresolved.add(legacy_settle_key(tx))

        # Older keys without an exact owner can describe a rewritten transaction.
        # Keep it out of both create and settlement updates until ownership is verified.
        for tx in transactions:
            if (tx.source_card and not tx.use_legacy_import_id and tx.transaction_id not in historical_ids
                    and (keys[legacy_settle_key(tx)] or legacy_settle_key(tx) in unresolved)):
                self.legacy_identity_holds.add(tx.transaction_id)
        if unresolved != set(self.state.unresolved_legacy_keys):
            self.state.unresolved_legacy_keys = sorted(unresolved)
            changed = True
        if changed:
            if self.state.imported_settle_keys is not None:
                self.state.imported_settle_keys = list(keys.elements())
            self.save()

    def filter_new_transactions(
        self, transactions: list[FamZooTransaction]
    ) -> list[FamZooTransaction]:
        """Filter out transactions that have already been imported."""
        return self.split_new_transactions(transactions)[0]

    def split_new_transactions(
        self, transactions: list[FamZooTransaction]
    ) -> tuple[list[FamZooTransaction], list[FamZooTransaction]]:
        """Return (new, resettled) from a full fetch since the floor date.

        resettled are unseen IDs whose settle_key was already imported as often
        as it appears in this fetch: the settled form of a charge imported while
        pending. Callers mark them imported without creating them in YNAB.
        """
        self._resolve_legacy_sources(transactions)
        ids = set(self.state.imported_transaction_ids)
        replay = set(self.state.replay_transaction_ids)
        resettled_ids = set(self.state.resettled_transaction_ids)
        accounted = ids | replay
        if self.state.imported_settle_keys is None:
            # First run with settle keys: seed from what's already imported.
            self.state.imported_settle_keys = [settle_key(tx) for tx in transactions if tx.transaction_id in accounted]
            self.save()
        imported = Counter(self.state.imported_settle_keys)
        known = Counter(settle_key(tx) for tx in transactions if tx.transaction_id in accounted)
        unseen = Counter(settle_key(tx) for tx in transactions if tx.transaction_id not in accounted)
        self.settlement_holds.clear()
        new, resettled = [], []
        for tx in transactions:
            if tx.transaction_id in ids or tx.transaction_id in self.legacy_identity_holds:
                continue
            if tx.transaction_id in replay:
                (resettled if tx.transaction_id in resettled_ids else new).append(tx)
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
        replay = set(self.state.replay_transaction_ids)
        added = {tx.transaction_id for tx in new_transactions}
        if replay & added:
            self.state.replay_transaction_ids = [identity for identity in self.state.replay_transaction_ids
                                                 if identity not in added]
        if not resettled:
            self.state.imported_settle_keys.extend(settle_key(tx) for tx in new_transactions
                                                  if tx.transaction_id not in replay)

        if resettled:
            previously_resettled = set(self.state.resettled_transaction_ids)
            self.state.resettled_transaction_ids.extend(identity for identity in sorted(
                {tx.transaction_id for tx in transactions} - previously_resettled
            ))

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
        previous = self.state
        self.state = SyncState.empty()
        self.state.destination = previous.destination
        self.state.first_sync_date = previous.first_sync_date
        self.state.untagged_transfer_claims = previous.untagged_transfer_claims
        self.state.legacy_card_owners = previous.legacy_card_owners
        self.state.unresolved_legacy_keys = previous.unresolved_legacy_keys
        self.state.resettled_transaction_ids = previous.resettled_transaction_ids
        self.state.card_sources = previous.card_sources
        self.state.card_replacements = previous.card_replacements
        self.state.imported_settle_keys = previous.imported_settle_keys
        self.state.replay_transaction_ids = list(dict.fromkeys(
            previous.replay_transaction_ids + previous.imported_transaction_ids
        ))
        self.save()
