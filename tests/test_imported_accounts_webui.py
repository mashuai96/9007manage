import unittest
from unittest.mock import patch

from webui.app import _compact_account_for_list, create_app


class ImportedAccountWebUiTests(unittest.TestCase):
    def setUp(self):
        # App startup recovery must never touch a running instance's account queue.
        for name in ("recover_interrupted_plan_checks", "recover_interrupted_extract_links",
                     "recover_interrupted_live_checks", "recover_interrupted_codex_agents"):
            recovery = patch(f"webui.app.db.{name}", return_value=0)
            recovery.start()
            self.addCleanup(recovery.stop)
        self.app = create_app(auth_code="test-auth")
        self.client = self.app.test_client()
        self.headers = {"X-Auth-Code": "test-auth"}

    @patch("webui.app.db.upsert_imported_accounts", return_value={"inserted": 1, "updated": 0})
    def test_import_endpoint_deduplicates_and_returns_safe_counts(self, upsert):
        response = self.client.post(
            "/api/accounts/import",
            json={
                "text": (
                    "user@example.com----first-private-value----JBSWY3DPEHPK3PXP\n"
                    "user@example.com----last-private-value----JBSWY3DPEHPK3PXP"
                )
            },
            headers=self.headers,
        )

        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertEqual(body["inserted"], 1)
        self.assertEqual(body["parsed"], 1)
        self.assertEqual(body["skipped"], 1)
        self.assertEqual(body["invalid"], 0)
        self.assertNotIn("private-value", response.get_data(as_text=True))
        records = upsert.call_args.args[0]
        self.assertEqual(records[0].openai_password, "last-private-value")

    def test_import_endpoint_rejects_all_invalid_rows_safely(self):
        response = self.client.post(
            "/api/accounts/import",
            json={"text": "user@example.com----private-value----invalid!"},
            headers=self.headers,
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json()["invalid"], 1)
        self.assertNotIn("private-value", response.get_data(as_text=True))

    def test_compact_account_contains_flags_not_secrets(self):
        result = _compact_account_for_list({
            "id": 1,
            "email": "user@example.com",
            "openai_password": "secret-password",
            "totp_secret": "BASE32SECRET",
            "access_token": "secret-token",
        })

        self.assertTrue(result["has_openai_password"])
        self.assertTrue(result["totp_enabled"])
        self.assertTrue(result["has_access_token"])
        self.assertTrue(result["has_credential_line"])
        self.assertNotIn("openai_password", result)
        self.assertNotIn("totp_secret", result)
        self.assertNotIn("access_token", result)

    def test_compact_account_can_include_login_secrets_for_account_ui(self):
        result = _compact_account_for_list({
            "id": 1,
            "email": "user@example.com",
            "openai_password": "visible-password",
            "totp_secret": "JBSWY3DPEHPK3PXP",
            "access_token": "must-stay-hidden",
        }, include_login_secrets=True)

        self.assertEqual(result["openai_password"], "visible-password")
        self.assertEqual(result["totp_secret"], "JBSWY3DPEHPK3PXP")
        self.assertNotIn("access_token", result)

    @patch("webui.app.db.list_accounts_page")
    def test_paged_account_ui_can_request_login_secrets_and_at_filter(self, list_accounts_page):
        list_accounts_page.return_value = {
            "items": [{
                "id": 1,
                "email": "user@example.com",
                "openai_password": "visible-password",
                "totp_secret": "JBSWY3DPEHPK3PXP",
                "access_token": "account-token",
            }],
            "total": 1,
        }

        response = self.client.get(
            "/api/accounts?paged=1&include_secrets=1&has_at=1",
            headers=self.headers,
        )

        self.assertEqual(response.status_code, 200)
        item = response.get_json()["items"][0]
        self.assertEqual(item["openai_password"], "visible-password")
        self.assertEqual(item["totp_secret"], "JBSWY3DPEHPK3PXP")
        self.assertNotIn("access_token", item)
        self.assertEqual(list_accounts_page.call_args.kwargs["at_filter"], "1")

    def test_compact_imported_account_distinguishes_pending_auth_from_proxy_failure(self):
        result = _compact_account_for_list({
            "id": 1,
            "email": "user@example.com",
            "email_source": "imported_openai",
            "openai_password": "secret-password",
            "totp_secret": "BASE32SECRET",
            "access_token": "",
            "codex_status": "",
            "live_check_status": "failed",
            "live_check_error": "ProxyError: Proxy CONNECT aborted",
        })

        self.assertTrue(result["needs_codex_authorization"])
        self.assertEqual(result["live_check_failure_kind"], "proxy")

    def test_compact_registered_account_with_credentials_needs_codex_authorization(self):
        result = _compact_account_for_list({
            "id": 2,
            "email": "registered@example.com",
            "email_source": "generic_api",
            "openai_password": "secret-password",
            "totp_secret": "BASE32SECRET",
            "codex_status": "skipped",
        })

        self.assertTrue(result["needs_codex_authorization"])

    @patch("webui.app.live_check_service.enqueue_account_live_check")
    @patch("webui.app.db.get_account")
    def test_live_check_queues_imported_account_with_password_and_totp(self, get_account, enqueue):
        get_account.return_value = {
            "id": 1,
            "email": "user@example.com",
            "email_source": "imported_openai",
            "openai_password": "private-password",
            "totp_secret": "JBSWY3DPEHPK3PXP",
        }
        enqueue.return_value = {"accepted": True}

        response = self.client.post(
            "/api/accounts/check-live-bulk",
            json={"account_ids": [1], "workers": 1},
            headers=self.headers,
        )

        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.get_json()["started_count"], 1)
        self.assertEqual(response.get_json()["skipped"], [])
        enqueue.assert_called_once_with(
            account_id=1,
            email="user@example.com",
            trigger="manual",
            proxy=None,
            force_refresh=True,
        )

    @patch("webui.app.live_check_service.enqueue_account_live_check")
    @patch("webui.app.db.get_account")
    def test_live_check_skips_imported_account_missing_password_or_totp(self, get_account, enqueue):
        get_account.return_value = {
            "id": 1,
            "email": "user@example.com",
            "email_source": "imported_openai",
            "openai_password": "private-password",
            "totp_secret": "",
        }

        response = self.client.post(
            "/api/accounts/check-live-bulk",
            json={"account_ids": [1]},
            headers=self.headers,
        )

        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.get_json()["started_count"], 0)
        self.assertIn("缺少 OpenAI 密码或 TOTP", response.get_json()["skipped"][0]["reason"])
        enqueue.assert_not_called()

    @patch("webui.app.db.list_accounts")
    def test_unpaged_account_list_is_redacted(self, list_accounts):
        list_accounts.return_value = [{
            "id": 1,
            "email": "user@example.com",
            "openai_password": "secret-password",
            "totp_secret": "BASE32SECRET",
            "access_token": "secret-token",
        }]

        response = self.client.get("/api/accounts", headers=self.headers)

        self.assertEqual(response.status_code, 200)
        rendered = response.get_data(as_text=True)
        self.assertNotIn("secret-password", rendered)
        self.assertNotIn("BASE32SECRET", rendered)
        self.assertNotIn("secret-token", rendered)
        self.assertTrue(response.get_json()[0]["has_openai_password"])

    @patch("webui.app.db.get_account")
    def test_copy_line_secret_uses_password_totp_format_without_token(self, get_account):
        get_account.return_value = {
            "id": 1,
            "email": "user@example.com",
            "openai_password": "real-password",
            "totp_secret": "JBSWY3DPEHPK3PXP",
            "access_token": "must-not-be-exported",
        }

        response = self.client.get(
            "/api/accounts/1/secret?field=copy_line",
            headers=self.headers,
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.get_json()["value"],
            "user@example.com----real-password----JBSWY3DPEHPK3PXP",
        )
        self.assertNotIn("must-not-be-exported", response.get_data(as_text=True))

    @patch("webui.app.db.get_account")
    def test_password_and_totp_secrets_are_available_on_demand(self, get_account):
        get_account.return_value = {
            "id": 1,
            "email": "user@example.com",
            "openai_password": "real-password",
            "totp_secret": "JBSWY3DPEHPK3PXP",
        }

        password = self.client.get(
            "/api/accounts/1/secret?field=openai_password",
            headers=self.headers,
        )
        totp = self.client.get(
            "/api/accounts/1/secret?field=totp_secret",
            headers=self.headers,
        )

        self.assertEqual(password.status_code, 200)
        self.assertEqual(password.get_json()["value"], "real-password")
        self.assertEqual(totp.status_code, 200)
        self.assertEqual(totp.get_json()["value"], "JBSWY3DPEHPK3PXP")

    def test_accounts_page_contains_import_modal_contract(self):
        response = self.client.get("/", headers=self.headers)
        html = response.get_data(as_text=True)

        self.assertIn('id="btnImportAccountsV2"', html)
        self.assertIn('id="accountsImportModal"', html)
        self.assertIn("email----OpenAI密码----TOTP密钥", html)
        self.assertIn("/api/accounts/import", html)

    def test_accounts_page_contains_manual_imported_codex_action(self):
        response = self.client.get("/", headers=self.headers)
        html = response.get_data(as_text=True)

        self.assertIn('id="btnStartImportedCodexV2"', html)
        self.assertIn("开始接码/授权", html)
        self.assertIn("/api/codex/imported-bulk", html)

    def test_accounts_page_contains_selected_at_download(self):
        response = self.client.get("/", headers=self.headers)
        html = response.get_data(as_text=True)

        self.assertIn('id="btnDownloadSelectedAtV2"', html)
        self.assertIn("downloadSelectedAccountAt", html)
        self.assertIn("fetchAccountSecrets(ids, 'access_token')", html)
        self.assertIn("access-tokens-selected-", html)

        legacy = self.client.get("/?ui=legacy", headers=self.headers).get_data(as_text=True)
        self.assertIn('id="btnDownloadSelectedAt"', legacy)
        self.assertIn("downloadSelectedAccountAt", legacy)

    def test_accounts_page_contains_password_and_totp_secret_columns(self):
        html = self.client.get("/", headers=self.headers).get_data(as_text=True)

        self.assertIn('<th class="col-password">密码</th>', html)
        self.assertIn('<th class="col-totp-secret">长期密钥</th>', html)
        self.assertIn("include_secrets=1", html)
        self.assertIn('title="${esc(value)}">${esc(value)}</span>', html)
        self.assertNotIn("data-account-reveal-secret", html)

        legacy = self.client.get("/?ui=legacy", headers=self.headers).get_data(as_text=True)
        self.assertIn("<th>密码</th><th>长期密钥</th>", legacy)
        self.assertIn("include_secrets=1", legacy)
        self.assertIn('title="${esc(value)}">${esc(value)}</span>', legacy)
        self.assertNotIn("data-account-reveal-secret", legacy)

    def test_accounts_page_contains_token_column_at_filter_copy_and_update(self):
        html = self.client.get("/", headers=self.headers).get_data(as_text=True)

        self.assertIn('<th class="col-token">Token</th>', html)
        self.assertNotIn('title="纯协议重新登录', html)
        self.assertNotIn('title="纯协议使用账号密码', html)
        self.assertIn('id="accountsAtFilterV2"', html)
        self.assertIn('id="btnCopySelectedAtV2"', html)
        self.assertIn('id="btnCheckSelectedLiveV2"', html)
        self.assertIn("copySelectedAccountAt", html)
        self.assertIn("has_at=${encodeURIComponent(ACCOUNT_AT_FILTER)}", html)
        self.assertIn("data-account-live-check", html)
        self.assertIn("r.has_openai_password && r.totp_enabled", html)
        self.assertNotIn("导入账号不支持邮箱 OTP 更新 AT", html)

        legacy = self.client.get("/?ui=legacy", headers=self.headers).get_data(as_text=True)
        self.assertIn("<th>AT</th>", legacy)
        self.assertNotIn('title="纯协议重新登录', legacy)
        self.assertNotIn('title="纯协议使用账号密码', legacy)
        self.assertIn('id="accountsAtFilter"', legacy)
        self.assertIn('id="btnCopySelectedAt"', legacy)
        self.assertIn('id="btnCheckSelectedLive"', legacy)
        self.assertIn("copySelectedAccountAt", legacy)
        self.assertIn("has_at=${encodeURIComponent(ACCOUNT_AT_FILTER)}", legacy)
        self.assertIn("r.has_openai_password && r.totp_enabled", legacy)
        self.assertNotIn("导入账号不支持邮箱 OTP 更新 AT", legacy)

    def test_accounts_page_contains_hero_sms_country_price_picker_contract(self):
        response = self.client.get("/", headers=self.headers)
        html = response.get_data(as_text=True)

        self.assertIn('id="heroSmsPickerModal"', html)
        self.assertIn('id="heroSmsCountry"', html)
        self.assertIn('id="heroSmsMaxPrice"', html)
        self.assertIn("/api/sms/hero-options", html)
        self.assertIn("sms_country", html)
        self.assertIn("sms_max_price", html)
        self.assertIn("待 Codex 授权", html)
        self.assertIn("查活: 代理失败", html)
        self.assertNotIn("选中的账号不是“导入账号”", html)


if __name__ == "__main__":
    unittest.main()
