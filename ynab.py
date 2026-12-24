"""YNAB API client for creating transactions."""

from dataclasses import dataclass, field
from datetime import date, timedelta
import re
from typing import Optional
import hashlib

import requests

from famzoo import FamZooTransaction
from payee import normalize_payee, is_transfer


@dataclass
class YNABTransaction:
    """Represents a transaction for YNAB API."""

    account_id: str
    date: str  # YYYY-MM-DD format
    amount: int  # In milliunits (1000 = $1.00)
    payee_name: Optional[str] = None
    payee_id: Optional[str] = None  # For transfers, this is the target account ID
    memo: Optional[str] = None
    cleared: str = "uncleared"
    # Imported unapproved, like a bank feed, so ynab-auto-approve categorizes them.
    # Created approved, a row YNAB couldn't categorize sat as approved-but-Uncategorized
    # where no approval pass ever looks.
    approved: bool = False
    import_id: Optional[str] = None
    # Not sent to YNAB: marks a FamZoo transfer to/from the configured transfer account.
    is_transfer: bool = field(default=False, compare=False)

    def to_dict(self) -> dict:
        """Convert to YNAB API format."""
        data = {
            "account_id": self.account_id,
            "date": self.date,
            "amount": self.amount,
            "cleared": self.cleared,
            "approved": self.approved,
        }

        # For transfers, use payee_id (which is the transfer account ID)
        # For regular transactions, use payee_name
        if self.payee_id:
            data["payee_id"] = self.payee_id
        elif self.payee_name:
            data["payee_name"] = self.payee_name

        if self.memo:
            data["memo"] = self.memo

        if self.import_id:
            data["import_id"] = self.import_id

        return data


class YNABClient:
    """Client for YNAB API."""

    BASE_URL = "https://api.ynab.com/v1"

    def __init__(self, api_token: str, budget_id: str, account_id: str, transfer_account_id: Optional[str] = None,
                 untagged_transfer_claims: Optional[dict[str, str]] = None):
        self.transfer_payee_id: Optional[str] = None  # resolved lazily from the transfer account
        self.last_plan: Optional["SyncPlan"] = None
        self.api_token = api_token
        self.budget_id = budget_id
        self.account_id = account_id
        self.transfer_account_id = transfer_account_id
        self.untagged_transfer_claims = untagged_transfer_claims or {}
        self.session = requests.Session()
        self.session.headers.update({
            "Authorization": f"Bearer {api_token}",
            "Content-Type": "application/json",
        })

    def _make_request(self, method: str, endpoint: str, data: dict = None) -> dict:
        """Make an API request."""
        url = f"{self.BASE_URL}{endpoint}"

        if method not in {"GET", "POST", "PATCH"}:
            raise ValueError(f"Unsupported method: {method}")
        result_unknown = " The write outcome is unknown." if method != "GET" else ""
        try:
            response = self.session.request(method, url, json=data, timeout=(10, 30), allow_redirects=False)
        except requests.Timeout:
            raise ValueError(f"YNAB request timed out.{result_unknown}") from None
        except requests.RequestException:
            raise ValueError(f"YNAB connection failed.{result_unknown}") from None

        if response.status_code == 401:
            raise ValueError("Invalid YNAB API token.")
        if response.status_code == 404:
            raise ValueError("YNAB budget or account not found.")
        if not 200 <= response.status_code < 300:
            unknown = result_unknown if response.status_code >= 500 else ""
            raise ValueError(f"YNAB request failed (HTTP {response.status_code}).{unknown}")
        try:
            result = response.json()
        except ValueError:
            raise ValueError(f"YNAB returned an invalid response.{result_unknown}") from None
        if not isinstance(result, dict) or not isinstance(result.get("data"), dict):
            raise ValueError(f"YNAB returned an invalid response.{result_unknown}")
        return result

    def test_connection(self, *, raise_errors=False) -> bool:
        """Test the API connection and validate budget/account."""
        try:
            # Test by fetching budget info
            self._make_request("GET", f"/budgets/{self.budget_id}")
            return True
        except ValueError:
            if raise_errors:
                raise
            return False

    def get_budgets(self) -> list[dict]:
        """Get list of available budgets."""
        response = self._make_request("GET", "/budgets")
        return response.get("data", {}).get("budgets", [])

    def get_accounts(self) -> list[dict]:
        """Get list of accounts in the budget."""
        response = self._make_request("GET", f"/budgets/{self.budget_id}/accounts")
        return response.get("data", {}).get("accounts", [])

    def create_transactions(self, transactions: list[YNABTransaction]) -> dict:
        """Create multiple transactions in YNAB."""
        if not transactions:
            return {"transactions": [], "duplicate_import_ids": []}

        endpoint = f"/budgets/{self.budget_id}/transactions"
        data = {
            "transactions": [t.to_dict() for t in transactions]
        }

        result = self._make_request("POST", endpoint, data)["data"]
        created = result.get("transactions", [])
        duplicates = result.get("duplicate_import_ids", [])
        message = "YNAB did not acknowledge every submitted import ID. The write outcome is unknown."
        if not isinstance(created, list) or not isinstance(duplicates, list):
            raise ValueError(message)
        acknowledged = [row.get("import_id") for row in created if isinstance(row, dict)] + duplicates
        expected = {tx.import_id for tx in transactions}
        if (len(acknowledged) != len(created) + len(duplicates)
                or any(not isinstance(import_id, str) for import_id in acknowledged)
                or len(acknowledged) != len(transactions) or set(acknowledged) != expected):
            raise ValueError(message)
        return result

    def get_account_transactions(self, since: date) -> list[dict]:
        """Transactions in the FamZoo YNAB account on or after `since` (read-only)."""
        endpoint = f"/budgets/{self.budget_id}/accounts/{self.account_id}/transactions?since_date={since.isoformat()}"
        response = self._make_request("GET", endpoint)
        return response.get("data", {}).get("transactions", [])

    def update_transactions(self, updates: list[dict]) -> dict:
        """Patch existing transactions (each dict carries its `id`)."""
        if not updates:
            return {}
        endpoint = f"/budgets/{self.budget_id}/transactions"
        response = self._make_request("PATCH", endpoint, {"transactions": updates})
        return response.get("data", {})

    def resolve_transfer_payee(self) -> Optional[str]:
        """The transfer payee of the configured transfer account, so transfers link by ID, not by name."""
        if self.transfer_payee_id or not self.transfer_account_id:
            return self.transfer_payee_id
        for account in self.get_accounts():
            if account.get("id") == self.transfer_account_id:
                self.transfer_payee_id = account.get("transfer_payee_id")
        return self.transfer_payee_id

    def famzoo_to_ynab(self, famzoo_tx: FamZooTransaction) -> YNABTransaction:
        """Convert a FamZoo transaction to YNAB format."""
        # YNAB uses milliunits (1000 = $1.00)
        amount_milliunits = int(round(famzoo_tx.amount * 1000))

        # Create a unique import_id to prevent duplicates
        # Format: FZYN:date:hash (max 36 chars)
        hash_input = f"{famzoo_tx.date.isoformat()}{famzoo_tx.description}{famzoo_tx.amount}"
        if famzoo_tx.source_card and not famzoo_tx.use_legacy_import_id:
            tx_hash = hashlib.sha256(f"{famzoo_tx.source_card}:{hash_input}".encode()).hexdigest()[:22]
        else:
            tx_hash = hashlib.md5(hash_input.encode()).hexdigest()[:16]
        import_id = f"{IMPORT_PREFIX}{famzoo_tx.date.strftime('%Y%m%d')}:{tx_hash}"

        # Check if this is a transfer
        is_transfer_tx = is_transfer(famzoo_tx.description)

        # Build memo from FamZoo memo or description
        memo = famzoo_tx.memo if famzoo_tx.memo else ""
        if not memo:
            memo = f"FamZoo: {famzoo_tx.description[:80]}"

        # Handle transfers differently
        if is_transfer_tx and self.transfer_account_id:
            # Link by the transfer account's own payee when known. The name fallback
            # relies on YNAB matching "Transfer: Checking" to the right account.
            return YNABTransaction(
                account_id=self.account_id,
                date=famzoo_tx.date.strftime("%Y-%m-%d"),
                amount=amount_milliunits,
                payee_id=self.transfer_payee_id,
                payee_name=None if self.transfer_payee_id else "Transfer: Checking",
                memo=memo[:200],
                import_id=import_id,
                is_transfer=True,
            )
        else:
            # Normalize the payee name for regular transactions
            payee_name = normalize_payee(famzoo_tx.description)

            return YNABTransaction(
                account_id=self.account_id,
                date=famzoo_tx.date.strftime("%Y-%m-%d"),
                amount=amount_milliunits,
                payee_name=payee_name[:50],  # YNAB payee name limit
                memo=memo[:200],  # YNAB memo limit
                import_id=import_id,
            )

    def plan_sync(self, famzoo_transactions: list[FamZooTransaction]) -> "SyncPlan":
        """Plan creates and links from one snapshot, including exact legacy replay evidence."""
        if famzoo_transactions and self.transfer_account_id:
            self.resolve_transfer_payee()
        ynab_transactions = [self.famzoo_to_ynab(tx) for tx in famzoo_transactions]
        legacy_ids = [(ynab_tx.import_id, tx.transaction_id)
                      for tx, ynab_tx in zip(famzoo_transactions, ynab_transactions) if tx.use_legacy_import_id]
        legacy = dict(legacy_ids)
        if len(legacy) != len(legacy_ids):
            raise ValueError("Multiple transactions share a YNAB import ID. Review them before syncing.")
        relevant = [tx for tx in ynab_transactions if tx.is_transfer or tx.import_id in legacy]
        if not relevant:
            return SyncPlan(to_create=ynab_transactions)
        earliest = min(date.fromisoformat(tx.date) for tx in relevant)
        existing = self.get_account_transactions(earliest - timedelta(days=MATCH_WINDOW_DAYS))
        return plan_transfer_links(ynab_transactions, existing, self.transfer_account_id,
                                   self.untagged_transfer_claims, legacy)

    def sync_famzoo_transactions(self, famzoo_transactions: list[FamZooTransaction]) -> tuple[int, int, int]:
        plan = self.plan_sync(famzoo_transactions)
        if plan.legacy_holds:
            raise ValueError("Historical replay requires exact YNAB evidence.")
        return self.apply_sync_plan(plan)

    def apply_sync_plan(self, plan: "SyncPlan") -> tuple[int, int, int]:
        self.last_plan = plan
        if len({tx.import_id for tx in plan.to_create}) != len(plan.to_create):
            raise ValueError("Multiple transactions share a YNAB import ID. Review them before syncing.")

        # Claim the transfers the bank feed already imported instead of adding a second pair.
        self.update_transactions(plan.updates())

        result = self.create_transactions(plan.to_create)

        created = len(result.get("transactions", []))
        duplicates = len(result.get("duplicate_import_ids", []))

        return created, duplicates, len(plan.links)


IMPORT_PREFIX = "FZYN:"
MEMO_LIMIT = 200  # the limit this sync already uses for memos it writes
# How far apart the bank feed and FamZoo may date the same transfer (FamZoo posts a day or more later).
MATCH_WINDOW_DAYS = 5


@dataclass
class TransferLink:
    """A FamZoo transfer that YNAB already holds, so it is claimed rather than created."""

    new: YNABTransaction
    existing: dict

    def update(self) -> Optional[dict]:
        """The PATCH body that marks the existing row cleared and tags it with the FamZoo import_id.

        YNAB doesn't let the API set import_id on an existing transaction, so the
        tag goes in the memo. It stops a later FamZoo transfer from claiming the
        same row and keeps re-runs from claiming it twice.
        """
        memo = self.existing.get("memo") or ""
        if f"[{self.new.import_id}]" in memo:
            return None  # linked on an earlier run
        tag = f"[{self.new.import_id}]"
        body = {"id": self.existing["id"]}
        if memo:
            # Never shorten the user's own note; leave it untagged if the tag won't fit.
            if len(memo) + 1 + len(tag) <= MEMO_LIMIT:
                body["memo"] = f"{memo} {tag}"
        else:
            base = (self.new.memo or "")[: MEMO_LIMIT - len(tag) - 1].rstrip()
            body["memo"] = f"{base} {tag}".strip()
        if self.existing.get("cleared") == "uncleared":
            body["cleared"] = "cleared"  # FamZoo has confirmed it; never downgrade a reconciled row
        return body if len(body) > 1 else None

    @property
    def untagged(self) -> bool:
        """True when the memo is too full to hold the link tag (the row is still claimed)."""
        memo = self.existing.get("memo") or ""
        return bool(memo) and f"[{self.new.import_id}]" not in memo and len(memo) + 1 + len(f"[{self.new.import_id}]") > MEMO_LIMIT


@dataclass
class SyncPlan:
    to_create: list[YNABTransaction]
    links: list[TransferLink] = field(default_factory=list)
    legacy_holds: set[str] = field(default_factory=set)

    def updates(self) -> list[dict]:
        return [u for u in (link.update() for link in self.links) if u]


def _is_famzoo_linked(existing: dict) -> bool:
    return (existing.get("import_id") or "").startswith(IMPORT_PREFIX) or IMPORT_PREFIX in (existing.get("memo") or "")


def plan_transfer_links(
    ynab_transactions: list[YNABTransaction], existing: list[dict], transfer_account_id: Optional[str],
    untagged_transfer_claims: Optional[dict[str, str]] = None,
    legacy_replays: Optional[dict[str, str]] = None,
) -> SyncPlan:
    """Pair FamZoo transfers with transfers already in the FamZoo account.

    When the bank feed on the checking account imports a move first, YNAB adds
    the FamZoo side itself. FamZoo's own record of the move (for example
    "Direct Deposit: SCHWAB BANK") arrives days later and must claim that row,
    not create a second transfer pair.

    A row qualifies when it is a live transfer with the same account, the same
    amount and sign, dated within MATCH_WINDOW_DAYS, and no FamZoo import is
    tied to it yet. Each row is claimed at most once. The pairing links as
    many transfers as possible and, among those pairings, keeps dates closest,
    so equal transfers a few days apart never strand one another.
    """
    claims = untagged_transfer_claims or {}
    legacy = legacy_replays or {}
    live = [e for e in existing if not e.get("deleted")]
    present_ids = {e.get("import_id") for e in live if e.get("import_id")}
    links, linked, held = [], set(), set()
    pending = []
    evidence = {}
    for row in live:
        tags = set(re.findall(r"\[(FZYN:[^\[\]]+)\]", row.get("memo") or ""))
        if row.get("id") in claims:
            tags.add(claims[row["id"]])
        evidence[row.get("id")] = tags
    for tx in ynab_transactions:
        if tx.import_id in present_ids:
            continue  # YNAB's import_id dedup covers it
        matches = []
        if tx.is_transfer and transfer_account_id:
            matches = [e for e in live
                       if e.get("transfer_account_id") == transfer_account_id
                       and e.get("amount") == tx.amount
                       and evidence[e.get("id")] == {tx.import_id}]
        if len(matches) == 1:
            already = matches[0]
            links.append(TransferLink(tx, already))
            linked.add(id(tx))
            live = [e for e in live if e["id"] != already["id"]]
        elif tx.import_id in legacy:
            held.add(legacy[tx.import_id])
        elif tx.is_transfer and transfer_account_id:
            if any(tx.import_id in tags for tags in evidence.values()):
                raise ValueError("Existing YNAB transfer link evidence is ambiguous.")
            pending.append(tx)

    candidates = []  # (pending index, live index, day gap)
    for i, tx in enumerate(pending):
        tx_date = date.fromisoformat(tx.date)
        for j, e in enumerate(live):
            if (e.get("transfer_account_id") != transfer_account_id or e.get("amount") != tx.amount
                    or e["id"] in claims or _is_famzoo_linked(e)):
                continue
            gap = abs((date.fromisoformat(e["date"]) - tx_date).days)
            if gap <= MATCH_WINDOW_DAYS:
                candidates.append((i, j, gap))

    for i, j in _match(candidates):
        links.append(TransferLink(pending[i], live[j]))
        linked.add(id(pending[i]))

    to_create = [tx for tx in ynab_transactions if id(tx) not in linked and legacy.get(tx.import_id) not in held]
    return SyncPlan(to_create=to_create, links=links, legacy_holds=held)


def _match(edges: list[tuple[int, int, int]]) -> list[tuple[int, int]]:
    """Maximum matching of minimum total gap over (left, right, gap) edges.

    Successive shortest augmenting paths: each round adds one pair along the
    cheapest path, so the result links the most transfers and, among those
    choices, the smallest total date gap. Inputs are a handful of rows.
    """
    adj: dict[int, list[tuple[int, int]]] = {}
    for left, right, gap in edges:
        adj.setdefault(left, []).append((right, gap))
    match_left: dict[int, int] = {}
    match_right: dict[int, int] = {}
    cost = {(left, right): gap for left, right, gap in edges}
    while True:
        # Bellman-Ford from every free left node over the residual graph.
        dist = {("L", left): 0 for left in adj if left not in match_left}
        prev: dict = {}
        changed = True
        while changed:
            changed = False
            for (side, node), d in list(dist.items()):
                if side == "L":
                    steps = [(("R", r), d + g) for r, g in adj[node] if match_left.get(node) != r]
                elif node in match_right:
                    left = match_right[node]
                    steps = [(("L", left), d - cost[(left, node)])]
                else:
                    steps = []
                for target, nd in steps:
                    if nd < dist.get(target, float("inf")):
                        dist[target], prev[target] = nd, (side, node)
                        changed = True
        free = [(d, node) for (side, node), d in dist.items() if side == "R" and node not in match_right]
        if not free:
            break
        _, right = min(free)
        # Flip the path back to its free start: each R takes the L before it,
        # and that L's old partner becomes the next R to reassign.
        while True:
            left = prev[("R", right)][1]
            match_left[left], match_right[right] = right, left
            if ("L", left) not in prev:
                break
            right = prev[("L", left)][1]
    return sorted(match_left.items())
