#!/usr/bin/env python3
"""
FamZoo to YNAB Transaction Sync CLI

Syncs transactions from FamZoo to YNAB automatically.
"""

import warnings
# Suppress urllib3 warning about LibreSSL on macOS
warnings.filterwarnings("ignore", message="urllib3 v2 only supports OpenSSL")

import hashlib
import sys
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path

import click

from config import Config
from famzoo import FamZooScraper, FamZooTransaction, card_suffix
from ynab import YNABClient
from tracker import TransactionTracker
from payee import find_internal_transfers, normalize_payee, is_transfer, unverified_transfer_candidates


def parse_date(date_str: str) -> datetime:
    """Parse a date string in various formats."""
    formats = ["%Y-%m-%d", "%m/%d/%Y", "%m-%d-%Y", "%Y/%m/%d"]
    for fmt in formats:
        try:
            return datetime.strptime(date_str, fmt)
        except ValueError:
            continue
    raise ValueError(f"Invalid date format: {date_str}. Use YYYY-MM-DD format.")


def print_status(message: str, status: str = "info"):
    """Print a status message with color."""
    colors = {
        "info": "blue",
        "success": "green",
        "warning": "yellow",
        "error": "red",
    }
    click.secho(f"[{status.upper()}] {message}", fg=colors.get(status, "white"))


def require_no_holds(tracker, transfer_holds=0):
    messages = []
    if tracker.settlement_holds:
        messages.append(f"Held {len(tracker.settlement_holds)} ambiguous settled purchases for review")
    if tracker.legacy_identity_holds:
        messages.append(f"Held {len(tracker.legacy_identity_holds)} purchases with unverified legacy card identity")
    if transfer_holds:
        messages.append(f"Held {transfer_holds} unverified transfer legs for review")
    if messages:
        raise ValueError("; ".join(messages))


def fetch_transactions(config, since_date=None, max_pages=5):
    """Fetch all configured cards before returning any transactions.

    max_pages is retained for CLI callers. Saturated exports are split by date.
    """
    names = config.famzoo_account_names
    if not names:
        raise ValueError("No FamZoo account is configured.")
    end_date = datetime.now()
    merged, labels = [], []
    with FamZooScraper(config.famzoo_family_name, config.famzoo_member_name, config.famzoo_password) as famzoo:
        print_status("Signing in to FamZoo...", "info")
        famzoo.login()
        accounts = famzoo.list_accounts()
        suffix_counts = Counter(card_suffix(label) for _, label in accounts)
        selected = []
        for name in names:
            matches = [account for account in accounts if name.lower() in account[1].lower()]
            if len(matches) != 1:
                raise ValueError(f"A configured FamZoo account matched {len(matches)} accounts (expected one).")
            if matches[0] not in selected:
                selected.append(matches[0])

        if any(len(card_suffix(label)) != 4 or suffix_counts[card_suffix(label)] != 1
               for _, label in selected):
            raise ValueError("A configured FamZoo card does not have a unique four-digit suffix.")

        for index, account in enumerate(selected, start=1):
            print_status(f"Downloading FamZoo export {index} of {len(selected)}...", "info")
            txs = famzoo.get_transactions(account, start_date=since_date, end_date=end_date)
            label = account[1]
            labels.append(label)
            print_status(f"FamZoo export {index} returned {len(txs)} transactions.", "info")
            suffix = card_suffix(label)
            for tx in txs:
                tx.identify_source(suffix, legacy_card_unique=True)
            merged.extend(txs)
    return merged, labels


def payee_display(tx, internal_ids):
    if tx.transaction_id in internal_ids:
        return "[BETWEEN CARDS]"
    if is_transfer(tx.description):
        return "[TRANSFER]"
    return normalize_payee(tx.description)[:35]


@click.group()
@click.option("--env-file", default=".env", help="Path to .env file")
@click.pass_context
def cli(ctx, env_file):
    """FamZoo to YNAB Transaction Sync Tool"""
    ctx.ensure_object(dict)
    ctx.obj["env_file"] = env_file


@cli.command()
@click.argument("csv_file", type=click.Path(exists=True, dir_okay=False))
def audit_export(csv_file):
    """Count ambiguous legacy identities in a local CSV, without syncing."""
    try:
        count = FamZooScraper.count_export_collisions(csv_file)
    except (OSError, ValueError) as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(f"Potential legacy identity collisions: {count}")
    if count:
        raise click.exceptions.Exit(1)


@cli.command()
@click.option("--budget-id", required=True, help="Verified owner of the existing tracker state.")
@click.option("--account-id", required=True, help="Verified account of the existing tracker state.")
@click.pass_context
def bind_destination(ctx, budget_id, account_id):
    """Bind the existing local tracker to an explicitly verified destination."""
    try:
        config = Config.from_env(ctx.obj["env_file"])
        if (budget_id, account_id) != (config.ynab_budget_id, config.ynab_account_id):
            raise ValueError("Verified destination does not match the current configuration")
        tracker = TransactionTracker()
        if not tracker.state_file.is_file():
            raise ValueError("No existing sync state to bind")
        tracker.bind_destination(budget_id, account_id)
    except (OSError, ValueError) as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo("Local sync state is bound to the verified destination.")


@cli.command("bind-card-replacement")
@click.option("--previous-suffix", required=True)
@click.option("--replacement-suffix", required=True)
@click.pass_context
def bind_card_replacement(ctx, previous_suffix, replacement_suffix):
    """Bind a verified replacement to the former card's local import history."""
    try:
        config = Config.from_env(ctx.obj["env_file"])
        tracker = TransactionTracker()
        tracker.check_destination(config.ynab_budget_id, config.ynab_account_id)
        _, labels = fetch_transactions(config, tracker.get_first_sync_date())
        tracker.bind_replacement_card(previous_suffix, replacement_suffix, labels)
    except (OSError, ValueError) as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo("Recorded the verified card replacement in local state.")


@cli.command("register-independent-card")
@click.option("--suffix", required=True, help="Suffix of the independently verified card.")
@click.pass_context
def register_independent_card(ctx, suffix):
    """Register a new card after checking its complete export for overlap."""
    try:
        config = Config.from_env(ctx.obj["env_file"])
        tracker = TransactionTracker()
        tracker.check_destination(config.ynab_budget_id, config.ynab_account_id)
        transactions, labels = fetch_transactions(config)
        tracker.register_independent_card(suffix, labels, transactions)
    except (OSError, ValueError) as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo("Registered the independently verified card in local state.")


@cli.command()
@click.option("--include-replays", is_flag=True, help="Include historical replay candidates for review.")
@click.option("--already-accounted", metavar="TOKEN",
              help="Record a held purchase after verifying it is already accounted for.")
@click.pass_context
def reconcile_legacy(ctx, already_accounted, include_replays):
    """Review unresolved legacy purchases locally without contacting YNAB."""
    try:
        config = Config.from_env(ctx.obj["env_file"])
        tracker = TransactionTracker(read_only=True)
        tracker.check_destination(config.ynab_budget_id, config.ynab_account_id)
        transactions, labels = fetch_transactions(config, tracker.get_first_sync_date())
        tracker.check_card_sources(labels, transactions)
        tracker.split_new_transactions(transactions)
        held = {hashlib.sha256(tx.transaction_id.encode()).hexdigest()[:24]: tx for tx in transactions
                if tx.transaction_id in tracker.legacy_identity_holds
                or (include_replays and tx.use_legacy_import_id
                    and tx.transaction_id not in tracker.state.resettled_transaction_ids)}
        if already_accounted is not None:
            if already_accounted not in held:
                raise ValueError("The reconciliation token does not match a current held purchase.")
            tracker.read_only = False
            tracker.mark_imported([held[already_accounted]], resettled=True)
            click.echo("Recorded an already-accounted purchase in local state.")
            return
        for token, tx in held.items():
            click.echo(f"{token} | card {labels.index(tx.account) + 1} | {tx.date:%Y-%m-%d} | "
                       f"{tx.amount:.2f} | {payee_display(tx, set())}")
        click.echo(f"Legacy purchases held for review: {len(held)}")
    except (OSError, ValueError) as exc:
        raise click.ClickException(str(exc)) from exc


@cli.command()
@click.option("--dry-run", is_flag=True, help="Show what would be synced without making changes")
@click.option("--max-pages", default=5, help="Accepted for compatibility. Transactions are downloaded as CSV.")
@click.option("--force", is_flag=True, help="Sync all transactions, ignoring tracking state")
@click.option("--since", default=None, help="Only sync transactions after this date (YYYY-MM-DD)")
@click.option("--hold-unverified-transfers", is_flag=True,
              help="Hold opposing legs across cards instead of guessing a card-to-card match.")
@click.pass_context
def sync(ctx, dry_run, max_pages, force, since, hold_unverified_transfers):
    """Sync transactions from FamZoo to YNAB."""
    try:
        # Load configuration
        print_status("Loading configuration...", "info")
        config = Config.from_env(ctx.obj["env_file"])

        # Initialize tracker
        tracker = TransactionTracker(read_only=dry_run)
        tracker.check_destination(config.ynab_budget_id, config.ynab_account_id)

        if not force:
            sync_info = tracker.get_last_sync_info()
            print_status(f"Last sync: {sync_info['last_sync']}", "info")
            print_status(f"Total previously imported: {sync_info['total_imported']}", "info")

        # Determine start date for fetching transactions
        # Use a fixed floor date to ensure we always see the same transactions
        since_date = None
        if since:
            # User explicitly provided --since date
            try:
                since_date = parse_date(since)
                print_status(f"Fetching transactions since {since_date.strftime('%Y-%m-%d')} (--since flag)...", "info")
            except ValueError as e:
                print_status(str(e), "error")
                sys.exit(1)
        elif not force:
            # Use fixed floor date from state (not a rolling window)
            floor_date = tracker.get_first_sync_date()
            if floor_date:
                since_date = floor_date
                print_status(f"Fetching transactions since {since_date.strftime('%Y-%m-%d')} (fixed floor date)...", "info")
            else:
                # First sync - default to 90 days ago and save as floor
                since_date = datetime.now() - timedelta(days=90)
                print_status(f"Fetching transactions since {since_date.strftime('%Y-%m-%d')} (first sync, setting floor)...", "info")
        else:
            print_status(f"Fetching all transactions (--force flag)...", "info")

        # Fetch transactions with date filter applied at source
        print_status(f"Connecting to FamZoo ({len(config.famzoo_account_names)} account(s))...", "info")
        transactions, labels = fetch_transactions(config, since_date, max_pages)
        tracker.check_card_sources(labels, transactions)
        if since_date is not None:
            tracker.set_first_sync_date(since_date)
        if not transactions:
            print_status("No transactions found in FamZoo.", "warning")
            return

        print_status(f"Found {len(transactions)} transactions in FamZoo", "info")

        # Filter out already imported transactions
        new_transactions, resettled = tracker.split_new_transactions(transactions)
        possible = unverified_transfer_candidates(transactions) if hold_unverified_transfers else set()
        internal_ids = set() if hold_unverified_transfers else find_internal_transfers(transactions)
        # Include unsettled rewrites in the hold: neither side is safe to mark
        # imported until the opposite card and direction are confirmed.
        transfer_holds = len({tx.transaction_id for tx in (transactions if force else new_transactions + resettled)
                              if tx.transaction_id in possible})
        new_transactions = [tx for tx in new_transactions if tx.transaction_id not in possible]
        resettled = [tx for tx in resettled if tx.transaction_id not in possible]
        if force:
            excluded = (tracker.settlement_holds | tracker.legacy_identity_holds | possible
                        | set(tracker.state.resettled_transaction_ids)
                        | {tx.transaction_id for tx in resettled})
            new_transactions = [tx for tx in transactions if tx.transaction_id not in excluded]
            resettled = []
            print_status("Force mode: replaying transactions outside settlement review", "warning")

        if not new_transactions:
            require_no_holds(tracker, transfer_holds)
            if resettled:
                tracker.mark_imported(resettled, resettled=True)
                print_status(f"Recognized {len(resettled)} previously imported settled charges.", "info")
            print_status("No new transactions to sync.", "success")
            return

        print_status(f"Found {len(new_transactions)} new transactions to sync", "info")

        # Display transactions with normalized payee names
        click.echo("\nTransactions to sync:")
        click.echo("-" * 80)
        for tx in new_transactions:
            amount_str = f"${tx.amount:,.2f}" if tx.amount >= 0 else f"-${abs(tx.amount):,.2f}"
            click.echo(f"  {tx.date.strftime('%Y-%m-%d')} | {amount_str:>12} | {payee_display(tx, internal_ids)}")
        click.echo("-" * 80)

        # Moves between two synced cards stay inside the one YNAB account: skip both legs.
        to_create = [tx for tx in new_transactions if tx.transaction_id not in internal_ids]
        internal = len(new_transactions) - len(to_create)

        # Initialize YNAB client
        print_status("Connecting to YNAB...", "info")
        ynab = YNABClient(
            api_token=config.ynab_api_token,
            budget_id=config.ynab_budget_id,
            account_id=config.ynab_account_id,
            transfer_account_id=config.ynab_transfer_account_id,
            untagged_transfer_claims=tracker.state.untagged_transfer_claims,
        )

        # Test YNAB connection
        if not ynab.test_connection(raise_errors=True):
            print_status("Failed to connect to YNAB. Check your API token and budget ID.", "error")
            sys.exit(1)

        print_status("Successfully connected to YNAB!", "success")
        # Internal transfers never went to YNAB, so only plan the external legs.
        plan = ynab.plan_sync(to_create)
        if plan.legacy_holds:
            tracker.legacy_identity_holds.update(plan.legacy_holds)
            new_transactions = [tx for tx in new_transactions if tx.transaction_id not in plan.legacy_holds]
            if not new_transactions:
                require_no_holds(tracker, transfer_holds)

        if dry_run:
            if resettled:
                print_status(f"Found {len(resettled)} pending charges already imported under a different description.",
                             "info")
            # Read-only: shows which transfers the bank feed already brought into YNAB.
            for link in plan.links:
                print_status(f"Would link {link.new.date} {link.new.amount / 1000:,.2f} transfer to the "
                             f"existing YNAB transaction dated {link.existing['date']}", "info")
            for link in plan.links:
                if link.untagged:
                    print_status(f"Memo on the {link.existing['date']} transfer is too full for the link tag; "
                                 "its link would be saved in local sync state", "warning")
            print_status(f"Would create {len(plan.to_create)} transactions", "info")
            print_status("Dry run mode - no changes made", "warning")
            require_no_holds(tracker, transfer_holds)
            return

        # Sync transactions
        print_status("Syncing transactions to YNAB...", "info")
        created, duplicates, linked = ynab.apply_sync_plan(plan)

        # Persist verified settlements and imports together, after YNAB acknowledges the batch.
        tracker.mark_imported(resettled, resettled=True, persist=False)
        tracker.mark_imported(new_transactions, untagged_transfer_claims={
            link.existing["id"]: link.new.import_id
            for link in (ynab.last_plan.links if ynab.last_plan else []) if link.untagged
        })

        # Report results
        if resettled:
            print_status(f"Recognized {len(resettled)} previously imported settled charges.", "info")
        print_status(f"Created {created} new transactions in YNAB", "success")
        if linked:
            print_status(f"Linked {linked} transfers already imported by the bank feed", "info")
            for link in ynab.last_plan.links:
                if link.untagged:
                    print_status(f"Left the {link.existing['date']} transfer's memo as is (no room for "
                                 f"{link.new.import_id}); the link was saved in local sync state", "info")
        if duplicates:
            print_status(f"Skipped {duplicates} duplicate transactions", "info")
        if internal:
            print_status(f"Skipped {internal} transfers between synced cards", "info")
        require_no_holds(tracker, transfer_holds)

    except ValueError as e:
        print_status(str(e), "error")
        sys.exit(1)
    except Exception as e:
        print_status(f"Error: {e}", "error")
        sys.exit(1)


@cli.command()
@click.pass_context
def status(ctx):
    """Show sync status and configuration."""
    try:
        # Load configuration
        config = Config.from_env(ctx.obj["env_file"])

        click.echo("\n=== Configuration ===")
        click.echo(f"FamZoo Family Name: {config.famzoo_family_name}")
        click.echo(f"FamZoo Member Name: {config.famzoo_member_name}")
        click.echo(f"FamZoo Accounts: {'; '.join(config.famzoo_account_names)}")
        click.echo(f"YNAB Budget ID: {config.ynab_budget_id}")
        click.echo(f"YNAB Account ID: {config.ynab_account_id}")
        click.echo(f"YNAB Transfer Account ID: {config.ynab_transfer_account_id or 'Not configured'}")

        # Show tracker status
        tracker = TransactionTracker()
        tracker.check_destination(config.ynab_budget_id, config.ynab_account_id)
        sync_info = tracker.get_last_sync_info()

        click.echo("\n=== Sync Status ===")
        click.echo(f"Last Sync: {sync_info['last_sync']}")
        click.echo(f"Last Transaction Date: {sync_info['last_transaction_date']}")
        click.echo(f"Total Imported: {sync_info['total_imported']}")
        click.echo(f"Tracked Transaction IDs: {sync_info['tracked_ids']}")

        # Test YNAB connection
        click.echo("\n=== Connection Tests ===")
        ynab = YNABClient(
            api_token=config.ynab_api_token,
            budget_id=config.ynab_budget_id,
            account_id=config.ynab_account_id,
            transfer_account_id=config.ynab_transfer_account_id,
        )

        if ynab.test_connection():
            print_status("YNAB connection: OK", "success")
        else:
            print_status("YNAB connection: FAILED", "error")

    except ValueError as e:
        print_status(str(e), "error")
        sys.exit(1)
    except Exception as e:
        print_status(f"Error: {e}", "error")
        sys.exit(1)


@cli.command()
@click.pass_context
def list_budgets(ctx):
    """List available YNAB budgets."""
    try:
        config = Config.from_env(ctx.obj["env_file"])

        ynab = YNABClient(
            api_token=config.ynab_api_token,
            budget_id="last-used",  # Temporary
            account_id="",
        )

        budgets = ynab.get_budgets()

        click.echo("\n=== Available Budgets ===")
        for budget in budgets:
            click.echo(f"  {budget['name']}")
            click.echo(f"    ID: {budget['id']}")
            click.echo()

    except Exception as e:
        print_status(f"Error: {e}", "error")
        sys.exit(1)


@cli.command()
@click.pass_context
def list_accounts(ctx):
    """List available YNAB accounts in the configured budget."""
    try:
        config = Config.from_env(ctx.obj["env_file"])

        ynab = YNABClient(
            api_token=config.ynab_api_token,
            budget_id=config.ynab_budget_id,
            account_id="",
        )

        accounts = ynab.get_accounts()

        click.echo("\n=== Available Accounts ===")
        for account in accounts:
            if not account.get("closed", False):
                balance = account.get("balance", 0) / 1000
                click.echo(f"  {account['name']}")
                click.echo(f"    ID: {account['id']}")
                click.echo(f"    Type: {account.get('type', 'unknown')}")
                click.echo(f"    Balance: ${balance:,.2f}")
                click.echo()

    except Exception as e:
        print_status(f"Error: {e}", "error")
        sys.exit(1)


@cli.command()
@click.confirmation_option(prompt="Are you sure you want to reset the sync state?")
def reset():
    """Reset the sync tracking state."""
    tracker = TransactionTracker()
    tracker.reset()
    print_status("Sync state has been reset.", "success")


@cli.command()
@click.pass_context
def skip(ctx):
    """Mark all new transactions as imported without syncing to YNAB.

    Use this to skip transactions you don't want to import.
    """
    try:
        config = Config.from_env(ctx.obj["env_file"])
        tracker = TransactionTracker()
        tracker.check_destination(config.ynab_budget_id, config.ynab_account_id)

        # Use the fixed floor date
        since_date = tracker.get_first_sync_date()
        if since_date:
            print_status(f"Fetching transactions since {since_date.strftime('%Y-%m-%d')}...", "info")

        print_status("Connecting to FamZoo...", "info")
        transactions, labels = fetch_transactions(config, since_date)
        tracker.check_card_sources(labels, transactions)

        if not transactions:
            print_status("No transactions found.", "warning")
            return

        new_transactions = tracker.filter_new_transactions(transactions)
        internal_ids = find_internal_transfers(transactions)
        require_no_holds(tracker)

        if not new_transactions:
            print_status("No new transactions to skip.", "success")
            return

        click.echo(f"\nTransactions to skip ({len(new_transactions)}):")
        click.echo("-" * 80)
        for tx in new_transactions:
            amount_str = f"${tx.amount:,.2f}" if tx.amount >= 0 else f"-${abs(tx.amount):,.2f}"
            click.echo(f"  {tx.date.strftime('%Y-%m-%d')} | {amount_str:>12} | {payee_display(tx, internal_ids)}")
            click.echo(f"    ID: {tx.transaction_id}")
        click.echo("-" * 80)

        if click.confirm(f"\nMark these {len(new_transactions)} transactions as imported (skip them)?"):
            tracker.mark_imported(new_transactions)
            print_status(f"Marked {len(new_transactions)} transactions as imported.", "success")
        else:
            print_status("Cancelled.", "warning")

    except Exception as e:
        print_status(f"Error: {e}", "error")
        sys.exit(1)


@cli.command()
@click.option("--max-pages", default=3, help="Accepted for compatibility. Transactions are downloaded as CSV.")
@click.pass_context
def test_famzoo(ctx, max_pages):
    """Test FamZoo connection and fetch transactions (without syncing)."""
    try:
        config = Config.from_env(ctx.obj["env_file"])

        print_status("Connecting to FamZoo and fetching transactions...", "info")
        transactions, _ = fetch_transactions(config, max_pages=max_pages)
        internal_ids = find_internal_transfers(transactions)

        if transactions:
            click.echo(f"\n=== Found {len(transactions)} Transactions ===")
            click.echo("(Showing normalized payee names)")
            for tx in transactions[:10]:  # Show first 10
                amount_str = f"${tx.amount:,.2f}" if tx.amount >= 0 else f"-${abs(tx.amount):,.2f}"
                click.echo(f"  {tx.date.strftime('%Y-%m-%d')} | {amount_str:>12} | {payee_display(tx, internal_ids)}")

            if len(transactions) > 10:
                click.echo(f"  ... and {len(transactions) - 10} more")
        else:
            print_status("No transactions found.", "warning")

    except Exception as e:
        print_status(f"Error: {e}", "error")
        sys.exit(1)


if __name__ == "__main__":
    cli()
