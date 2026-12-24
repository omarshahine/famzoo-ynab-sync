"""Download FamZoo transaction exports over HTTPS."""

import csv
import io
import re
import hashlib
import math
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Optional
from urllib.parse import parse_qs, quote, urljoin, urlsplit

import requests
from bs4 import BeautifulSoup


def card_identity(suffix: str) -> str:
    return hashlib.sha256(suffix.encode()).hexdigest()[:24]


def card_suffix(label: str) -> str:
    matches = re.findall(r"(?<![0-9])[0-9]{4}(?![0-9])", label)
    return matches[0] if len(matches) == 1 else ""


@dataclass
class FamZooTransaction:
    """Represents a transaction from FamZoo."""

    date: datetime
    description: str
    amount: float  # Negative for debits, positive for credits
    memo: str
    transaction_id: str
    account: str = ""  # FamZoo dropdown label of the card this came from

    source_card: str = ""
    legacy_transaction_id: str = ""
    legacy_card_unique: bool = False
    legacy_card_suffix: str = ""
    use_legacy_import_id: bool = False

    def identify_source(self, suffix: str, legacy_card_unique: bool):
        # Keep the legacy parser identity intact for migration and local export audits.
        self.source_card = card_identity(suffix)
        self.legacy_transaction_id = self.transaction_id
        self.transaction_id = f"{self.legacy_transaction_id}:{self.source_card}"
        self.legacy_card_unique = legacy_card_unique

    def to_dict(self) -> dict:
        """Convert to dictionary for JSON serialization."""
        return {
            "date": self.date.isoformat(),
            "description": self.description,
            "amount": self.amount,
            "memo": self.memo,
            "transaction_id": self.transaction_id,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "FamZooTransaction":
        """Create from dictionary."""
        return cls(
            date=datetime.fromisoformat(data["date"]),
            description=data["description"],
            amount=data["amount"],
            memo=data.get("memo", ""),
            transaction_id=data["transaction_id"],
        )


class ExportSaturated(ValueError):
    """The response reached the provider row ceiling."""


class FamZooScraper:
    """One authenticated session for the configured cards."""

    ORIGIN = "https://app.famzoo.com"
    BASE_URL = f"{ORIGIN}/ords/"
    LOGIN_PAGE = "f?p=197:101"
    MAX_NAVIGATION_REDIRECTS = 4
    REQUEST_TIMEOUT = (10, 30)  # Connect and read, respectively.
    DATE_FORMAT = "%m/%d/%Y"
    EXPORT_ROW_LIMIT = 1000
    MAX_EXPORT_REQUESTS = 127
    EXPORT_COLUMNS = {"Transaction Date", "Description", "Memo", "Amount"}
    EXPORT_ACTION = re.compile(r"[?&]widgetAction=(FLOW_EXCEL_OUTPUT_R[A-Za-z0-9_]+_en-us)(?=[&#]|$)")

    def __init__(self, family_name: str, member_name: str, password: str):
        self.family_name = family_name
        self.member_name = member_name
        self.password = password
        self._http = requests.Session()
        self._browser_headers = {
            "User-Agent": "Mozilla/5.0",
            "Origin": self.ORIGIN,
            "Referer": self.BASE_URL + self.LOGIN_PAGE,
            "X-Requested-With": "XMLHttpRequest",
        }
        self._session_id = None
        self._exports_requested = 0

    def _request(self, method, path, stage, *, read_page=None, **kwargs):
        url = self.BASE_URL + path
        visited = {url}
        for hop in range(self.MAX_NAVIGATION_REDIRECTS + 1):
            try:
                response = self._http.request(method, url, timeout=self.REQUEST_TIMEOUT,
                                               headers=self._browser_headers, allow_redirects=False, **kwargs)
            except requests.Timeout:
                raise ValueError(f"FamZoo {stage} timed out.") from None
            except requests.RequestException:
                raise ValueError(f"FamZoo {stage} request failed.") from None
            if response.status_code == 200:
                return response
            if method != "GET" or read_page is None or response.status_code not in (301, 302, 303, 307, 308):
                raise ValueError(f"FamZoo {stage} failed (HTTP {response.status_code}).")
            url = self._read_redirect(url, response.headers.get("Location", ""), read_page)
            if url in visited or hop == self.MAX_NAVIGATION_REDIRECTS:
                raise ValueError("FamZoo navigation redirect limit reached.")
            visited.add(url)

    @staticmethod
    def _read_redirect(current, target, page):
        # Restrict redirects to the same read-only page. The APEX request field
        # and item values must be empty. A redirect may rotate its session.
        message = "FamZoo refused an unsafe navigation redirect."
        if not target or re.search(r"[\\\x00-\x20\x7f]", target):
            raise ValueError(message)
        try:
            location = urlsplit(urljoin(current, target))
            params = parse_qs(location.query, strict_parsing=True, max_num_fields=1)
        except ValueError:
            raise ValueError(message) from None
        if (location.scheme != "https" or location.netloc != "app.famzoo.com"
                or location.path != "/ords/f" or location.fragment or set(params) != {"p"}
                or not re.fullmatch(rf"197:{page}:[0-9]+:{{0,6}}", params["p"][0])):
            raise ValueError(message)
        return location.geturl()

    @staticmethod
    def _media_type(response):
        return response.headers.get("Content-Type", "").partition(";")[0].strip().lower()

    def _html_page(self, path, stage, *, read_page=None):
        response = self._request("GET", path, stage, read_page=read_page)
        if self._media_type(response) != "text/html":
            raise ValueError(f"FamZoo {stage} did not return HTML.")
        return BeautifulSoup(response.content, "lxml")

    def login(self):
        page = self._html_page(self.LOGIN_PAGE, "sign-in page")
        instances = page.select("input#pInstance")
        instance = instances[0].get("value", "") if len(instances) == 1 else ""
        if not re.fullmatch(r"[0-9]+", instance):
            raise ValueError("FamZoo sign-in page is missing its session field.")
        self._http.cookies.set("FZ_TEST", "Y", domain="app.famzoo.com", path="/", secure=True)

        response = self._request(
            "POST", "wwv_flow.show", "sign-in",
            data={"p_request": "APPLICATION_PROCESS=FZ_AJAX_PG_SIGNIN_SIGNIN",
                  "p_instance": instance, "p_flow_id": "197", "p_flow_step_id": "101",
                  "x01": self.family_name, "x02": self.member_name, "x03": self.password, "x04": "N"},
        )
        try:
            result = response.json()
        except ValueError:
            raise ValueError("FamZoo sign-in returned an unexpected response.") from None
        if not isinstance(result, dict) or "fieldErrors" not in result:
            raise ValueError("FamZoo sign-in returned an unexpected response.")
        if result["fieldErrors"]:
            raise ValueError("FamZoo refused sign-in.")
        target = result.get("url")
        if not isinstance(target, str):
            raise ValueError("FamZoo sign-in did not return a valid session URL.")
        try:
            location = urlsplit(urljoin(self.BASE_URL, target))
            params = parse_qs(location.query).get("p", [])
        except ValueError:
            raise ValueError("FamZoo sign-in did not return a valid session URL.") from None
        match = re.fullmatch(r"197:([0-9]+):([0-9]{10,})(?::.*)?", params[0]) if len(params) == 1 else None
        if (location.scheme != "https" or location.netloc != "app.famzoo.com"
                or location.path != "/ords/f" or not match or match[1] == "101"):
            raise ValueError("FamZoo sign-in did not return a valid session URL.")
        session = match[2]
        # Prime the authenticated cookie jar on page 70. The navigation
        # redirect may show another session without replacing the sign-in ID.
        self._html_page(f"f?p=197:70:{session}", "account bootstrap page", read_page=70)
        self._session_id = session

    @staticmethod
    def _account_select(page):
        selects = page.select("select#P17_ACCOUNTS")
        if len(selects) != 1 or not selects[0].select("option"):
            raise ValueError("FamZoo transactions page is missing its account selector.")
        return selects[0]

    def list_accounts(self):
        """Return the portal IDs and labels from the authenticated transaction page."""
        if not self._session_id:
            raise ValueError("FamZoo sign-in is required before requesting transactions.")
        page = self._html_page(f"f?p=197:17:{self._session_id}", "transactions page")
        options = self._account_select(page).select("option")
        return [(option["value"], option.get_text(strip=True)) for option in options
                if option.get("value") and option.get_text(strip=True)]

    @staticmethod
    def _echoed_date(page, item):
        error = "FamZoo did not confirm both requested dates."
        exact = page.select(f"#{item}")
        related = page.select(f'input[id^="{item}_"]')
        if len(exact) > 1 or len(related) > 1:
            raise ValueError(error)
        if not exact and (not related or related[0]["id"] != f"{item}_input"):
            raise ValueError(error)

        # The exact ID is authoritative. A companion input, when present,
        # must corroborate it; the legacy _input alone is also supported.
        values = [field.get("value", "").strip() for field in exact + related]
        if len(set(values)) != 1:
            raise ValueError(error)
        value = values[0]
        try:
            echoed = datetime.strptime(value, FamZooScraper.DATE_FORMAT).date()
        except ValueError:
            raise ValueError(error) from None
        if echoed.strftime(FamZooScraper.DATE_FORMAT) != value:
            raise ValueError(error)
        return echoed

    def get_transactions(self, account, start_date=None, end_date=None):
        """Require the portal to echo the selected card and range before exporting."""
        if not self._session_id:
            raise ValueError("FamZoo sign-in is required before requesting transactions.")
        start = start_date.date() if start_date else date(1900, 1, 1)
        end = end_date.date() if end_date else date.today()
        if start > end:
            raise ValueError("FamZoo start date is after the end date.")

        ranges = [(start, end)]
        transactions = []
        while ranges:
            first, last = ranges.pop()
            if self._exports_requested >= self.MAX_EXPORT_REQUESTS:
                raise ValueError("FamZoo export request limit reached before the full history was verified.")
            self._exports_requested += 1
            try:
                transactions.extend(self._export_range(account, first, last))
            except ExportSaturated:
                if first == last:
                    raise ValueError("A single FamZoo export day reached the row limit.") from None
                middle = first + (last - first) // 2
                ranges.extend(((middle + timedelta(days=1), last), (first, middle)))
        return transactions

    def _export_range(self, account, start, end):
        account_id, label = account
        tx_path = f"f?p=197:17:{self._session_id}"
        filters = (f"P17_ACCOUNTS,P17_START_DATE,P17_END_DATE,P17_ROWS:{quote(account_id, safe='')},"
                   f"{start:{self.DATE_FORMAT}},{end:{self.DATE_FORMAT}},{self.EXPORT_ROW_LIMIT}")
        page = self._html_page(f"{tx_path}::::{filters}", "filtered transactions page")
        selection = self._account_select(page).select("option[selected]")
        if (len(selection) != 1 or selection[0].get("value") != account_id
                or selection[0].get_text(strip=True) != label):
            raise ValueError("FamZoo did not confirm the requested account.")
        if (self._echoed_date(page, "P17_START_DATE") != start
                or self._echoed_date(page, "P17_END_DATE") != end):
            raise ValueError("FamZoo did not confirm both requested dates.")

        limits = page.select("select#P17_ROWS option[selected]")
        if len(limits) != 1 or limits[0].get("value") != str(self.EXPORT_ROW_LIMIT):
            raise ValueError("FamZoo did not confirm the requested export row limit.")

        links = [a["href"] for a in page.select("a[href]")
                 if a.get_text(" ", strip=True) == "Download Spreadsheet"]
        action = self.EXPORT_ACTION.search(links[0]) if len(links) == 1 else None
        if not action:
            raise ValueError("FamZoo transactions page is missing its spreadsheet download.")
        response = self._request("GET", f"{tx_path}:{action[1]}", "spreadsheet download")
        if self._media_type(response) != "text/csv":
            raise ValueError("FamZoo spreadsheet download did not return CSV.")
        try:
            contents = response.content.decode("utf-8-sig")
        except UnicodeError:
            raise ValueError("FamZoo CSV is not valid UTF-8.") from None
        transactions = self._parse_csv(io.StringIO(contents, newline=""), self.EXPORT_COLUMNS,
                                       row_limit=self.EXPORT_ROW_LIMIT)
        for tx in transactions:
            if not start <= tx.date.date() <= end:
                raise ValueError("FamZoo CSV includes a transaction outside the confirmed dates.")
            tx.account = label
        return transactions

    @classmethod
    def count_export_collisions(cls, csv_path: str) -> int:
        """Count potentially distinct groups collapsed by the legacy CSV identity."""
        collisions = set()
        cls._parse_csv_file(csv_path, collisions)
        return len(collisions)

    @classmethod
    def _parse_csv_file(cls, csv_path: str, collisions: Optional[set[str]] = None) -> list[FamZooTransaction]:
        with open(csv_path, "r", encoding="utf-8-sig", newline="") as data:
            return cls._parse_csv(data, {"Transaction Date", "Description", "Amount"}, collisions)

    @classmethod
    def _parse_csv(cls, data, required, collisions=None, *, row_limit=None):
        transactions = []
        seen = {}
        reader = csv.DictReader(data, strict=True)
        try:
            fields = reader.fieldnames or []
            if not required.issubset(fields):
                raise ValueError("FamZoo CSV is missing required transaction columns.")
            if len(fields) != len(set(fields)):
                raise ValueError("FamZoo CSV repeats a column.")
            for count, row in enumerate(reader, start=1):
                if row_limit is not None and count >= row_limit:
                    raise ExportSaturated("FamZoo CSV reached the export row limit.")
                if None in row or None in row.values():
                    raise ValueError(f"Invalid FamZoo CSV row {reader.line_num}")
                try:
                    transaction = cls._parse_csv_row(row)
                except ValueError:
                    raise ValueError(f"Invalid FamZoo CSV row {reader.line_num}") from None
                if transaction:
                    key = transaction.transaction_id
                    if key not in seen:
                        transactions.append(transaction)
                        seen[key] = row
                    elif collisions is not None and row != seen[key]:
                        collisions.add(key)
        except csv.Error:
            raise ValueError(f"Invalid FamZoo CSV near row {reader.line_num}") from None
        return transactions

    @staticmethod
    def _parse_csv_row(row: dict) -> Optional[FamZooTransaction]:
        """Parse a transaction or skip an explicitly excluded row."""
        date_str = (row.get("Transaction Date") or "").strip()
        description = (row.get("Description") or "").strip()
        memo = (row.get("Memo") or "").strip()
        amount_str = (row.get("Amount") or "").strip()

        if not (date_str and description and amount_str):
            raise ValueError("Missing transaction fields")

        for fmt in ("%m/%d/%Y %I:%M:%S %p", "%m/%d/%Y %H:%M:%S", "%m/%d/%Y"):
            try:
                date = datetime.strptime(date_str, fmt)
                break
            except ValueError:
                continue
        else:
            raise ValueError("Invalid transaction date")

        amount = float(re.sub(r'[,$]', '', amount_str))
        if not math.isfinite(amount):
            raise ValueError("Invalid transaction amount")

        # Skip zero amounts (pending transactions)
        if amount == 0:
            return None

        # Skip "Starting Balance" entries
        if "Starting Balance" in description:
            return None

        # Generate unique transaction ID using date (without time) + description + amount
        date_only = date.strftime("%m/%d/%Y")
        hash_input = f"{date_only}{description}{amount}"
        hash_digest = hashlib.md5(hash_input.encode()).hexdigest()[:10]
        transaction_id = f"{date.strftime('%Y%m%d')}_{hash_digest}"

        return FamZooTransaction(
            date=date,
            description=description[:100],
            amount=amount,
            memo=memo[:100] if memo else "",
            transaction_id=transaction_id,
        )

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self._http.close()
