"""Offline export parsing and filter-selection tests."""
import json
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import requests
from click.testing import CliRunner

from famzoo import FamZooScraper
from main import cli, fetch_transactions


class ExportInputTests(unittest.TestCase):
    def setUp(self):
        self.scraper = FamZooScraper("test", "test", "stub")
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.csv = Path(directory.name) / "export.csv"

    def test_valid_empty_and_pending_exports_remain_empty(self):
        for contents in ("\ufeffTransaction Date,Description,Memo,Amount\n",
                         "Transaction Date,Description,Amount\n11/20/2026,PENDING,0\n"):
            with self.subTest(contents=contents):
                self.csv.write_text(contents)
                self.assertEqual(self.scraper._parse_csv_file(str(self.csv)), [])

    def test_invalid_export_cannot_return_empty_or_partial_success(self):
        header = "Transaction Date,Description,Memo,Amount\n"
        for contents in ("Please sign in again\n", "", header + "11/20/2026,VALID,,-5\nboop,BAD,,invalid\n",
                         header + "11/20/2026,BAD,,NaN\n"):
            with self.subTest(contents=contents):
                self.csv.write_text(contents)
                with self.assertRaisesRegex(ValueError, "FamZoo CSV"):
                    self.scraper._parse_csv_file(str(self.csv))

    def test_export_audit_reports_collisions_without_changing_import(self):
        self.csv.write_text("Transaction Date,Description,Memo,Amount\n"
                            "11/20/2026 08:00:00 AM,PRIVATE,first,-2\n"
                            "11/20/2026 04:00:00 PM,PRIVATE,second,-2\n")
        before = self.csv.read_bytes()
        with patch("main.fetch_transactions", side_effect=AssertionError("network")), \
             patch("main.YNABClient", side_effect=AssertionError("network")):
            result = CliRunner().invoke(cli, ["audit-export", str(self.csv)])
        self.assertEqual(result.exit_code, 1, result.output)
        self.assertEqual(result.output, "Potential legacy identity collisions: 1\n")
        self.assertEqual(self.csv.read_bytes(), before)
        self.assertEqual(len(self.scraper._parse_csv_file(str(self.csv))), 1)


ROOT = "https://app.famzoo.com/ords/"
TX = "f?p=197:17:1234567890"
ACTION = "FLOW_EXCEL_OUTPUT_R4321_en-us"
START = "11/01/2020"
END = date.today().strftime("%m/%d/%Y")
HEADER = "Transaction Date,Description,Memo,Amount\n"
CSV = HEADER + "11/20/2020,SYNTHETIC MERCHANT,,-5\n"


def response(content, media="text/html", status=200):
    reply = requests.Response()
    reply.status_code = status
    reply.headers["Content-Type"] = media
    reply._content = content.encode()
    return reply


def page(selected="1", start=START, end=END, action=ACTION, rows="1000", first_id="1", second_label="2222"):
    return response(
        '<select id="P17_ACCOUNTS">'
        f'<option value="{first_id}" {"selected" if selected == first_id else ""}>Test card 1111</option>'
        f'<option value="2" {"selected" if selected == "2" else ""}>Test card {second_label}</option>'
        '</select>'
        f'<input id="P17_START_DATE_input" value="{start}">'
        f'<input id="P17_END_DATE_input" value="{end}">'
        f'<select id="P17_ROWS"><option value="{rows}" selected>Rows</option></select>'
        f'<a href="f?dummy=1&amp;widgetAction={action}">Download Spreadsheet</a>'
    )


class HTTPSExportTests(unittest.TestCase):
    def setUp(self):
        self.config = SimpleNamespace(famzoo_family_name="synthetic-family",
                                      famzoo_member_name="synthetic-member",
                                      famzoo_password="dummy-password",
                                      famzoo_account_names=["1111", "2222"],
                                      ynab_budget_id="dummy-budget", ynab_account_id="dummy-account")
        self.login_page = response('<input id="pInstance" value="9876543210">')
        self.signin = response(json.dumps({"fieldErrors": [], "url": "f?p=197:31:1234567890"}),
                               "application/json")
        self.bootstrap = response("<title>Synthetic account landing page</title>")
        self.start = datetime(2020, 11, 1)

    @staticmethod
    def redirect(location, status=302):
        reply = response("", status=status)
        reply.headers["Location"] = location
        return reply

    def test_one_login_fetches_both_accounts_with_distinct_source_ids(self):
        with patch("requests.Session.request", autospec=True,
                   side_effect=[self.login_page, self.signin, self.redirect("f?p=197:70:2234567890:::::"),
                                self.bootstrap, page(), page(),
                                response(CSV, "text/csv"), page("2"), response(CSV, "text/csv")]) as http:
            txs, labels = fetch_transactions(self.config, self.start)
        self.assertEqual(labels, ["Test card 1111", "Test card 2222"])
        self.assertEqual([tx.account for tx in txs], labels)
        legacy_id = FamZooScraper._parse_csv_row(
            {"Transaction Date": "11/20/2020", "Description": "SYNTHETIC MERCHANT", "Amount": "-5"}
        ).transaction_id
        self.assertEqual([tx.legacy_transaction_id for tx in txs], [legacy_id, legacy_id])
        self.assertNotEqual(txs[0].transaction_id, txs[1].transaction_id)

        filters = "P17_ACCOUNTS,P17_START_DATE,P17_END_DATE,P17_ROWS"
        self.assertEqual([call.args[1:] for call in http.call_args_list], [
            ("GET", ROOT + "f?p=197:101"), ("POST", ROOT + "wwv_flow.show"),
            ("GET", ROOT + "f?p=197:70:1234567890"), ("GET", ROOT + "f?p=197:70:2234567890:::::"),
            ("GET", ROOT + TX),
            ("GET", f"{ROOT}{TX}::::{filters}:1,{START},{END},1000"), ("GET", f"{ROOT}{TX}:{ACTION}"),
            ("GET", f"{ROOT}{TX}::::{filters}:2,{START},{END},1000"), ("GET", f"{ROOT}{TX}:{ACTION}"),
        ])
        session = http.call_args_list[0].args[0]
        self.assertTrue(all(call.args[0] is session for call in http.call_args_list))
        cookie = next(iter(session.cookies))
        self.assertEqual((cookie.name, cookie.value, cookie.secure), ("FZ_TEST", "Y", True))
        for call in http.call_args_list:
            self.assertEqual(call.kwargs["timeout"], (10, 30))
            self.assertFalse(call.kwargs["allow_redirects"])
            self.assertEqual(call.kwargs["headers"], {
                "User-Agent": "Mozilla/5.0", "Origin": "https://app.famzoo.com",
                "Referer": ROOT + "f?p=197:101", "X-Requested-With": "XMLHttpRequest",
            })
            if call.args[1] == "GET":
                self.assertNotIn("data", call.kwargs)
                self.assertNotIn("dummy-password", repr(call.kwargs))
        credentials = http.call_args_list[1].kwargs
        self.assertEqual(credentials["data"], {
            "p_request": "APPLICATION_PROCESS=FZ_AJAX_PG_SIGNIN_SIGNIN", "p_instance": "9876543210",
            "p_flow_id": "197", "p_flow_step_id": "101", "x01": "synthetic-family",
            "x02": "synthetic-member", "x03": "dummy-password", "x04": "N",
        })

    def test_refused_signin_does_not_retry_or_show_provider_payload(self):
        refusal = response('{"fieldErrors":["dummy-password"],"url":"f?p=197:70:1234567890"}')
        for reply, error in [(refusal, "refused sign-in"), (response("", status=403), "HTTP 403")]:
            with self.subTest(error=error), patch("requests.Session.request",
                                                  side_effect=[self.login_page, reply]) as http:
                with self.assertRaisesRegex(ValueError, error) as failure:
                    fetch_transactions(self.config, self.start)
                self.assertNotIn("dummy-password", str(failure.exception))
                self.assertEqual(http.call_count, 2)

    def test_invalid_signin_url_is_never_requested(self):
        for target in ("https://example.com/ords/f?p=197:70:1234567890",
                       "http://app.famzoo.com/ords/f?p=197:70:1234567890",
                       "f?p=197:101:1234567890", "f?p=197:70:bad"):
            signin = response(json.dumps({"fieldErrors": [], "url": target}))
            with self.subTest(target=target), patch("requests.Session.request",
                                                   side_effect=[self.login_page, signin]) as http:
                with self.assertRaisesRegex(ValueError, "valid session URL"):
                    fetch_transactions(self.config, self.start)
                self.assertEqual(http.call_count, 2)

    def test_unknown_second_account_stops_before_downloading_first(self):
        self.config.famzoo_account_names[1] = "missing"
        with patch("requests.Session.request",
                   side_effect=[self.login_page, self.signin, self.bootstrap, page()]) as http:
            with self.assertRaisesRegex(ValueError, "matched 0 accounts"):
                fetch_transactions(self.config, self.start)
        self.assertEqual(http.call_count, 4)

    def test_false_account_or_date_echo_never_downloads_csv(self):
        for filtered, error in [(page("2"), "requested account"),
                                (page(start="11/02/2020"), "requested dates"),
                                (page(end="11/22/2020"), "requested dates"),
                                (page(end=""), "requested dates"),
                                (page(rows="100"), "requested export row limit"),
                                (response("<title>Sign In</title>"), "account selector"),
                                (page(action="unexpected"), "spreadsheet download")]:
            with self.subTest(error=error), patch("requests.Session.request",
                    side_effect=[self.login_page, self.signin, self.bootstrap, page(), filtered]) as http:
                with self.assertRaisesRegex(ValueError, error):
                    fetch_transactions(self.config, self.start)
                self.assertEqual(http.call_count, 5)

    @staticmethod
    def exact_date_markup(start_markup, end_markup):
        filtered = page()
        for item, value, markup in (("START", START, start_markup), ("END", END, end_markup)):
            old = f'<input id="P17_{item}_DATE_input" value="{value}">'
            filtered._content = filtered.content.replace(old.encode(), markup.encode())
        return filtered

    def test_exact_date_elements_and_companions_allow_verified_export(self):
        self.config.famzoo_account_names = ["1111"]
        for shape in ("exact input", "exact custom element", "custom element with companion"):
            markup = []
            for item, value in (("START", START), ("END", END)):
                if shape == "exact input":
                    field = f'<input id="P17_{item}_DATE" value="{value}">'
                else:
                    field = f'<apex-date-picker id="P17_{item}_DATE" value="{value}"></apex-date-picker>'
                if shape == "custom element with companion":
                    field += f'<input id="P17_{item}_DATE_display" value="{value}">'
                markup.append(field)
            with self.subTest(shape=shape), patch(
                "requests.Session.request", side_effect=[
                    self.login_page, self.signin, self.bootstrap, page(),
                    self.exact_date_markup(*markup), response(CSV, "text/csv"),
                ]
            ) as http:
                transactions, _ = fetch_transactions(self.config, self.start)
                self.assertEqual(len(transactions), 1)
                self.assertEqual(http.call_args.args[1], f"{ROOT}{TX}:{ACTION}")

    def test_ambiguous_or_missing_date_echo_never_downloads_or_writes_state(self):
        primary = f'<apex-date-picker id="P17_START_DATE" value="{START}"></apex-date-picker>'
        companion = f'<input id="P17_START_DATE_display" value="{START}">'
        end = f'<apex-date-picker id="P17_END_DATE" value="{END}"></apex-date-picker>'
        cases = {
            "suffix alone": companion,
            "duplicate exact IDs": primary + primary,
            "duplicate companions": primary + companion + companion,
            "missing primary value": '<apex-date-picker id="P17_START_DATE"></apex-date-picker>' + companion,
            "missing companion value": primary + '<input id="P17_START_DATE_display">',
            "conflicting companion": primary + '<input id="P17_START_DATE_display" value="11/02/2020">',
            "conflicting legacy input": primary + '<input id="P17_START_DATE_input" value="11/02/2020">',
            "missing field": "",
            "invalid calendar day": primary.replace(START, "11/31/2020"),
            "different requested date": primary.replace(START, "11/02/2020"),
        }
        runner = CliRunner()
        for label, start in cases.items():
            with (
                self.subTest(label=label), runner.isolated_filesystem(),
                patch("main.Config.from_env", return_value=self.config),
                patch("main.YNABClient", side_effect=AssertionError("unexpected YNAB access")) as ynab,
                patch("requests.Session.request", side_effect=[
                    self.login_page, self.signin, self.bootstrap, page(), self.exact_date_markup(start, end),
                ]) as http,
            ):
                result = runner.invoke(cli, ["sync", "--since", "2020-11-01"])
                self.assertEqual(result.exit_code, 1, result.output)
                self.assertIn("did not confirm both requested dates", result.output)
                self.assertEqual(http.call_count, 5)
                self.assertFalse(Path(".famzoo_sync_state.json").exists())
                ynab.assert_not_called()

    def test_second_export_failure_never_reaches_ynab_or_writes_state(self):
        cases = [(response("<title>Sign In</title>"), "did not return CSV"),
                 (response("<html>unexpected</html>", "text/csv"), "missing required transaction columns"),
                 (response("Transaction Date,Description,Amount\n", "text/csv"), "missing required transaction columns"),
                 (response(CSV + "bad-date,INVALID,,-2\n", "text/csv"), "Invalid FamZoo CSV row"),
                 (response(CSV + "10/31/2020,OUTSIDE,,-2\n", "text/csv"), "outside the confirmed dates"),
                 (requests.ReadTimeout("private body"), "spreadsheet download timed out")]
        runner = CliRunner()
        for bad_csv, error in cases:
            with self.subTest(error=error), runner.isolated_filesystem(), \
                 patch("main.Config.from_env", return_value=self.config), \
                 patch("main.YNABClient", side_effect=AssertionError("unexpected YNAB access")) as ynab, \
                 patch("requests.Session.request", side_effect=[
                     self.login_page, self.signin, self.bootstrap, page(), page(), response(CSV, "text/csv"), page("2"), bad_csv
                 ]) as http:
                result = runner.invoke(cli, ["sync", "--since", "2020-11-01"])
                self.assertEqual(result.exit_code, 1, result.output)
                self.assertIn(error, result.output)
                self.assertNotIn("private body", result.output)
                self.assertNotIn("No transactions", result.output)
                self.assertFalse(Path(".famzoo_sync_state.json").exists())
                self.assertEqual(http.call_count, 8)
                ynab.assert_not_called()


    def test_saturated_export_splits_into_adjacent_verified_ranges(self):
        first, last = datetime(2020, 11, 19), datetime(2020, 11, 20)
        capped = response(HEADER + ("11/19/2020,PENDING,,0\n" * 1000), "text/csv")
        replies = [page(start="11/19/2020", end="11/20/2020"), capped,
                   page(start="11/19/2020", end="11/19/2020"),
                   response(HEADER + "11/19/2020,SYNTHETIC FIRST,,-5\n", "text/csv"),
                   page(start="11/20/2020", end="11/20/2020"), response(CSV, "text/csv")]
        with FamZooScraper("test", "test", "stub") as scraper, \
             patch("requests.Session.request", side_effect=replies) as http:
            scraper._session_id = "1234567890"
            txs = scraper.get_transactions(("1", "Test card 1111"), first, last)
        self.assertEqual([tx.date.day for tx in txs], [19, 20])
        urls = [call.args[1] for call in http.call_args_list[::2]]
        self.assertEqual([url.split(":")[-1] for url in urls], [
            "1,11/19/2020,11/20/2020,1000",
            "1,11/19/2020,11/19/2020,1000",
            "1,11/20/2020,11/20/2020,1000",
        ])

    def test_saturation_fails_closed_when_split_cannot_finish(self):
        first, last = datetime(2020, 11, 19), datetime(2020, 11, 20)
        capped = response(HEADER + ("11/19/2020,PENDING,,0\n" * 1000), "text/csv")
        for budget, second_response, error in [
            (2, response(CSV, "text/csv"), "request limit reached"),
            (3, capped, "single FamZoo export day"),
            (3, response("<html>unexpected</html>"), "did not return CSV"),
        ]:
            with self.subTest(error=error), FamZooScraper("test", "test", "stub") as scraper, \
                 patch("requests.Session.request", side_effect=[
                     page(start="11/19/2020", end="11/20/2020"), capped,
                     page(start="11/19/2020", end="11/19/2020"), response(HEADER, "text/csv"),
                     page(start="11/20/2020", end="11/20/2020"), second_response
                 ]) as http:
                scraper._session_id = "1234567890"
                scraper.MAX_EXPORT_REQUESTS = budget
                with self.assertRaisesRegex(ValueError, error):
                    scraper.get_transactions(("1", "Test card 1111"), first, last)
                self.assertEqual(http.call_count, budget * 2)


    def test_source_identity_survives_provider_option_churn(self):
        self.config.famzoo_account_names = ["1111"]
        identities = []
        for provider_id in ("1", "rotated-option"):
            with patch("requests.Session.request", side_effect=[
                self.login_page, self.signin, self.bootstrap, page(first_id=provider_id),
                page(first_id=provider_id, selected=provider_id), response(CSV, "text/csv"),
            ]) as http:
                [tx], _ = fetch_transactions(self.config, self.start)
            identities.append((tx.source_card, tx.transaction_id))
            self.assertIn(f":{provider_id},", http.call_args_list[4].args[1])
        self.assertEqual(identities[0], identities[1])

    def test_duplicate_suffix_fails_before_any_export(self):
        # Account name may disambiguate a label, but cannot make a masked key unique.
        self.config.famzoo_account_names = ["primary"]
        discovery = response('<select id="P17_ACCOUNTS">'
                             '<option value="1">Primary 1111</option>'
                             '<option value="2">Secondary 1111</option></select>')
        with patch("requests.Session.request", side_effect=[self.login_page, self.signin, self.bootstrap, discovery]) as http:
            with self.assertRaisesRegex(ValueError, "unique four-digit suffix"):
                fetch_transactions(self.config, self.start)
        self.assertEqual(http.call_count, 4)


    def test_signin_post_never_follows_redirects_or_resends_credentials(self):
        for code in (301, 302, 303, 307, 308):
            with self.subTest(code=code), patch("requests.Session.request", side_effect=[
                self.login_page, self.redirect("/ords/f?p=197:70:2234567890", code),
            ]) as http:
                with self.assertRaisesRegex(ValueError, f"sign-in failed .*HTTP {code}"):
                    fetch_transactions(self.config, self.start)
                self.assertEqual(http.call_count, 2)
                self.assertEqual(http.call_args.args[:2], ("POST", ROOT + "wwv_flow.show"))
                self.assertFalse(http.call_args.kwargs["allow_redirects"])

    def test_unsafe_bootstrap_redirects_never_reach_state_or_ynab(self):
        for target in (
            "https://outside.example/ords/f?p=197:70:2234567890",
            "http://app.famzoo.com/ords/f?p=197:70:2234567890",
            "//app.famzoo.com:443/ords/f?p=197:70:2234567890",
            "https://app.famzoo.com@outside.example/ords/f?p=197:70:2234567890",
            "/ords/wwv_flow.show?p=197:70:2234567890",
            "/ords/f?p=197:101:2234567890",
            "/ords/f?p=197:17:2234567890",
            "/ords/f?p=197:70:2234567890:ACTION",
            "/ords/f?p=197:70:2234567890:%46LOW_EXCEL_OUTPUT_R123_en-us",
            "/ords/f?p=197:70:2234567890::::ITEM:VALUE",
            "/ords/f?p=197:70:2234567890&p=197:70:3234567890",
            "/ords/f?p=197:70:2234567890#fragment",
            "",
        ):
            runner = CliRunner()
            with self.subTest(target=target), runner.isolated_filesystem(), patch(
                "main.Config.from_env", return_value=self.config
            ), patch("main.YNABClient", side_effect=AssertionError("unexpected YNAB access")) as ynab, patch(
                "requests.Session.request", side_effect=[self.login_page, self.signin, self.redirect(target)]
            ) as http:
                result = runner.invoke(cli, ["sync", "--since", "2020-11-01"])
                self.assertEqual(result.exit_code, 1, result.output)
                self.assertIn("unsafe navigation redirect", result.output)
                self.assertFalse(Path(".famzoo_sync_state.json").exists())
                self.assertEqual(http.call_count, 3)
                ynab.assert_not_called()

    def test_bootstrap_rejects_redirect_loop_and_limits_distinct_hops(self):
        for locations, total in (
            (["?p=197:70:2234567890", "?p=197:70:1234567890"], 4),
            ([f"?p=197:70:{n}" for n in range(2234567890, 2234567895)], 7),
        ):
            with self.subTest(locations=locations), patch("requests.Session.request", side_effect=[
                self.login_page, self.signin, *(self.redirect(url) for url in locations),
            ]) as http:
                with self.assertRaisesRegex(ValueError, "navigation redirect limit reached"):
                    fetch_transactions(self.config, self.start)
                self.assertEqual(http.call_count, total)

    def test_accounts_filters_and_downloads_do_not_follow_redirects(self):
        for preceding, stage in (
            ([], "transactions page"),
            ([page()], "filtered transactions page"),
            ([page(), page()], "spreadsheet download"),
        ):
            with self.subTest(stage=stage), patch("requests.Session.request", side_effect=[
                self.login_page, self.signin, self.bootstrap, *preceding,
                self.redirect("f?p=197:70:2234567890"),
            ]) as http:
                with self.assertRaisesRegex(ValueError, f"{stage} failed .*HTTP 302"):
                    fetch_transactions(self.config, self.start)
                self.assertEqual(http.call_count, 4 + len(preceding))
