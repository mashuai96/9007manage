import json
import os
import tempfile
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import sync_playwright


ROOT = Path(__file__).resolve().parent.parent
HTML = ROOT / "webui" / "templates" / "index.html"


def fixture_accounts(count):
    return [
        {
            "id": index,
            "email": f"person-{index:04d}@example.invalid",
            "email_source": "imported_openai",
            "archived": True,
            "plan_type": "free",
            "plus_trial_eligible": index % 3 == 0,
            "has_access_token": True,
            "has_openai_password": True,
            "totp_enabled": True,
            "has_credential_line": True,
            "openai_password": "fixture-password",
            "totp_secret": "JBSWY3DPEHPK3PXP",
            "live_check_status": "live",
            "created_at": "2026-11-17T10:00:00",
        }
        for index in range(1, count + 1)
    ]


class AccountSelectionBrowserTests(unittest.TestCase):
    """Real template and JavaScript, with every network request mocked."""

    @classmethod
    def setUpClass(cls):
        cls.playwright = sync_playwright().start()
        executable = os.environ.get("SELECTION_TEST_CHROMIUM")
        default = Path(cls.playwright.chromium.executable_path)
        if not executable and not default.exists():
            cls.playwright.stop()
            raise unittest.SkipTest("Install Playwright Chromium or set SELECTION_TEST_CHROMIUM.")
        cls.browser = cls.playwright.chromium.launch(
            headless=True,
            executable_path=executable,
        )

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.playwright.stop()

    def setUp(self):
        self.rows = fixture_accounts(223)
        self.selection_requests = []
        self.mutations = []
        self.selection_failure_page = None
        self.selection_duplicate_page = None
        self.selection_changed_total_page = None
        self.hold_selection = False
        self.pending_selection = None
        self.hold_account_page = False
        self.pending_account_page = None
        self.page_errors = []
        self.context = self.browser.new_context(viewport={"width": 1440, "height": 1000})
        self.context.add_init_script(
            "localStorage.setItem('gpt_console_active_tab', 'accounts');"
            "window.setInterval = () => 0;"
        )
        self.page = self.context.new_page()
        self.page.on("pageerror", lambda error: self.page_errors.append(str(error)))
        self.page.route("**/*", self.handle_request)

    def tearDown(self):
        self.context.close()
        self.assertEqual(self.page_errors, [])

    def filtered_rows(self, query):
        rows = self.rows
        archived = query.get("archived", ["0"])[0]
        if archived == "only":
            rows = [row for row in rows if row["archived"]]
        elif archived != "all":
            rows = [row for row in rows if not row["archived"]]
        plan = query.get("plan", [""])[0]
        if plan == "plus":
            rows = [row for row in rows if row["plan_type"] == "plus"]
        elif plan == "free_trial":
            rows = [
                row for row in rows
                if row["plan_type"] == "free" and row["plus_trial_eligible"]
            ]
        token_filter = query.get("has_at", [""])[0]
        if token_filter in ("0", "1"):
            rows = [
                row for row in rows
                if row["has_access_token"] == (token_filter == "1")
            ]
        search = query.get("q", [""])[0].lower()
        if search:
            rows = [row for row in rows if search in row["email"].lower()]
        return sorted(rows, key=lambda row: row["id"], reverse=True)

    def handle_request(self, route):
        request = route.request
        parsed = urlsplit(request.url)
        if parsed.path == "/":
            route.fulfill(content_type="text/html; charset=utf-8", body=HTML.read_text("utf-8"))
            return
        if parsed.path in ("/api/accounts", "/api/accounts/plan-check-status"):
            query = parse_qs(parsed.query, keep_blank_values=True)
            page = int(query.get("page", ["1"])[0])
            size = int(query.get("page_size", ["20"])[0])
            rows = self.filtered_rows(query)
            selection = parsed.path == "/api/accounts" and size == 500
            if selection:
                self.selection_requests.append(query)
                if page == self.selection_failure_page:
                    route.fulfill(status=503, json={"ok": False, "error": "fixture failure"})
                    return
                if page == self.selection_duplicate_page:
                    page = 1
            start = (page - 1) * size
            items = []
            for row in rows[start:start + size]:
                item = dict(row)
                if query.get("include_secrets") != ["1"]:
                    item.pop("openai_password")
                    item.pop("totp_secret")
                items.append(item)
            body = {
                "ok": True,
                "items": items,
                "total": len(rows),
                "revision": request.url,
            }
            if selection and page == self.selection_changed_total_page:
                body["total"] += 1
            if selection and self.hold_selection:
                self.pending_selection = (route, body)
            elif not selection and self.hold_account_page and parsed.path == "/api/accounts":
                self.pending_account_page = (route, body)
            else:
                route.fulfill(json=body)
            return
        if request.method == "POST":
            self.mutations.append((parsed.path, request.post_data_json))
        if parsed.path == "/api/accounts/check-live-bulk":
            ids = request.post_data_json["account_ids"]
            route.fulfill(json={"ok": True, "started_count": len(ids), "started": []})
        elif parsed.path == "/api/accounts/live-check-log":
            route.fulfill(json={"ok": True, "running": False, "log": ""})
        else:
            route.fulfill(json={"ok": True, "items": [], "total": 0, "settings": {}})

    def open_accounts(self):
        self.page.goto("http://127.0.0.1:8897/")
        self.page.wait_for_function("!accountsLoading")
        self.page.locator("#showArchivedAccountsV2").click()
        self.page.wait_for_function("!accountsLoading && ACCOUNTS_TOTAL > 0")

    def selected_ids(self):
        return self.page.evaluate("Array.from(ACCOUNT_SELECTED)")

    def select_filtered(self):
        self.page.locator("#btnSelectFilteredAccountsV2").click()
        self.page.wait_for_function("!accountSelectAllLoading")

    def test_cross_page_select_page_deselect_and_clear(self):
        self.open_accounts()
        self.page.locator("#accountsSelectAllV2").check()
        self.assertEqual(len(self.selected_ids()), 20)
        self.select_filtered()
        self.assertEqual(len(self.selected_ids()), 223)
        self.page.evaluate("pagerGoTo('accounts', 2)")
        self.page.wait_for_function("!accountsLoading && ACCOUNTS[0].id === 203")
        self.assertEqual(self.page.locator(".account-row-check:checked").count(), 20)
        self.page.locator("#accountsSelectAllV2").uncheck()
        self.assertEqual(len(self.selected_ids()), 203)
        self.page.locator(".account-row-check").first.check()
        self.assertTrue(self.page.locator("#accountsSelectAllV2").evaluate("node => node.indeterminate"))
        self.page.locator("#btnClearAccountSelectionV2").click()
        self.assertEqual(self.selected_ids(), [])
        self.assertEqual(self.page.evaluate("ACCOUNT_SELECTION_ROWS.size"), 0)
        self.assertEqual(self.page.locator(".account-row-check:checked").count(), 0)

    def test_large_selection_and_bulk_metadata_include_other_pages(self):
        self.rows = fixture_accounts(1205)
        self.open_accounts()
        self.select_filtered()
        self.assertEqual(len(self.selected_ids()), 1205)
        self.assertEqual(len(self.selection_requests), 3)
        self.assertTrue(all("include_secrets" not in query for query in self.selection_requests))
        self.assertFalse(self.page.evaluate(
            "Array.from(ACCOUNT_SELECTION_ROWS.values()).some(row => "
            "'openai_password' in row || 'totp_secret' in row || 'access_token' in row)"
        ))
        self.page.evaluate("copyText = async text => { window.fixtureCopied = text; }")
        self.page.evaluate("copySelectedAccountEmails()")
        self.assertEqual(len(self.page.evaluate("window.fixtureCopied").splitlines()), 1205)
        self.page.evaluate("startImportedCodexBatch()")
        self.assertEqual(self.page.evaluate("HERO_SMS_BATCH.ids.length"), 1205)
        self.assertEqual(self.mutations, [])

    def test_select_all_respects_all_filters(self):
        for row in self.rows:
            row["archived"] = row["id"] % 7 != 0
            row["plan_type"] = "plus" if row["id"] % 5 == 0 else "free"
            row["has_access_token"] = row["id"] % 4 != 0
        self.open_accounts()
        self.page.locator("#showTrialAccountsOnlyV2").click()
        self.page.locator("#accountsAtFilterV2").select_option("1")
        self.page.locator("#qAccountsV2").fill("person-00")
        self.page.wait_for_function("!accountsLoading && ACCOUNTS.every(row => "
                                    "row.id < 100 && row.plan_type === 'free' && "
                                    "row.plus_trial_eligible && row.has_access_token)")
        self.select_filtered()
        expected = {
            row["id"] for row in self.rows if row["archived"] and row["id"] < 100
            and row["plan_type"] == "free" and row["plus_trial_eligible"]
            and row["has_access_token"]
        }
        self.assertEqual(set(self.selected_ids()), expected)
        self.page.locator("#accountsAtFilterV2").select_option("0")
        self.assertEqual(self.selected_ids(), [])
        self.page.wait_for_function("!accountsLoading")
        self.select_filtered()
        self.assertTrue(self.page.evaluate(
            "getSelectedAccounts().every(row => !row.has_access_token)"
        ))

    def test_failed_selection_preserves_existing_selection(self):
        self.rows = fixture_accounts(601)
        self.selection_failure_page = 2
        self.open_accounts()
        self.page.locator("#accountsSelectAllV2").check()
        original = self.selected_ids()
        self.select_filtered()
        self.assertEqual(self.selected_ids(), original)
        self.assertIn("全选失败", self.page.locator("#toast").inner_text())
        self.assertFalse(self.page.locator("#btnSelectFilteredAccountsV2").is_disabled())

    def test_changing_or_duplicate_results_are_not_committed(self):
        self.rows = fixture_accounts(601)
        self.open_accounts()
        self.page.locator("#accountsSelectAllV2").check()
        original = self.selected_ids()
        for field in ("selection_changed_total_page", "selection_duplicate_page"):
            with self.subTest(field=field):
                setattr(self, field, 2)
                self.select_filtered()
                self.assertEqual(self.selected_ids(), original)
                self.assertIn("全选失败", self.page.locator("#toast").inner_text())
                setattr(self, field, None)

    def test_cancel_discards_inflight_selection(self):
        self.open_accounts()
        self.hold_selection = True
        self.page.locator("#btnSelectFilteredAccountsV2").click()
        self.assertTrue(self.page.locator("#btnSelectFilteredAccountsV2").is_disabled())
        self.assertTrue(self.page.locator(".account-row-check").first.is_disabled())
        self.page.locator("#btnClearAccountSelectionV2").click()
        route, body = self.pending_selection
        route.fulfill(json=body)
        self.page.wait_for_function("!accountSelectAllLoading")
        self.assertEqual(self.selected_ids(), [])
        self.assertEqual(self.page.evaluate("ACCOUNT_SELECTION_ROWS.size"), 0)

    def test_filter_change_discards_inflight_selection(self):
        self.open_accounts()
        self.hold_selection = True
        self.page.locator("#btnSelectFilteredAccountsV2").click()
        self.page.locator("#accountsAtFilterV2").select_option("0")
        route, body = self.pending_selection
        route.fulfill(json=body)
        self.page.wait_for_function("!accountSelectAllLoading && !accountsLoading")
        self.assertEqual(self.selected_ids(), [])
        self.assertEqual(self.page.evaluate("ACCOUNTS_TOTAL"), 0)
        self.assertTrue(self.page.locator("#btnSelectFilteredAccountsV2").is_disabled())

    def test_late_page_response_cannot_restore_old_filters(self):
        for row in self.rows:
            row["plan_type"] = "plus" if row["id"] % 5 == 0 else "free"
            row["has_access_token"] = row["id"] % 4 != 0
        self.open_accounts()
        self.hold_account_page = True
        self.page.locator("#showPlusAccountsOnlyV2").click()
        self.page.locator("#accountsAtFilterV2").select_option("0")
        self.hold_account_page = False
        route, body = self.pending_account_page
        route.fulfill(json=body)
        self.page.wait_for_function("!accountsLoading && ACCOUNTS_TOTAL === 11")
        self.assertTrue(self.page.evaluate(
            "ACCOUNTS.every(row => row.plan_type === 'plus' && !row.has_access_token)"
        ))
        self.select_filtered()
        self.assertEqual(set(self.selected_ids()), set(range(20, 221, 20)))

    def test_bulk_update_submits_every_selected_id_once(self):
        self.open_accounts()
        self.select_filtered()
        self.page.evaluate("for (let i = 0; i < 5; i++) renderAccounts()")
        self.page.locator("#btnQuickUpdateAT").click()
        self.page.wait_for_function("!accountsLoading")
        calls = [body for path, body in self.mutations
                 if path == "/api/accounts/check-live-bulk"]
        self.assertEqual(len(calls), 1)
        self.assertEqual(set(calls[0]["account_ids"]), set(range(1, 224)))

    def test_desktop_and_mobile_selection_controls_fit(self):
        self.open_accounts()
        self.select_filtered()
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(os.environ.get("SELECTION_TEST_SCREENSHOTS", temporary))
            output.mkdir(parents=True, exist_ok=True)
            viewports = (
                ("desktop", 1440, 1000),
                ("wide", 1920, 1080),
                ("mobile", 390, 844),
                ("narrow", 320, 720),
            )
            for name, width, height in viewports:
                with self.subTest(viewport=name):
                    self.page.set_viewport_size({"width": width, "height": height})
                    boxes = self.page.locator(
                        ".account-selection-actions > button"
                    ).evaluate_all(
                        "buttons => buttons.map(button => {"
                        "const rect = button.getBoundingClientRect();"
                        "return {left: rect.left, right: rect.right, top: rect.top,"
                        "bottom: rect.bottom, fits: button.scrollWidth <= button.clientWidth};"
                        "})"
                    )
                    self.assertEqual(len(boxes), 2)
                    for box in boxes:
                        self.assertGreaterEqual(box["left"], 0)
                        self.assertLessEqual(box["right"], width)
                        self.assertTrue(box["fits"])
                    self.assertFalse(
                        boxes[0]["left"] < boxes[1]["right"]
                        and boxes[1]["left"] < boxes[0]["right"]
                        and boxes[0]["top"] < boxes[1]["bottom"]
                        and boxes[1]["top"] < boxes[0]["bottom"]
                    )
                    self.page.screenshot(path=str(output / f"{name}.png"), full_page=True)


if __name__ == "__main__":
    unittest.main()
