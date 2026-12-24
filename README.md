# FamZoo to YNAB Transaction Sync

A CLI tool that syncs transactions from FamZoo to YNAB (You Need A Budget).

## Features

- Downloads FamZoo transaction spreadsheets over HTTPS
- Creates transactions in YNAB via their API
- **Smart payee name normalization** - cleans up merchant names (removes prefixes like "SP", "SQ", location info, etc.)
- **Transfer handling** - FamZoo transfers appear as proper YNAB transfers linked to your checking account
- Tracks imported transactions to prevent duplicates
- Supports filtering by date with `--since` option
- Dry-run mode to preview changes before syncing

## Prerequisites

- Python 3.10 or higher
- A FamZoo account
- A YNAB account with API access

## Installation

### 1. Clone the repository

```bash
git clone https://github.com/omarshahine/famzoo-ynab-sync.git
cd famzoo-ynab-sync
```

### 2. Create and activate a virtual environment

```bash
python3 -m venv venv
source venv/bin/activate
```

### 3. Install dependencies

```bash
pip install -r requirements.txt
```

### 4. Configure environment variables

Copy the example environment file and edit it with your non-secret settings:

```bash
cp .env.example .env
```

Scheduled runs use `with-secrets` for `FAMZOO_PASSWORD` and `YNAB_API_KEY`.
For manual runs, supply the password and either `YNAB_API_TOKEN` or
`YNAB_API_KEY` in the command environment.

Set these values in `.env`:

```
# FamZoo Sign-in Names
FAMZOO_FAMILY_NAME=YourFamilyName
FAMZOO_MEMBER_NAME=YourMemberName

# FamZoo Account Name (see "Finding Your FamZoo Account Name" below)
FAMZOO_ACCOUNT_NAME=Kids Spending

# YNAB Budget and Account IDs
# Use 'list-budgets' and 'list-accounts' commands to find these
YNAB_BUDGET_ID=your_budget_id
YNAB_ACCOUNT_ID=your_account_id

# Transfer Account ID (optional)
# For FamZoo transfers like "Transfer from Family for Child:"
# Set this to your Checking account ID so transfers are properly linked
YNAB_TRANSFER_ACCOUNT_ID=your_checking_account_id

# Personal Payee Mappings (optional - JSON format)
# Add your local merchants to normalize payee names in YNAB
# PAYEE_MAPPINGS={"LOCAL COFFEE": "My Coffee Shop", "JOES PIZZA": "Joe's Pizza"}
```

## Finding Your FamZoo Account Name

The `FAMZOO_ACCOUNT_NAME` tells the tool which FamZoo card's transactions to sync.

### Step-by-step instructions:

1. **Log into FamZoo** at [app.famzoo.com](https://app.famzoo.com) using your parent/admin account

2. **Go to Bank > Download Transactions** in the top menu

3. **Look at the "Accounts" dropdown** - it shows all your family's cards, like:
   - `Family Spending [***1234] (Alex)`
   - `Family Spending [***5678] (Sam)`

4. **Set `FAMZOO_ACCOUNT_NAME`** to a unique part of the account name you want to sync. For example:
   - `Alex` - matches "Family Spending [***1234] (Alex)"
   - `Sam` - matches "Family Spending [***5678] (Sam)"

The tool does a partial match, so you just need enough of the name to uniquely identify the account.

### Multiple cards:

To sync several family members' cards into the same YNAB account, separate the names with `;`, e.g. `FAMZOO_ACCOUNT_NAME=***1234;***5678`. Prefer the card's last four digits: FamZoo relabels a card's `(Owner)` when it's reassigned. Each name must match exactly one FamZoo account. If a match is missing or ambiguous, the sync reports the number of matches. Check the setting against the account dropdown in FamZoo. Money moved between two listed cards (same-day, equal and opposite transfers) is skipped on both sides, since it nets to zero in YNAB; transfers from any other account still become transfers to `YNAB_TRANSFER_ACCOUNT_ID`.

## Usage

### Using the Shell Wrapper (Recommended)

The easiest way to run the tool is using the shell wrapper script:

```bash
# Show help
./famzoo-sync.sh --help

# Sync transactions (dry-run first)
./famzoo-sync.sh sync --dry-run

# Sync transactions for real
./famzoo-sync.sh sync

# Sync only transactions after a specific date
./famzoo-sync.sh sync --since 2024-01-01

# Check status
./famzoo-sync.sh status

# List YNAB budgets (to find your budget ID)
./famzoo-sync.sh list-budgets

# List YNAB accounts (to find your account ID)
./famzoo-sync.sh list-accounts

# Test FamZoo connection
./famzoo-sync.sh test-famzoo

# Reset sync tracking (start fresh)
./famzoo-sync.sh reset
```

### Using Python Directly

If you prefer to run Python directly:

```bash
# Activate virtual environment first
source venv/bin/activate

# Run commands
python main.py sync --dry-run
python main.py sync
python main.py status
```

## Command Reference

### `sync`

Sync transactions from FamZoo to YNAB.

Options:
- `--dry-run`: Show what would be synced without making changes (reads YNAB to preview transfer links)
- `--max-pages N`: Accepted for compatibility. Transactions are downloaded as CSV.
- `--force`: Sync all transactions, ignoring tracking state
- `--since DATE`: Only sync transactions after this date (formats: YYYY-MM-DD, MM/DD/YYYY)

### `status`

Show current sync status and configuration.

### `list-budgets`

List available YNAB budgets to find your budget ID.

### `list-accounts`

List available YNAB accounts in the configured budget.

### `test-famzoo`

Test FamZoo connection and fetch transactions without syncing.

### `reset`

Reset active tracking so the next run replays the saved history window with its original import IDs.
Use a terminal for the confirmation. An intentional unattended reset requires
`--yes`. The `skip` confirmation always requires a terminal.

## Automation

### macOS - Using launchd (Recommended)

The repository includes a launchd plist file (`com.famzoo-ynab-sync.plist`) that runs the sync automatically every day.

The schedule is 08:00 local time. The scheduled wrapper uses `with-secrets`
from the launch agent's `PATH` and requests only `FAMZOO_PASSWORD` and
`YNAB_API_KEY`. Replace the username in the plist's `PATH` entry as well as
the working and log paths. Manual commands can still read credentials from
their environment.

The sync requests and verifies a 1,000-row export setting. A saturated response
is discarded and its inclusive date range is split into two adjacent ranges.
The sync stops without using partial results if a single day saturates, a range
cannot be verified, or the request budget is exhausted. Scheduled output shows
stage names, counts, and sanitized errors as they happen. The CLI gets
five minutes, followed by a short process cleanup window. A timeout exits nonzero without retrying. If it occurs
during YNAB writes, reconcile the destination and local state before running
the job again. For a lost create response, an unchanged transaction from the same
destination and export is submitted with its original YNAB import ID, so YNAB can
report it as already imported. Only one wrapper command can run in a state
directory at a time. A competing wrapper exits 75 and records a separate skip. For a machine move, stop the old agent and confirm it is idle before
copying its state and enabling the new agent.

#### Installation

1. **Update paths in the plist** (if needed):

   Edit `com.famzoo-ynab-sync.plist` and update the paths to match your installation:
   ```xml
   <key>ProgramArguments</key>
   <array>
       <string>/Users/YOUR_USERNAME/GitHub/famzoo-ynab-sync/famzoo-sync.sh</string>
       <string>--scheduled</string>
       <string>sync</string>
   </array>

   <key>WorkingDirectory</key>
   <string>/Users/YOUR_USERNAME/GitHub/famzoo-ynab-sync</string>

   <key>StandardOutPath</key>
   <string>/Users/YOUR_USERNAME/GitHub/famzoo-ynab-sync/logs/sync.log</string>
   ```

2. **Create the logs directory**:
   ```bash
   mkdir -p ~/GitHub/famzoo-ynab-sync/logs
   ```

3. **Copy and load the service**:
   ```bash
   cp com.famzoo-ynab-sync.plist ~/Library/LaunchAgents/
   launchctl load ~/Library/LaunchAgents/com.famzoo-ynab-sync.plist
   ```

#### Managing the Service

```bash
# View logs
tail -f ~/GitHub/famzoo-ynab-sync/logs/sync.log

# Run the sync manually (outside schedule)
launchctl start com.famzoo-ynab-sync

# Stop/disable the service
launchctl unload ~/Library/LaunchAgents/com.famzoo-ynab-sync.plist

# Re-enable the service (after making changes)
launchctl load ~/Library/LaunchAgents/com.famzoo-ynab-sync.plist

# Check if service is loaded
launchctl list | grep famzoo
```

#### Changing the Schedule

Edit the `StartCalendarInterval` section in the plist file:

```xml
<key>StartCalendarInterval</key>
<dict>
    <key>Hour</key>
    <integer>8</integer>    <!-- Hour (0-23) -->
    <key>Minute</key>
    <integer>0</integer>    <!-- Minute (0-59) -->
</dict>
```

**Examples:**
- Run at 8:00 AM daily: `Hour=8, Minute=0`
- Run at 6:30 PM daily: `Hour=18, Minute=30`
- Run at noon: `Hour=12, Minute=0`

After changing the schedule, reload the service:
```bash
launchctl unload ~/Library/LaunchAgents/com.famzoo-ynab-sync.plist
launchctl load ~/Library/LaunchAgents/com.famzoo-ynab-sync.plist
```

#### Troubleshooting launchd

If the service isn't running:

1. **Check if it's loaded**:
   ```bash
   launchctl list | grep famzoo
   ```

2. **Check for errors**:
   ```bash
   cat ~/GitHub/famzoo-ynab-sync/logs/sync.log
   ```

3. **Test manually first**:
   ```bash
   ./famzoo-sync.sh sync --dry-run
   ```

4. **Verify paths** in the plist file are absolute and correct

### macOS - Using Shortcuts

You can create a Shortcut that runs the shell script:

1. Open the Shortcuts app
2. Create a new shortcut
3. Add "Run Shell Script" action
4. Set the script to:
   ```bash
   /Users/YOUR_USERNAME/GitHub/famzoo-ynab-sync/famzoo-sync.sh sync
   ```
5. Save the shortcut
6. You can then run it from Shortcuts, add it to your menu bar, or set up automation triggers

### Using cron

Add a cron job to run daily:

```bash
crontab -e
```

Set the path to include your `with-secrets` installation. Replace the username and adjust the checkout path for your machine. The job changes into that checkout so it uses the intended configuration and state.

```cron
PATH=/Users/YOUR_USERNAME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin
0 8 * * * cd /Users/YOUR_USERNAME/GitHub/famzoo-ynab-sync && ./famzoo-sync.sh --scheduled sync >> logs/sync.log 2>&1
```

## Payee Name Normalization

The tool automatically cleans up payee names before sending to YNAB:

**Before → After:**
- `SP RED WAGON TOYS, LLC SEATTLE WA` → `Red Wagon Toys`
- `SQ *COFFEE SHOP #1234` → `Coffee Shop`
- `TST* RESTAURANT NAME CITY WA` → `Restaurant Name`

**Prefixes removed:** SP, SQ, TST, PAYPAL, AMZN, UBER, LYFT, DOORDASH, etc.

**Suffixes removed:** LLC, INC, CORP, location info (CITY STATE)

### Custom Payee Mappings

You can add your own local merchant mappings via the `PAYEE_MAPPINGS` environment variable in your `.env` file. This is useful for:
- Local businesses with messy transaction names
- Personal service providers
- Any merchant you want to appear with a cleaner name in YNAB

Add mappings as a JSON object in your `.env`:

```
PAYEE_MAPPINGS={"LOCAL COFFEE": "My Coffee Shop", "JOES PIZZA": "Joe's Pizza", "DR SMITH": "Dr. Smith (Dentist)"}
```

Patterns are matched case-insensitively against the beginning of the payee name. Your personal mappings are merged with built-in defaults for common national chains (Starbucks, Target, Amazon, etc.).

## Transfer Handling

FamZoo transfers (like "Transfer from Family for Child:") are automatically converted to YNAB transfers when you configure `YNAB_TRANSFER_ACCOUNT_ID`.

1. Run `./famzoo-sync.sh list-accounts` to find your Checking account ID
2. Add `YNAB_TRANSFER_ACCOUNT_ID=<checking-account-id>` to your `.env`
3. Transfers will now appear in YNAB as proper transfers from Checking

Without this setting, transfers will appear as regular transactions with the full FamZoo description as the payee.

### Transfers the bank feed already imported

If checking's bank feed imports a move before FamZoo reports it, YNAB already holds the transfer pair. FamZoo's own record (e.g. "Direct Deposit: SCHWAB BANK") then claims that existing FamZoo-side row instead of creating a second pair. A row is claimed when it is a transfer with `YNAB_TRANSFER_ACCOUNT_ID`, has the same amount and sign, is dated within 5 days, and isn't tied to a FamZoo import yet. Each row is claimed once. The pairing links as many transfers as it can, then prefers the closest dates. The sync marks the claimed row cleared (a reconciled row stays reconciled) and appends the FamZoo import ID to its memo, e.g. `[FZYN:20261120:...]`. An existing memo is never shortened: if the tag won't fit, the row is still claimed but left untagged, and the sync records the link in its local state so another transfer cannot reuse that row. YNAB's API can't set `import_id` on an existing row, so the memo tag records the link and keeps re-runs from claiming it twice. `sync --dry-run` lists the rows it would claim without writing anything.

## Troubleshooting

### "Python not found"

Make sure you have Python 3 installed:
```bash
python3 --version
```

If not installed, install via Homebrew:
```bash
brew install python
```

### "Module not found" errors

Make sure you've activated the virtual environment:
```bash
source venv/bin/activate
pip install -r requirements.txt
```

### FamZoo login fails

1. Verify the sign-in names in `.env` and the credentials supplied to the wrapper
2. Try running `./famzoo-sync.sh test-famzoo` to debug
3. If FamZoo rejects sign-in or does not confirm the requested account and dates, the sync stops before contacting YNAB.

### YNAB API errors

1. Verify your API token is correct
2. Run `./famzoo-sync.sh list-budgets` to verify connection
3. Make sure budget and account IDs are correct

### Duplicate transactions

The tool tracks imported transactions using unique IDs. If you see duplicates:
1. YNAB also has its own duplicate detection via `import_id`
2. You can reset tracking with `./famzoo-sync.sh reset`
3. Use `--since DATE` to limit which transactions are synced

## Fixed Floor Date Filtering

The tool uses a fixed floor date to ensure consistent transaction fetching and prevent duplicates:

- **First run**: Fetches transactions from the last 90 days and saves this date as the floor
- **Subsequent runs**: Always fetches from the same floor date (historical data doesn't change)
- **--since flag**: Sets a specific floor date (only if not already set)
- **--force flag**: Ignores the floor date and fetches all transactions

The fixed floor ensures that every sync sees the same history, preventing
duplicates that can occur with sliding date windows. New import IDs include
the source card identity so identical purchases on separate cards stay
separate. Verified historical records keep their original IDs. The sync
holds legacy records whose card ownership is ambiguous and reports the count
for review. Reset clears the active import list and preserves identity evidence
so verified purchases replay with their original import IDs. Previously
accounted-for settlement aliases remain local bookkeeping.

Card identity comes from the unique four-digit suffix of the card shown in FamZoo.
The option value is only used to select the card in the current session.
If the suffix is missing or shared, the sync stops. If a newly selected card
appears while a previously tracked card is absent, the sync also stops before
writing to YNAB. After comparing the card history in FamZoo and verifying
that the replacement carries the former card's history, update the configured
match and run `./famzoo-sync.sh bind-card-replacement --previous-suffix OLD --replacement-suffix NEW`.
This changes only local identity metadata. A separately selected card gets
its own import identity when the previously tracked cards remain selected.
If a new independent card joins after an old one leaves the roster, verify
the cards in FamZoo and run
`./famzoo-sync.sh register-independent-card --suffix NEW`. It checks the new
card's verified full export against prior history, refuses overlapping
purchases, and leaves the old card's identity unchanged.

To resolve a legacy hold, run `./famzoo-sync.sh reconcile-legacy` on the
configured Studio checkout after cutover is authorized. Review the rows
locally against the FamZoo statement and the destination ledger. Once you
verify a purchase is already accounted for, run
`./famzoo-sync.sh reconcile-legacy --already-accounted TOKEN` using the
listed token. This records the decision only in local state. Leave an
unconfirmed row held until you can reconcile it. Reset and `sync --force`
also verify historical legacy import IDs in YNAB before replaying them.
For bank-feed transfers, an exact memo tag or saved claim on a matching live
row is sufficient. Card-to-card transfers already paired locally stay out of
YNAB. Use
`reconcile-legacy --include-replays` to review those candidates and include
the same flag when recording a verified already-accounted row.

## Studio run reporting

After the 08:00 run, Stu can run `venv/bin/python sync_receipt.py` at 08:10
local time from the checkout. This read-only command reports the last real
wrapper sync and the separate lock-contention marker. It works without
credentials and does not invoke the sync CLI.

The wrapper atomically replaces `~/.local/state/famzoo-ynab-sync/last-run.json`.
The directory is private and each receipt has mode `0600`. Schema version 1
records `command` (`sync`), `trigger` (`scheduled` or `manual`), UTC
`started_at` and nullable `finished_at`, `status`, nullable `exit_code`
and `error_code`, and a map of available counts (`created`, `linked`, and
`duplicates`). Dry runs, help, and other commands leave both receipts alone.

The statuses are `running`, `success`, `failure`, `timeout`, and
`interrupted`. An unfinished run older than six minutes reads as
`stale_or_interrupted`. Missing and unreadable receipts are reported
separately. Compare the start time with today's 08:00 Studio window before
reporting a result as today's scheduled run. A manual receipt or a prior
day's success does not establish that the scheduled run completed.
`last-skip.json` records a lock-contended attempt with status `skipped`,
exit code 75, and reason `lock_held`. It never replaces `last-run.json`.

To exercise the reporting path without a sync or credentials, run
`venv/bin/python -m unittest test_sync_job`. The tests create receipts in a
temporary directory from synthetic outcomes.

## Files

- `main.py` - Main CLI application
- `famzoo.py` - FamZoo HTTPS client and CSV parser
- `ynab.py` - YNAB API client
- `tracker.py` - Transaction tracking to prevent duplicates
- `config.py` - Configuration management
- `payee.py` - Payee name normalization (customize merchant name mappings here)
- `keychain.py` - macOS Keychain utilities for secret loading
- `famzoo-sync.sh` - Shell wrapper for the sync CLI
- `sync_receipt.py` - Private status receipt and read-only reporting
- `.famzoo_sync_state.json` - Sync state (auto-generated)

## License

MIT License

### Offline migration checks

`python main.py audit-export /path/to/export.csv` reports the number of legacy
identity groups with distinguishable rows in a local CSV, without connecting to
either service or modifying the file. A collision returns a nonzero status.
This does not assign new IDs or re-import any historical rows.

If you have verified which YNAB budget and account own the existing tracker,
`python main.py bind-destination --budget-id ID --account-id ID` records that
mapping locally. The IDs must match the configured destination. It makes no
network calls and preserves imported IDs. Once bound, sync, status, and skip
refuse a different destination before contacting either service. Existing
unbound state is never bound automatically. Reset preserves the binding.

For a conservative sync without inferred card-to-card pairing, opt in with
`sync --hold-unverified-transfers`. When equal-and-opposite transfer candidates
appear across different cards on the same day, the sync holds all as-yet
unhandled candidates rather than choosing a pair. This also catches new
counterparts of previously handled rows. Unrelated transactions proceed;
held IDs are not marked imported, and the command returns a nonzero review
status with a count. It does not edit older YNAB entries or assume that a
candidate is truly internal. Existing scheduled commands keep their current
behavior unless you add the option.
