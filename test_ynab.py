"""Unit tests for linking FamZoo transfers to ones the bank feed already imported.

Run with:  python -m unittest test_ynab
No test talks to YNAB: the client's HTTP methods are replaced with fakes.
"""
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import requests
from click.testing import CliRunner

from main import cli
from tracker import TransactionTracker

from famzoo import FamZooTransaction
from ynab import MEMO_LIMIT, YNABClient, plan_transfer_links

CHECKING = "acct-checking"
FAMZOO = "acct-famzoo"
OTHER = "acct-savings"


def fz(day, amount, desc, month=11):
    return FamZooTransaction(date=datetime(2026, month, day, 9, 0), description=desc, amount=amount,
                             memo="", transaction_id=f"{day}_{amount}_{desc}", account="***1111")


def existing(tid, day, amount, transfer_account=CHECKING, import_id=None, memo=None, cleared="cleared"):
    return {"id": tid, "date": f"2026-11-{day:02d}", "amount": int(amount * 1000), "memo": memo,
            "import_id": import_id, "cleared": cleared, "transfer_account_id": transfer_account,
            "deleted": False}


class FakeClient(YNABClient):
    """YNABClient with the network replaced by in-memory fakes."""

    def __init__(self, rows):
        super().__init__("token", "budget", FAMZOO, CHECKING)
        self.rows, self.patched, self.created = rows, [], []

    def get_accounts(self):
        return [{"id": CHECKING, "transfer_payee_id": "payee-checking"}]

    def get_account_transactions(self, since):
        return [r for r in self.rows if r["date"] >= since.isoformat()]

    def update_transactions(self, updates):
        self.patched.extend(updates)
        for u in updates:  # apply like YNAB would, so re-runs see the change
            row = next(r for r in self.rows if r["id"] == u["id"])
            row.update({k: v for k, v in u.items() if k != "id"})

    def create_transactions(self, transactions):
        fresh = [t for t in transactions if t.import_id not in {c.import_id for c in self.created}]
        self.created.extend(fresh)
        return {"transactions": fresh,
                "duplicate_import_ids": [t.import_id for t in transactions if t not in fresh]}


DEPOSIT = "Direct Deposit: SCHWAB BANK"


class TransferLinkTests(unittest.TestCase):
    def test_bank_feed_first_claims_existing_transfer_instead_of_duplicating(self):
        # The 2026-11-19 bug: checking's bank import made the pair, FamZoo's record arrives on the 20th.
        row = existing("bank", 19, 2000.0, cleared="uncleared")
        client = FakeClient([row])
        created, dupes, linked = client.sync_famzoo_transactions([fz(20, 2000.0, DEPOSIT)])
        self.assertEqual((created, dupes, linked), (0, 0, 1))
        self.assertEqual(client.created, [])
        patch = client.patched[0]
        self.assertEqual(patch["id"], "bank")
        self.assertEqual(patch["cleared"], "cleared")
        self.assertIn("FZYN:20261120:", patch["memo"])

    def test_rerun_after_link_is_idempotent(self):
        client = FakeClient([existing("bank", 19, 2000.0)])
        client.sync_famzoo_transactions([fz(20, 2000.0, DEPOSIT)])
        client.patched.clear()
        self.assertEqual(client.sync_famzoo_transactions([fz(20, 2000.0, DEPOSIT)]), (0, 0, 1))
        self.assertEqual((client.patched, client.created), ([], []))

    def test_reconciled_row_is_tagged_but_not_downgraded(self):
        client = FakeClient([existing("bank", 19, 2000.0, cleared="reconciled")])
        client.sync_famzoo_transactions([fz(20, 2000.0, DEPOSIT)])
        self.assertNotIn("cleared", client.patched[0])

    def test_famzoo_first_creates_the_transfer(self):
        client = FakeClient([])
        self.assertEqual(client.sync_famzoo_transactions([fz(20, 2000.0, DEPOSIT)]), (1, 0, 0))
        made = client.created[0]
        self.assertEqual((made.payee_id, made.amount), ("payee-checking", 2000000))
        self.assertTrue(made.import_id.startswith("FZYN:20261120:"))
        # A re-run is caught by import_id dedup, and our own row is never "claimed".
        client.rows.append(existing("ours", 20, 2000.0, import_id=made.import_id))
        self.assertEqual(client.sync_famzoo_transactions([fz(20, 2000.0, DEPOSIT)]), (0, 1, 0))
        self.assertEqual(client.patched, [])

    def test_famzoo_to_checking_direction_matches_outflow_only(self):
        rows = [existing("in", 19, 300.0), existing("out", 19, -300.0)]
        client = FakeClient(rows)
        client.sync_famzoo_transactions([fz(20, -300.0, "Transfer to Family Account for Parent:")])
        self.assertEqual([p["id"] for p in client.patched], ["out"])

    def test_ordinary_purchase_is_unchanged(self):
        client = FakeClient([existing("bank", 19, -42.5)])
        self.assertEqual(client.sync_famzoo_transactions([fz(19, -42.5, "SOME STORE SEATTLE WA")]), (1, 0, 0))
        made = client.created[0]
        self.assertEqual((made.payee_name, made.payee_id, made.is_transfer), ("Some Store", None, False))
        self.assertEqual(client.patched, [])

    def test_two_equal_transfers_on_nearby_dates_pair_one_to_one(self):
        rows = [existing("b1", 3, 500.0), existing("b2", 6, 500.0)]
        client = FakeClient(rows)
        result = client.sync_famzoo_transactions([fz(4, 500.0, DEPOSIT), fz(7, 500.0, DEPOSIT)])
        self.assertEqual(result, (0, 0, 2))
        by_row = {p["id"]: p["memo"] for p in client.patched}
        self.assertIn("FZYN:20261104:", by_row["b1"])
        self.assertIn("FZYN:20261107:", by_row["b2"])

    def test_closest_first_would_strand_a_transfer_but_both_link(self):
        # Greptile's case: closest-pair-first links 5->6 and leaves 10 with nothing in range.
        client = FakeClient([existing("b1", 1, 500.0), existing("b6", 6, 500.0)])
        self.assertEqual(client.sync_famzoo_transactions([fz(5, 500.0, DEPOSIT), fz(10, 500.0, DEPOSIT)]),
                         (0, 0, 2))
        by_row = {p["id"]: p["memo"] for p in client.patched}
        self.assertIn("FZYN:20261105:", by_row["b1"])
        self.assertIn("FZYN:20261110:", by_row["b6"])

    def test_single_transfer_prefers_the_closest_row(self):
        client = FakeClient([existing("far", 1, 500.0), existing("near", 5, 500.0)])
        client.sync_famzoo_transactions([fz(5, 500.0, DEPOSIT)])
        self.assertEqual([p["id"] for p in client.patched], ["near"])

    def test_existing_memo_is_kept_whole(self):
        client = FakeClient([existing("bank", 19, 2000.0, memo="Holiday money")])
        client.sync_famzoo_transactions([fz(20, 2000.0, DEPOSIT)])
        self.assertTrue(client.patched[0]["memo"].startswith("Holiday money [FZYN:20261120:"))

    def test_tag_exactly_fits_memo_limit(self):
        row = existing("bank", 19, 2000.0)
        client = FakeClient([row])
        txn = fz(20, 2000.0, DEPOSIT)
        client.resolve_transfer_payee()
        tag_length = len(client.famzoo_to_ynab(txn).import_id) + 3
        row["memo"] = "x" * (MEMO_LIMIT - tag_length)
        self.assertEqual(client.sync_famzoo_transactions([txn]), (0, 0, 1))
        self.assertEqual(len(row["memo"]), MEMO_LIMIT)
        self.assertFalse(client.last_plan.links[0].untagged)

    def test_full_memo_is_not_truncated(self):
        note = "x" * 195
        client = FakeClient([existing("bank", 19, 2000.0, memo=note, cleared="uncleared")])
        self.assertEqual(client.sync_famzoo_transactions([fz(20, 2000.0, DEPOSIT)]), (0, 0, 1))
        self.assertEqual(client.patched, [{"id": "bank", "cleared": "cleared"}])
        self.assertTrue(client.last_plan.links[0].untagged)

    def test_cli_imports_unrelated_rows_without_marking_settlement_holds(self):
        first = fz(20, -20.0, "STORE SEATTLE USA")
        replacement = fz(20, -20.0, "STORE SEATTLE WA")
        distinct = fz(20, -20.0, "STORE SEATTLE WA")
        distinct.transaction_id = "second-store-charge"
        unrelated = fz(21, -10.0, "OTHER STORE")
        config = SimpleNamespace(famzoo_account_names=["test-card"], ynab_api_token="stub",
                                 ynab_budget_id="budget", ynab_account_id=FAMZOO,
                                 ynab_transfer_account_id=CHECKING)
        client = FakeClient([])
        client.test_connection = lambda **kwargs: True
        with CliRunner().isolated_filesystem(), patch("main.Config.from_env", return_value=config), \
             patch("main.fetch_transactions", return_value=([replacement, distinct, unrelated], [])), \
             patch("main.YNABClient", return_value=client):
            TransactionTracker().mark_imported([first])
            result = CliRunner().invoke(cli, ["sync"])
            self.assertEqual(result.exit_code, 1, result.output)
            self.assertIn("Held 2 ambiguous settled purchases for review", result.output)
            self.assertEqual([t.amount for t in client.created], [-10000])
            self.assertEqual(TransactionTracker().state.imported_transaction_ids,
                             [first.transaction_id, unrelated.transaction_id])

    def test_bound_destination_rejects_mismatch_before_source_access(self):
        config = SimpleNamespace(ynab_budget_id="verified", ynab_account_id=FAMZOO)
        with CliRunner().isolated_filesystem(), patch("main.Config.from_env", return_value=config), \
             patch("main.fetch_transactions") as fetch, patch("main.YNABClient") as client:
            tracker = TransactionTracker()
            tracker.mark_imported([fz(20, 2000.0, DEPOSIT)])
            prior = tracker.state.imported_transaction_ids.copy()
            runner = CliRunner()
            args = ["bind-destination", "--budget-id", "verified", "--account-id", FAMZOO]
            self.assertEqual(runner.invoke(cli, args).exit_code, 0)
            self.assertEqual(TransactionTracker().state.imported_transaction_ids, prior)
            config.ynab_budget_id = "other"
            result = runner.invoke(cli, ["sync"])
            self.assertEqual(result.exit_code, 1, result.output)
            self.assertIn("bound to a different YNAB destination", result.output)
            fetch.assert_not_called()
            client.assert_not_called()
            self.assertEqual(TransactionTracker().state.imported_transaction_ids, prior)
            tracker = TransactionTracker()
            tracker.reset()
            self.assertEqual(tracker.state.destination, ["verified", FAMZOO])

    def test_opt_in_transfer_review_holds_late_leg_not_unrelated_purchase(self):
        out = fz(20, -20, "Transfer to Kids Spending for Sam:")
        late = fz(20, 20, "Transfer from Kids Spending for Alex:")
        late.account = "***2222"
        unrelated = fz(21, -10.0, "OTHER STORE")
        config = SimpleNamespace(famzoo_account_names=["test-card"], ynab_api_token="stub",
                                 ynab_budget_id="budget", ynab_account_id=FAMZOO,
                                 ynab_transfer_account_id=CHECKING)
        client = FakeClient([])
        client.test_connection = lambda **kwargs: True
        with CliRunner().isolated_filesystem(), patch("main.Config.from_env", return_value=config), \
             patch("main.fetch_transactions", return_value=([out, late, unrelated], [])), \
             patch("main.YNABClient", return_value=client):
            TransactionTracker().mark_imported([out])
            result = CliRunner().invoke(cli, ["sync", "--hold-unverified-transfers"])
            self.assertEqual(result.exit_code, 1, result.output)
            self.assertIn("Held 1 unverified transfer legs for review", result.output)
            self.assertEqual([t.amount for t in client.created], [-10000])
            self.assertEqual(TransactionTracker().state.imported_transaction_ids,
                             [out.transaction_id, unrelated.transaction_id])

    def test_cli_preview_does_not_create_or_rewrite_state(self):
        config = SimpleNamespace(famzoo_account_names=["test-card"], ynab_api_token="stub",
                                 ynab_budget_id="budget", ynab_account_id=FAMZOO,
                                 ynab_transfer_account_id=CHECKING)
        row = existing("bank", 19, 2000.0, cleared="uncleared")
        client = FakeClient([row])
        client.test_connection = lambda **kwargs: True
        with CliRunner().isolated_filesystem(), patch("main.Config.from_env", return_value=config), \
             patch("main.fetch_transactions", return_value=([fz(20, 2000.0, DEPOSIT)], [])), \
             patch("main.YNABClient", return_value=client):
            path = Path(".famzoo_sync_state.json")
            result = CliRunner().invoke(cli, ["sync", "--dry-run"])
            self.assertEqual(result.exit_code, 0, result.output)
            self.assertIn("Would link", result.output)
            self.assertFalse(path.exists())
            path.write_text('{"imported_transaction_ids": []}\n')
            before = path.read_bytes()
            result = CliRunner().invoke(cli, ["sync", "--dry-run"])
            self.assertEqual(result.exit_code, 0, result.output)
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual((client.created, client.patched), ([], []))
            self.assertEqual((row["cleared"], row["memo"]), ("uncleared", None))

    def test_cli_keeps_a_full_memo_claim_across_runs(self):
        for memo in ("x" * 195, "taggable"):
            with self.subTest(memo=memo), CliRunner().isolated_filesystem():
                row = existing("bank", 19, 2000.0, memo=memo, cleared="reconciled")
                clients = []

                def make_client(**kwargs):
                    client = FakeClient([row])
                    client.untagged_transfer_claims = kwargs.get("untagged_transfer_claims", {})
                    client.test_connection = lambda **kwargs: True
                    clients.append(client)
                    return client

                config = SimpleNamespace(famzoo_account_names=["test-card"], ynab_api_token="stub",
                                         ynab_budget_id="budget", ynab_account_id=FAMZOO,
                                         ynab_transfer_account_id=CHECKING)
                first, second = fz(20, 2000.0, DEPOSIT), fz(21, 2000.0, DEPOSIT)
                with patch("main.Config.from_env", return_value=config), \
                     patch("main.fetch_transactions", side_effect=[([first], []), ([first, second], [])]), \
                     patch("main.YNABClient", side_effect=make_client):
                    for _ in range(2):
                        result = CliRunner().invoke(cli, ["sync"])
                        self.assertEqual(result.exit_code, 0, result.output)

                self.assertEqual(clients[0].created, [])
                self.assertEqual([t.date for t in clients[1].created], ["2026-11-21"])
                self.assertEqual(clients[1].patched, [])
                self.assertEqual(row["cleared"], "reconciled")
                if len(memo) == 195:
                    self.assertEqual(row["memo"], memo)
                else:
                    self.assertTrue(row["memo"].startswith(memo + " [FZYN:"))

    def test_second_transfer_without_bank_row_is_created_not_overmatched(self):
        client = FakeClient([existing("b1", 3, 500.0)])
        self.assertEqual(client.sync_famzoo_transactions([fz(4, 500.0, DEPOSIT), fz(6, 500.0, DEPOSIT)]),
                         (1, 0, 1))
        self.assertEqual(client.created[0].date, "2026-11-06")
        # Next day a third equal transfer must not steal the row the first one claimed.
        client.patched.clear()
        self.assertEqual(client.sync_famzoo_transactions([fz(5, 500.0, "Direct Deposit: SCHWAB BANK ")]),
                         (1, 0, 0))
        self.assertEqual(client.patched, [])

    def test_window_boundary(self):
        for day, expected in ((15, (0, 0, 1)), (14, (1, 0, 0)),
                              (25, (0, 0, 1)), (26, (1, 0, 0))):
            with self.subTest(day=day):
                client = FakeClient([existing("bank", day, 2000.0)])
                self.assertEqual(client.sync_famzoo_transactions([fz(20, 2000.0, DEPOSIT)]), expected)

    def test_rows_outside_window_other_accounts_or_other_amounts_are_ignored(self):
        rows = [existing("old", 13, 2000.0), existing("savings", 19, 2000.0, transfer_account=OTHER),
                existing("amount", 19, 2000.01), dict(existing("gone", 19, 2000.0), deleted=True),
                existing("tagged", 19, 2000.0, memo="moved [FZYN:20261118:abcdef0123456789]")]
        client = FakeClient(rows)
        self.assertEqual(client.sync_famzoo_transactions([fz(20, 2000.0, DEPOSIT)]), (1, 0, 0))
        self.assertEqual(client.patched, [])

    def test_plan_without_transfer_account_creates_everything(self):
        client = FakeClient([])
        client.transfer_account_id = None
        tx = client.famzoo_to_ynab(fz(20, 2000.0, DEPOSIT))
        plan = plan_transfer_links([tx], [existing("bank", 19, 2000.0)], None)
        self.assertEqual((plan.to_create, plan.links), ([tx], []))


class RequestDeadlineTests(unittest.TestCase):
    def test_all_ynab_verbs_have_connect_and_read_deadlines(self):
        client = YNABClient("synthetic-token", "synthetic-budget", "synthetic-account")
        with patch.object(client.session, "request") as request:
            request.return_value.status_code = 200
            request.return_value.json.return_value = {"data": {}}
            for method in ("GET", "POST", "PATCH"):
                client._make_request(method, "/synthetic")
                request.assert_called_with(method, f"{client.BASE_URL}/synthetic", json=None,
                                           timeout=(10, 30), allow_redirects=False)

    def test_post_send_reset_retries_with_same_import_id_and_one_remote_row(self):
        tx = fz(20, -5, "SYNTHETIC MERCHANT")
        config = SimpleNamespace(famzoo_account_names=["synthetic-card"], ynab_api_token="synthetic-token",
                                 ynab_budget_id="synthetic-budget", ynab_account_id="synthetic-account",
                                 ynab_transfer_account_id=None)
        remote = {}
        posts = []

        def fake_request(method, url, *, json, timeout, allow_redirects):
            self.assertEqual(timeout, (10, 30))
            self.assertFalse(allow_redirects)
            if method == "GET":
                return SimpleNamespace(status_code=200, json=lambda: {"data": {}})
            self.assertEqual(method, "POST")
            [row] = json["transactions"]
            key = (url, row["account_id"], row["import_id"])
            posts.append(key)
            if key not in remote:
                remote[key] = row
                # Simulate acceptance by YNAB before its response is lost.
                raise requests.ConnectionError(ConnectionResetError(54, "synthetic reset"))
            return SimpleNamespace(status_code=201, json=lambda: {
                "data": {"transactions": [], "duplicate_import_ids": [row["import_id"]]}
            })

        runner = CliRunner()
        with runner.isolated_filesystem(), patch("main.Config.from_env", return_value=config), \
             patch("main.fetch_transactions", return_value=([tx], [tx.account])), \
             patch("requests.Session.request", side_effect=fake_request):
            prior = fz(19, -4, "OTHER SYNTHETIC MERCHANT")
            tracker = TransactionTracker()
            tracker.set_first_sync_date(datetime(2026, 11, 1))
            tracker.mark_imported([prior])
            before = Path(tracker.state_file).read_bytes()

            failure = runner.invoke(cli, ["sync"])
            self.assertEqual(failure.exit_code, 1, failure.output)
            self.assertIn("YNAB connection failed. The write outcome is unknown.", failure.output)
            self.assertEqual(len(posts), 1)
            self.assertEqual(Path(tracker.state_file).read_bytes(), before)

            retry = runner.invoke(cli, ["sync"])
            self.assertEqual(retry.exit_code, 0, retry.output)
            self.assertIn("Created 0 new transactions", retry.output)
            self.assertIn("Skipped 1 duplicate transactions", retry.output)
            self.assertEqual(len(posts), 2)
            self.assertEqual(posts[0], posts[1])
            self.assertEqual(len(remote), 1)
            state = TransactionTracker().state
            self.assertEqual(state.imported_transaction_ids, [prior.transaction_id, tx.transaction_id])
            self.assertEqual(len(state.imported_settle_keys), 2)

            next_run = runner.invoke(cli, ["sync"])
            self.assertEqual(next_run.exit_code, 0, next_run.output)
            self.assertIn("No new transactions to sync", next_run.output)
            self.assertEqual(len(posts), 2)


    def test_create_replies_require_each_import_id_exactly_once(self):
        client = YNABClient("synthetic-token", "synthetic-budget", "synthetic-account")
        batch = [client.famzoo_to_ynab(fz(20, -5, "SYNTHETIC FIRST")),
                 client.famzoo_to_ynab(fz(21, -7, "SYNTHETIC SECOND"))]
        first, second = [tx.import_id for tx in batch]
        created, duplicate = {"import_id": first}, second
        for result in ({}, {"transactions": [created]}, {"duplicate_import_ids": [second, second]},
                       {"transactions": [created], "duplicate_import_ids": ["unexpected"]},
                       {"transactions": [{"id": "internal-id"}], "duplicate_import_ids": [second]},
                       {"transactions": [created], "duplicate_import_ids": second}):
            with self.subTest(result=result), patch.object(client, "_make_request", return_value={"data": result}):
                with self.assertRaisesRegex(ValueError, "did not acknowledge every submitted import ID"):
                    client.create_transactions(batch)
        result = {"transactions": [created], "duplicate_import_ids": [duplicate]}
        with patch.object(client, "_make_request", return_value={"data": result}):
            self.assertEqual(client.create_transactions(batch), result)

    def test_partial_create_reply_does_not_persist_imports_or_settlements(self):
        pending = fz(19, -4, "TEST SHOP SEATTLE USA")
        settled = fz(19, -4, "TEST SHOP SEATTLE WA")
        first, second = fz(20, -5, "SYNTHETIC FIRST"), fz(21, -7, "SYNTHETIC SECOND")
        config = SimpleNamespace(famzoo_account_names=["synthetic-card"], ynab_api_token="synthetic-token",
                                 ynab_budget_id="synthetic-budget", ynab_account_id="synthetic-account",
                                 ynab_transfer_account_id=None)
        client = YNABClient("synthetic-token", "synthetic-budget", "synthetic-account")
        known = client.famzoo_to_ynab(first).import_id
        later = client.famzoo_to_ynab(second).import_id

        runner = CliRunner()
        with runner.isolated_filesystem(), patch("main.Config.from_env", return_value=config), \
             patch("main.fetch_transactions", return_value=([settled, first, second], [pending.account])), \
             patch.object(YNABClient, "_make_request", side_effect=[
                 {"data": {}}, {"data": {"transactions": [{"import_id": known}]}},
                 {"data": {}}, {"data": {"transactions": [{"import_id": later}], "duplicate_import_ids": [known]}},
             ]) as request:
            tracker = TransactionTracker()
            tracker.set_first_sync_date(datetime(2026, 11, 1))
            tracker.mark_imported([pending])
            before = Path(tracker.state_file).read_bytes()
            failure = runner.invoke(cli, ["sync"])
            self.assertEqual(failure.exit_code, 1, failure.output)
            self.assertIn("did not acknowledge every submitted import ID", failure.output)
            self.assertEqual(Path(tracker.state_file).read_bytes(), before)

            retry = runner.invoke(cli, ["sync"])
            self.assertEqual(retry.exit_code, 0, retry.output)
            self.assertEqual(request.call_args_list[1], request.call_args_list[3])
            self.assertIn("Recognized 1 previously imported settled charges", retry.output)
            state = TransactionTracker().state
            self.assertEqual(state.imported_transaction_ids,
                             [pending.transaction_id, settled.transaction_id, first.transaction_id, second.transaction_id])
            self.assertEqual(state.total_imported, 3)
            self.assertEqual(len(state.imported_settle_keys), 3)


    def test_duplicate_ids_in_create_plan_stop_before_any_write(self):
        client = YNABClient("synthetic-token", "synthetic-budget", "synthetic-account")
        first, second = fz(20, -5, "DUPLICATE SYNTHETIC MERCHANT"), fz(20, -5, "DUPLICATE SYNTHETIC MERCHANT")
        second.transaction_id += "_2222"
        second.account = "***2222"
        with patch.object(client, "_make_request") as request:
            with self.assertRaisesRegex(ValueError, "share a YNAB import ID"):
                client.sync_famzoo_transactions([first, second])
            request.assert_not_called()

    def test_no_write_needed_still_persists_legacy_settle_seed(self):
        tx = fz(20, -5, "SYNTHETIC MERCHANT")
        config = SimpleNamespace(famzoo_account_names=["synthetic-card"],
                                 ynab_budget_id="synthetic-budget", ynab_account_id="synthetic-account")
        runner = CliRunner()
        with runner.isolated_filesystem(), patch("main.Config.from_env", return_value=config), \
             patch("main.fetch_transactions", return_value=([tx], [tx.account])), \
             patch("main.YNABClient", side_effect=AssertionError("unexpected YNAB access")):
            tracker = TransactionTracker()
            tracker.set_first_sync_date(datetime(2026, 11, 1))
            tracker.mark_imported([tx])
            tracker.state.imported_settle_keys = None
            tracker.save()
            result = runner.invoke(cli, ["sync"])
            self.assertEqual(result.exit_code, 0, result.output)
            self.assertEqual(len(TransactionTracker().state.imported_settle_keys), 1)


    def test_card_scoped_ids_survive_later_arrival_and_legacy_owner_keeps_its_id(self):
        def purchase(source=None, label="Example Card 1111"):
            item = fz(20, -5, "SYNTHETIC PURCHASE")
            item.account = label
            if source:
                item.identify_source(source, legacy_card_unique=True)
            return item

        config = SimpleNamespace(famzoo_account_names=["synthetic-card"], ynab_api_token="synthetic-token",
                                 ynab_budget_id="synthetic-budget", ynab_account_id="synthetic-account",
                                 ynab_transfer_account_id=None)
        client = YNABClient("synthetic-token", "synthetic-budget", "synthetic-account")
        historical_import_id = client.famzoo_to_ynab(purchase()).import_id
        for legacy in (False, True):
            with self.subTest(legacy=legacy), CliRunner().isolated_filesystem(), \
                 patch("main.Config.from_env", return_value=config), \
                 patch("main.fetch_transactions", side_effect=[
                     ([purchase("card-a")], []),
                     ([purchase("card-b", "Example Card 2222"), purchase("card-a", "Renamed 1111")], []),
                     ([purchase("card-b", "Example Card 2222"), purchase("card-a", "Renamed 1111")], []),
                 ]), patch.object(YNABClient, "_make_request") as request:
                remote = {historical_import_id} if legacy else set()

                def acknowledge(method, endpoint, data=None):
                    if method == "GET":
                        return {"data": {"transactions": [{"import_id": identity} for identity in remote]}}
                    created, duplicates = [], []
                    for row in data["transactions"]:
                        import_id = row["import_id"]
                        self.assertLessEqual(len(import_id), 36)
                        if import_id in remote:
                            duplicates.append(import_id)
                        else:
                            remote.add(import_id)
                            created.append({"import_id": import_id})
                    return {"data": {"transactions": created, "duplicate_import_ids": duplicates}}

                request.side_effect = acknowledge
                if legacy:
                    TransactionTracker().mark_imported([purchase()])
                runner = CliRunner()
                for command in (["sync"], ["sync"], ["sync", "--force"]):
                    result = runner.invoke(cli, command)
                    self.assertEqual(result.exit_code, 0, result.output)
                self.assertEqual(len(remote), 2)
                self.assertEqual(len(TransactionTracker().state.imported_transaction_ids), 2)
                self.assertEqual(historical_import_id in remote, legacy)
                if legacy:
                    tracker = TransactionTracker()
                    tracker.reset()
                    owner = purchase("card-a", "Renamed 1111")
                    newcomer = purchase("card-b", "Example Card 2222")
                    tracker = TransactionTracker()
                    self.assertEqual(tracker.split_new_transactions([owner, newcomer]), ([owner, newcomer], []))
                    self.assertEqual(client.famzoo_to_ynab(owner).import_id, historical_import_id)

    def test_retry_after_failed_legacy_seed_and_settlement_never_creates_old_charge(self):
        for scoped in (False, True):
            with self.subTest(scoped=scoped), CliRunner().isolated_filesystem():
                pending = fz(19, -4, "TEST SHOP SEATTLE USA")
                after = fz(19, -4, "TEST SHOP SEATTLE WA")
                unrelated = fz(20, -5, "SYNTHETIC PURCHASE")
                tracker = TransactionTracker()
                tracker.set_first_sync_date(datetime(2026, 11, 1))
                tracker.mark_imported([pending])
                old_id = pending.transaction_id
                tracker.state.imported_settle_keys = None
                tracker.save()
                if scoped:
                    for item in (pending, after, unrelated):
                        item.identify_source("card-a", legacy_card_unique=True)
                config = SimpleNamespace(famzoo_account_names=["synthetic-card"], ynab_api_token="synthetic-token",
                                         ynab_budget_id="synthetic-budget", ynab_account_id="synthetic-account",
                                         ynab_transfer_account_id=None)
                client = YNABClient("synthetic-token", "synthetic-budget", "synthetic-account")
                unrelated_id = client.famzoo_to_ynab(unrelated).import_id
                with patch("main.Config.from_env", return_value=config), \
                     patch("main.fetch_transactions", side_effect=[([pending, unrelated], []), ([after, unrelated], [])]), \
                     patch.object(YNABClient, "_make_request", side_effect=[
                         {"data": {}}, ValueError("YNAB connection failed. The write outcome is unknown."),
                         {"data": {}}, {"data": {"transactions": [{"import_id": unrelated_id}]}},
                     ]) as request:
                    runner = CliRunner()
                    failure = runner.invoke(cli, ["sync"])
                    self.assertEqual(failure.exit_code, 1, failure.output)
                    state = TransactionTracker().state
                    self.assertEqual(state.imported_transaction_ids, [old_id])
                    self.assertTrue(state.unresolved_legacy_keys if scoped else state.imported_settle_keys)
                    retry = runner.invoke(cli, ["sync"])
                    self.assertEqual(retry.exit_code, int(scoped), retry.output)
                    if scoped:
                        self.assertIn("unverified legacy card identity", retry.output)
                    [row] = request.call_args.args[2]["transactions"]
                    self.assertEqual(row["import_id"], unrelated_id)


    def test_reconcile_legacy_settlement_allows_following_sync_without_ynab_write(self):
        pending = fz(19, -4, "TEST SHOP SEATTLE USA")
        before_cutover = fz(19, -4, "TEST SHOP SEATTLE WA")
        config = SimpleNamespace(famzoo_account_names=["synthetic-card"], ynab_account_id="synthetic-account",
                                 ynab_budget_id="synthetic-budget")
        runner = CliRunner()
        with runner.isolated_filesystem(), patch("main.Config.from_env", return_value=config), \
             patch("main.fetch_transactions") as fetch, patch("main.YNABClient",
                  side_effect=AssertionError("unexpected YNAB access")):
            def fresh_fetch(*args):
                from copy import deepcopy
                tx = deepcopy(before_cutover)
                tx.identify_source("1111", legacy_card_unique=True)
                return [tx], [tx.account]

            fetch.side_effect = fresh_fetch
            tracker = TransactionTracker()
            tracker.mark_imported([pending])
            original = Path(tracker.state_file).read_bytes()
            listing = runner.invoke(cli, ["reconcile-legacy"])
            self.assertEqual(listing.exit_code, 0, listing.output)
            self.assertEqual(Path(tracker.state_file).read_bytes(), original)
            token = listing.output.split(" | ")[0]
            invalid = runner.invoke(cli, ["reconcile-legacy", "--already-accounted", "wrong-token"])
            self.assertEqual(invalid.exit_code, 1, invalid.output)
            self.assertEqual(Path(tracker.state_file).read_bytes(), original)
            resolved = runner.invoke(cli, ["reconcile-legacy", "--already-accounted", token])
            self.assertEqual(resolved.exit_code, 0, resolved.output)
            self.assertEqual(TransactionTracker().state.total_imported, 1)
            result = runner.invoke(cli, ["sync"])
            self.assertEqual(result.exit_code, 0, result.output)
            self.assertIn("No new transactions", result.output)

    def test_reset_replays_verified_legacy_id_and_accepts_original_duplicate_ack(self):
        from copy import deepcopy

        old = fz(20, -5, "SYNTHETIC PURCHASE")
        receiver = YNABClient("synthetic-token", "synthetic-budget", "synthetic-account")
        original_id = receiver.famzoo_to_ynab(old).import_id
        config = SimpleNamespace(famzoo_account_names=["synthetic-card"], ynab_account_id="synthetic-account",
                                 ynab_budget_id="synthetic-budget", ynab_api_token="synthetic-token",
                                 ynab_transfer_account_id=None)
        runner = CliRunner()
        with runner.isolated_filesystem(), patch("main.Config.from_env", return_value=config), \
             patch("main.fetch_transactions") as fetch, patch.object(YNABClient, "_make_request",
                 side_effect=[{"data": {}}, {"data": {"transactions": [{"import_id": original_id}]}},
                              {"data": {"duplicate_import_ids": [original_id]}}]) as request:
            tracker = TransactionTracker()
            tracker.set_first_sync_date(datetime(2024, 1, 1))
            tracker.mark_imported([old])

            def fresh_fetch(*args):
                item = deepcopy(old)
                item.identify_source("1111", legacy_card_unique=True)
                return [item], [item.account]

            fetch.side_effect = fresh_fetch
            self.assertEqual(runner.invoke(cli, ["reset", "--yes"]).exit_code, 0)
            self.assertEqual(TransactionTracker().state.imported_transaction_ids, [])
            self.assertEqual(TransactionTracker().state.first_sync_date, "2024-01-01")
            result = runner.invoke(cli, ["sync"])
            self.assertEqual(result.exit_code, 0, result.output)
            self.assertIn("Skipped 1 duplicate transactions", result.output)
            [row] = request.call_args.args[2]["transactions"]
            self.assertEqual(row["import_id"], original_id)
            self.assertEqual(TransactionTracker().state.replay_transaction_ids, [])


    def test_reset_and_force_hold_pre_upgrade_settled_alias_without_exact_ynab_id(self):
        config = SimpleNamespace(famzoo_account_names=["synthetic-card"], ynab_account_id="synthetic-account",
                                 ynab_budget_id="synthetic-budget", ynab_api_token="synthetic-token",
                                 ynab_transfer_account_id=None)
        pending = fz(20, -5, "SYNTHETIC SHOP SEATTLE USA")
        alias = fz(20, -5, "SYNTHETIC SHOP SEATTLE WA")
        client = YNABClient("synthetic-token", "synthetic-budget", "synthetic-account")
        pending_id = client.famzoo_to_ynab(pending).import_id
        runner = CliRunner()

        def export_alias(*args):
            resolved = fz(20, -5, "SYNTHETIC SHOP SEATTLE WA")
            resolved.identify_source("1111", legacy_card_unique=True)
            return [resolved], [resolved.account]

        for command in (["sync"], ["sync", "--force"]):
            with self.subTest(command=command), runner.isolated_filesystem(), \
                 patch("main.Config.from_env", return_value=config), \
                 patch("main.fetch_transactions", side_effect=export_alias), \
                 patch.object(YNABClient, "_make_request", side_effect=[
                     {"data": {}}, {"data": {"transactions": [{"import_id": pending_id}]}},
                 ]) as request:
                tracker = TransactionTracker()
                tracker.mark_imported([pending])
                tracker.mark_imported([alias], resettled=True)
                tracker.state.resettled_transaction_ids = []  # State written before aliases were tracked.
                tracker.save()
                if command == ["sync"]:
                    self.assertEqual(runner.invoke(cli, ["reset", "--yes"]).exit_code, 0)
                result = runner.invoke(cli, command)
                self.assertEqual(result.exit_code, 1, result.output)
                self.assertIn("unverified legacy card identity", result.output)
                self.assertEqual([call.args[0] for call in request.call_args_list], ["GET", "GET"])

    def test_carried_history_requires_binding_and_keeps_two_distinct_copies_per_card(self):
        from copy import deepcopy

        config = SimpleNamespace(famzoo_account_names=["synthetic-card"], ynab_account_id="synthetic-account",
                                 ynab_budget_id="synthetic-budget", ynab_api_token="synthetic-token",
                                 ynab_transfer_account_id=None)
        client = YNABClient("synthetic-token", "synthetic-budget", "synthetic-account")
        remote = set()
        runner = CliRunner()

        def purchases(suffix):
            rows = []
            for day in (20, 21):
                tx = fz(day, -5, "SYNTHETIC PURCHASE")
                tx.account = f"Example {suffix}"
                tx.identify_source(suffix, legacy_card_unique=True)
                rows.append(tx)
            return rows

        first, second, replacement = purchases("1111"), purchases("2222"), purchases("3333")
        original = {client.famzoo_to_ynab(tx).import_id for tx in first + second}

        def respond(method, endpoint, data=None):
            if method == "GET":
                return {"data": {}}
            self.assertEqual(method, "POST")
            created = []
            for row in data["transactions"]:
                self.assertNotIn(row["import_id"], remote)
                remote.add(row["import_id"])
                created.append({"import_id": row["import_id"]})
            return {"data": {"transactions": created}}

        with runner.isolated_filesystem(), patch("main.Config.from_env", return_value=config), \
             patch("main.fetch_transactions", side_effect=[
                 (deepcopy(first + second), ["Example 1111", "Example 2222"]),
                 (deepcopy(replacement + second), ["Example 3333", "Example 2222"]),
                 (deepcopy(replacement + second), ["Example 3333", "Example 2222"]),
                 (deepcopy(replacement + second), ["Example 3333", "Example 2222"]),
             ]), patch.object(YNABClient, "_make_request", side_effect=respond) as request:
            initial = runner.invoke(cli, ["sync"])
            self.assertEqual(initial.exit_code, 0, initial.output)
            self.assertEqual(remote, original)
            self.assertEqual(len(remote), 4)
            before = Path(TransactionTracker.DEFAULT_STATE_FILE).read_bytes()
            blocked = runner.invoke(cli, ["sync"])
            self.assertEqual(blocked.exit_code, 1, blocked.output)
            self.assertIn("Verify and bind the replacement", blocked.output)
            self.assertEqual(Path(TransactionTracker.DEFAULT_STATE_FILE).read_bytes(), before)
            self.assertEqual(request.call_count, 2)

            bound = runner.invoke(cli, ["bind-card-replacement", "--previous-suffix", "1111",
                                        "--replacement-suffix", "3333"])
            self.assertEqual(bound.exit_code, 0, bound.output)
            retry = runner.invoke(cli, ["sync"])
            self.assertEqual(retry.exit_code, 0, retry.output)
            self.assertIn("No new transactions", retry.output)
            self.assertEqual(request.call_count, 2)
            self.assertEqual(remote, original)

    def test_legacy_bank_feed_links_survive_reset_and_force_without_creates(self):
        for command in (["sync"], ["sync", "--force"]):
            for evidence in ("memo", "claim"):
                with self.subTest(command=command, evidence=evidence), CliRunner().isolated_filesystem():
                    old = fz(20, 40, "Direct Deposit: SYNTHETIC BANK")
                    tracker = TransactionTracker()
                    tracker.mark_imported([old])
                    client = FakeClient([])
                    client.test_connection = lambda **kwargs: True
                    legacy_id = client.famzoo_to_ynab(old).import_id
                    memo = f"[{legacy_id}]" if evidence == "memo" else "x" * MEMO_LIMIT
                    client.rows = [existing("bank-row", 19, 40, memo=memo)]
                    if evidence == "claim":
                        tracker.state.untagged_transfer_claims = {"bank-row": legacy_id}
                        tracker.save()
                        client.untagged_transfer_claims = tracker.state.untagged_transfer_claims
                    runner = CliRunner()
                    if command == ["sync"]:
                        self.assertEqual(runner.invoke(cli, ["reset", "--yes"]).exit_code, 0)
                    old.identify_source("1111", legacy_card_unique=True)
                    config = SimpleNamespace(famzoo_account_names=["synthetic-card"], ynab_account_id=FAMZOO,
                                             ynab_budget_id="budget", ynab_api_token="synthetic",
                                             ynab_transfer_account_id=CHECKING)
                    with (
                        patch("main.Config.from_env", return_value=config),
                        patch("main.fetch_transactions", return_value=([old], [old.account])),
                        patch("main.YNABClient", return_value=client),
                    ):
                        result = runner.invoke(cli, command)
                    self.assertEqual(result.exit_code, 0, result.output)
                    self.assertIn("Linked 1 transfers", result.output)
                    self.assertEqual((client.created, client.patched), ([], []))
                    self.assertEqual(len(client.rows), 1)
                    self.assertEqual(TransactionTracker().state.replay_transaction_ids, [])

    def test_legacy_transfer_requires_exact_nonconflicting_link_evidence(self):
        tx = fz(20, 40, "Direct Deposit: SYNTHETIC BANK")
        tx.use_legacy_import_id = True
        client = FakeClient([])
        legacy_id = client.famzoo_to_ynab(tx).import_id
        valid = existing("bank-row", 19, 40, memo=f"[{legacy_id}]")
        for rows, claims in (
            ([existing("bank-row", 19, 40, memo=f"prefix {legacy_id}")], {}),
            ([dict(valid, deleted=True)], {}),
            ([dict(valid, transfer_account_id=OTHER)], {}),
            ([dict(valid, amount=100)], {}),
            ([valid, dict(valid, id="second-row")], {}),
            ([valid], {"bank-row": "FZYN:20261120:unrelated"}),
        ):
            with self.subTest(rows=rows, claims=claims):
                client.rows = rows
                client.untagged_transfer_claims = claims
                plan = client.plan_sync([tx])
                self.assertEqual(plan.legacy_holds, {tx.transaction_id})
                self.assertEqual((plan.to_create, plan.links), ([], []))

    def test_legacy_internal_pairs_never_require_ynab_replay_evidence(self):
        runner = CliRunner()
        for command in (["sync"], ["sync", "--force"]):
            with self.subTest(command=command), runner.isolated_filesystem():
                outgoing = fz(20, -40, "Transfer to Example: SYNTHETIC")
                incoming = fz(20, 40, "Transfer from Example: SYNTHETIC")
                incoming.account = "Example 2222"
                tracker = TransactionTracker()
                tracker.mark_imported([outgoing, incoming])
                if command == ["sync"]:
                    self.assertEqual(runner.invoke(cli, ["reset", "--yes"]).exit_code, 0)
                outgoing.identify_source("1111", legacy_card_unique=True)
                incoming.identify_source("2222", legacy_card_unique=True)
                config = SimpleNamespace(famzoo_account_names=["synthetic-a", "synthetic-b"],
                                         ynab_account_id=FAMZOO, ynab_budget_id="budget",
                                         ynab_api_token="synthetic", ynab_transfer_account_id=CHECKING)
                with (
                    patch("main.Config.from_env", return_value=config),
                    patch("main.fetch_transactions",
                          return_value=([outgoing, incoming], [outgoing.account, incoming.account])),
                    patch.object(YNABClient, "_make_request", side_effect=[{"data": {}}]) as request,
                ):
                    result = runner.invoke(cli, command)
                self.assertEqual(result.exit_code, 0, result.output)
                self.assertIn("Skipped 2 transfers between synced cards", result.output)
                self.assertEqual([call.args[0] for call in request.call_args_list], ["GET"])
                self.assertEqual(TransactionTracker().state.replay_transaction_ids, [])

    def test_independent_card_registration_rejects_carried_history_and_keeps_identity(self):
        from copy import deepcopy

        old = fz(19, -3, "SYNTHETIC OLD SEATTLE USA")
        overlap = fz(19, -3, "SYNTHETIC OLD SEATTLE WA")
        new = fz(20, -5, "SYNTHETIC INDEPENDENT")
        old.identify_source("1111", legacy_card_unique=True)
        for tx in (overlap, new):
            tx.account = "Example 2222"
            tx.identify_source("2222", legacy_card_unique=True)
        config = SimpleNamespace(famzoo_account_names=["synthetic-card"], ynab_account_id=FAMZOO,
                                 ynab_budget_id="budget", ynab_api_token="synthetic",
                                 ynab_transfer_account_id=None)
        runner = CliRunner()
        command = ["register-independent-card", "--suffix", "2222"]
        with (
            runner.isolated_filesystem(),
            patch("main.Config.from_env", return_value=config),
            patch("main.fetch_transactions", side_effect=[
                ([deepcopy(new)], [new.account]),
                ([overlap], [new.account]),
                ([deepcopy(new)], [new.account]),
                ([deepcopy(new)], [new.account]),
            ]) as fetch,
            patch.object(YNABClient, "_make_request") as request,
        ):
            tracker = TransactionTracker()
            tracker.mark_imported([old])
            previous = Path(tracker.state_file).read_bytes()
            self.assertEqual(runner.invoke(cli, ["sync"]).exit_code, 1)
            refused = runner.invoke(cli, command)
            self.assertEqual(refused.exit_code, 1, refused.output)
            self.assertIn("overlaps prior history", refused.output)
            self.assertEqual(Path(tracker.state_file).read_bytes(), previous)
            request.assert_not_called()
            registered = runner.invoke(cli, command)
            self.assertEqual(registered.exit_code, 0, registered.output)
            self.assertEqual(fetch.call_args.args, (config,))
            request.assert_not_called()
            state = TransactionTracker().state
            self.assertIn(new.source_card, state.card_sources)
            self.assertEqual(state.card_replacements, {})
            client = YNABClient("synthetic", "budget", FAMZOO)
            import_id = client.famzoo_to_ynab(new).import_id
            request.side_effect = [{"data": {}}, {"data": {"transactions": [{"import_id": import_id}]}}]
            synced = runner.invoke(cli, ["sync"])
            self.assertEqual(synced.exit_code, 0, synced.output)
            self.assertEqual(request.call_args.args[2]["transactions"][0]["import_id"], import_id)
            self.assertEqual(TransactionTracker().state.imported_transaction_ids,
                             [old.transaction_id, new.transaction_id])


if __name__ == "__main__":
    unittest.main()
