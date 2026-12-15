import inspect
import tempfile
import threading
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import Mock, patch

from webui.app import create_app


READY_ACCOUNT = {
    "id": 1,
    "email": "ready@example.com",
    "email_source": "imported_openai",
    "openai_password": "private-password",
    "totp_secret": "JBSWY3DPEHPK3PXP",
}

BATCH_SMS = {"sms_country": "187", "sms_max_price": "0.22"}


class DeferredThread:
    def __init__(self, *args, **kwargs):
        self.kwargs = kwargs

    def start(self):
        pass


class ImmediateThread:
    def __init__(self, *args, **kwargs):
        self.target = kwargs.get("target")
        self.args = kwargs.get("args", ())

    def start(self):
        self.target(*self.args)


class InlineFuture:
    def __init__(self, value=None, error=None):
        self.value = value
        self.error = error

    def result(self):
        if self.error:
            raise self.error
        return self.value


class InlineExecutor:
    def __init__(self, *args, **kwargs):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def submit(self, fn, *args, **kwargs):
        try:
            return InlineFuture(value=fn(*args, **kwargs))
        except Exception as exc:
            return InlineFuture(error=exc)


class ImportedCodexBatchTests(unittest.TestCase):
    def setUp(self):
        self.app = create_app(auth_code="test-auth")
        self.client = self.app.test_client()
        self.headers = {"X-Auth-Code": "test-auth"}

    @patch("webui.app.sms_provider.list_hero_sms_options")
    def test_hero_options_endpoint_returns_safe_live_catalog(self, list_options):
        list_options.return_value = [{
            "country": "187",
            "name": "美国",
            "name_en": "United States",
            "price": "0.22",
            "count": 30,
            "physical_count": 2,
        }]

        with patch("webui.app.codex_config.SMS_PROVIDER", "hero"), patch(
            "webui.app.codex_config.HERO_SMS_API_KEY", "private-hero-key"
        ):
            response = self.client.get("/api/sms/hero-options", headers=self.headers)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["options"][0]["country"], "187")
        self.assertNotIn("private-hero-key", response.get_data(as_text=True))
        list_options.assert_called_once_with(service="dr")

    @patch("webui.app.threading.Thread", DeferredThread)
    @patch("webui.app._imported_batch_config_error", return_value=None)
    @patch("webui.app.codex_retry_service.reserve", return_value=True)
    @patch("webui.app.proxy_registry.reserve")
    @patch("webui.app.db.get_account")
    def test_batch_starts_ready_account_and_skips_proxy_shortage(
        self,
        get_account,
        reserve_proxy,
        _reserve_email,
        _config_error,
    ):
        get_account.side_effect = [
            READY_ACCOUNT,
            {**READY_ACCOUNT, "id": 2, "email": "second@example.com"},
        ]
        reserve_proxy.side_effect = ["http://u:p@host:3010", None]

        response = self.client.post(
            "/api/codex/imported-bulk",
            json={"account_ids": [1, 2], "workers": 2, **BATCH_SMS},
            headers=self.headers,
        )

        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertEqual(body["started_count"], 1)
        self.assertEqual(body["started"][0]["email"], "ready@example.com")
        self.assertEqual(body["skipped"][0]["email"], "second@example.com")
        self.assertNotIn("private-password", response.get_data(as_text=True))

    @patch("webui.app.threading.Thread", DeferredThread)
    @patch("webui.app._imported_batch_config_error", return_value=None)
    @patch("webui.app.codex_retry_service.reserve", return_value=True)
    @patch("webui.app.proxy_registry.reserve", return_value="http://u:p@host:3010")
    @patch("webui.app.db.get_account")
    def test_batch_starts_registered_account_with_saved_credentials(
        self,
        get_account,
        _reserve_proxy,
        _reserve_email,
        _config_error,
    ):
        get_account.return_value = {
            **READY_ACCOUNT,
            "email_source": "generic_api",
        }

        response = self.client.post(
            "/api/codex/imported-bulk",
            json={"account_ids": [1], "workers": 1, **BATCH_SMS},
            headers=self.headers,
        )

        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertEqual(body["started_count"], 1)
        self.assertEqual(body["started"][0]["email"], "ready@example.com")
        self.assertEqual(body["message"], "已启动 1 个账号，并发 1")

    @patch("webui.app._imported_batch_config_error", return_value=None)
    @patch("webui.app.codex_retry_service.reserve")
    @patch("webui.app.proxy_registry.reserve")
    @patch("webui.app.db.get_account")
    def test_batch_skips_any_account_missing_password_or_totp(
        self,
        get_account,
        reserve_proxy,
        reserve_email,
        _config_error,
    ):
        get_account.return_value = {
            **READY_ACCOUNT,
            "email_source": "generic_api",
            "totp_secret": "",
        }

        response = self.client.post(
            "/api/codex/imported-bulk",
            json={"account_ids": [1], "workers": 1, **BATCH_SMS},
            headers=self.headers,
        )

        self.assertEqual(response.status_code, 409)
        body = response.get_json()
        self.assertIn("密码和 TOTP", body["error"])
        self.assertEqual(body["skipped"][0]["reason"], "缺少 OpenAI 密码或 TOTP")
        reserve_email.assert_not_called()
        reserve_proxy.assert_not_called()

    @patch("webui.app._imported_batch_config_error", return_value="Hero-SMS API Key 为空")
    @patch("webui.app.proxy_registry.reserve")
    @patch("webui.app.db.get_account")
    def test_batch_rejects_missing_hero_key_before_any_account_or_proxy_work(
        self,
        get_account,
        reserve_proxy,
        _config_error,
    ):
        response = self.client.post(
            "/api/codex/imported-bulk",
            json={"account_ids": [1], "workers": 1, **BATCH_SMS},
            headers=self.headers,
        )

        self.assertEqual(response.status_code, 400)
        get_account.assert_not_called()
        reserve_proxy.assert_not_called()

    def test_batch_rejects_disabled_cloak_proxy_before_any_account_work(self):
        from config import cloakbrowser as cloak_config

        with patch.object(cloak_config, "CLOAK_USE_PROXY", False), patch(
            "webui.app.codex_config.SMS_PROVIDER", "hero"
        ), patch(
            "webui.app.codex_config.HERO_SMS_API_KEY", "test-key"
        ), patch(
            "webui.app.proxy_config.PROXY_POOL", ["http://u:p@host:3010"]
        ), patch(
            "webui.app.db.get_account"
        ) as get_account, patch(
            "webui.app.proxy_registry.reserve"
        ) as reserve_proxy:
            response = self.client.post(
                "/api/codex/imported-bulk",
                json={"account_ids": [1], "workers": 1, **BATCH_SMS},
                headers=self.headers,
            )

        self.assertEqual(response.status_code, 400)
        self.assertIn("CLOAK_USE_PROXY", response.get_json()["error"])
        get_account.assert_not_called()
        reserve_proxy.assert_not_called()

    def test_dispatcher_failure_releases_both_reservations(self):
        with patch("webui.app.threading.Thread", ImmediateThread), patch(
            "webui.app._imported_batch_config_error", return_value=None
        ), patch(
            "webui.app.db.get_account", return_value=READY_ACCOUNT
        ), patch(
            "webui.app.db.update_account_codex_status"
        ) as update_status, patch(
            "webui.app.codex_retry_service.reserve", return_value=True
        ), patch(
            "webui.app.codex_retry_service.release"
        ) as release_email, patch(
            "webui.app.proxy_registry.reserve", return_value="http://u:p@host:3010"
        ), patch(
            "webui.app.proxy_registry.release"
        ) as release_proxy, patch(
            "concurrent.futures.ThreadPoolExecutor", side_effect=RuntimeError("executor failed")
        ), patch(
            "webui.app.logger.exception"
        ):
            response = self.client.post(
                "/api/codex/imported-bulk",
                json={"account_ids": [1], "workers": 1, **BATCH_SMS},
                headers=self.headers,
            )

        self.assertEqual(response.status_code, 200)
        release_proxy.assert_called_with("1")
        release_email.assert_called_with("ready@example.com")
        self.assertTrue(any(call.args[1] == "failed" for call in update_status.call_args_list))

    def test_status_initialization_failure_releases_both_reservations(self):
        with patch("webui.app.threading.Thread", DeferredThread), patch(
            "webui.app._imported_batch_config_error", return_value=None
        ), patch(
            "webui.app.db.get_account", return_value=READY_ACCOUNT
        ), patch(
            "webui.app.db.update_account_codex_status", side_effect=RuntimeError("db failed")
        ), patch(
            "webui.app.codex_retry_service.reserve", return_value=True
        ), patch(
            "webui.app.codex_retry_service.release"
        ) as release_email, patch(
            "webui.app.proxy_registry.reserve", return_value="http://u:p@host:3010"
        ), patch(
            "webui.app.proxy_registry.release"
        ) as release_proxy, patch.object(self.app, "log_exception"):
            response = self.client.post(
                "/api/codex/imported-bulk",
                json={"account_ids": [1], "workers": 1, **BATCH_SMS},
                headers=self.headers,
            )

        self.assertEqual(response.status_code, 500)
        release_proxy.assert_called_with("1")
        release_email.assert_called_with("ready@example.com")

    @patch("webui.app.threading.Thread", DeferredThread)
    @patch("webui.app._imported_batch_config_error", return_value=None)
    @patch("webui.app.codex_retry_service.reserve", return_value=True)
    @patch("webui.app.proxy_registry.reserve", return_value="http://u:p@host:3010")
    @patch("webui.app.db.update_account_codex_status")
    @patch("webui.app.db.get_account", return_value=READY_ACCOUNT)
    def test_imported_batch_clamps_concurrency_to_twenty(
        self,
        _get_account,
        _update_status,
        _reserve_proxy,
        _reserve_email,
        _config_error,
    ):
        response = self.client.post(
            "/api/codex/imported-bulk",
            json={"account_ids": [1], "workers": 999, **BATCH_SMS},
            headers=self.headers,
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn("并发 20", response.get_json()["message"])

    def test_completed_batch_releases_each_email_and_proxy_only_once(self):
        def worker(account_id, _proxy, **_kwargs):
            from webui.app import proxy_registry

            proxy_registry.release(str(account_id))
            return {"ok": True, "status": "success"}

        with patch("webui.app.threading.Thread", ImmediateThread), patch(
            "concurrent.futures.ThreadPoolExecutor", InlineExecutor
        ), patch(
            "webui.app._imported_batch_config_error", return_value=None
        ), patch(
            "webui.app.db.get_account", return_value=READY_ACCOUNT
        ), patch(
            "webui.app.db.update_account_codex_status"
        ), patch(
            "webui.app.codex_retry_service.reserve", return_value=True
        ), patch(
            "webui.app.codex_retry_service.release"
        ) as release_email, patch(
            "webui.app.proxy_registry.reserve", return_value="http://u:p@host:3010"
        ), patch(
            "webui.app.proxy_registry.release"
        ) as release_proxy, patch(
            "webui.app.codex_retry_service.run_imported_worker", side_effect=worker
        ):
            response = self.client.post(
                "/api/codex/imported-bulk",
                json={"account_ids": [1], "workers": 1, **BATCH_SMS},
                headers=self.headers,
            )

        self.assertEqual(response.status_code, 200)
        release_email.assert_called_once_with("ready@example.com")
        release_proxy.assert_called_once_with("1")

    def test_batch_rejects_invalid_sms_selection_before_account_or_proxy_work(self):
        for payload in (
            {"sms_country": "US", "sms_max_price": "0.22"},
            {"sms_country": "187", "sms_max_price": "0"},
            {"sms_country": "187", "sms_max_price": "not-a-price"},
        ):
            with self.subTest(payload=payload), patch(
                "webui.app._imported_batch_config_error", return_value=None
            ), patch(
                "webui.app.db.get_account"
            ) as get_account, patch(
                "webui.app.proxy_registry.reserve"
            ) as reserve_proxy:
                response = self.client.post(
                    "/api/codex/imported-bulk",
                    json={"account_ids": [1], "workers": 1, **payload},
                    headers=self.headers,
                )

            self.assertEqual(response.status_code, 400)
            get_account.assert_not_called()
            reserve_proxy.assert_not_called()

    def test_batch_passes_selected_sms_options_to_imported_worker(self):
        with patch("webui.app.threading.Thread", ImmediateThread), patch(
            "concurrent.futures.ThreadPoolExecutor", InlineExecutor
        ), patch(
            "webui.app._imported_batch_config_error", return_value=None
        ), patch(
            "webui.app.db.get_account", return_value=READY_ACCOUNT
        ), patch(
            "webui.app.db.update_account_codex_status"
        ), patch(
            "webui.app.codex_retry_service.reserve", return_value=True
        ), patch(
            "webui.app.codex_retry_service.release"
        ), patch(
            "webui.app.proxy_registry.reserve", return_value="http://u:p@host:3010"
        ), patch(
            "webui.app.codex_retry_service.run_imported_worker",
            return_value={"ok": True, "status": "success"},
        ) as run_imported_worker:
            response = self.client.post(
                "/api/codex/imported-bulk",
                json={"account_ids": [1], "workers": 1, **BATCH_SMS},
                headers=self.headers,
            )

        self.assertEqual(response.status_code, 200)
        kwargs = run_imported_worker.call_args.kwargs
        self.assertEqual(kwargs["sms_service"], "dr")
        self.assertEqual(kwargs["sms_country"], "187")
        self.assertEqual(kwargs["sms_max_price"], "0.22")

    @patch("core.codex_retry_service.proxy_registry.release")
    @patch(
        "core.codex_retry_service.proxy_registry.reserve_working",
        return_value="http://u:p@host:3010",
    )
    @patch("core.codex_retry_service.run_worker", return_value={"ok": True, "status": "success"})
    @patch("core.codex_retry_service.db.get_account", return_value=READY_ACCOUNT)
    def test_worker_forces_cloak_local_pkce_and_releases_proxy(
        self,
        _get_account,
        run_worker,
        _reserve_working,
        release_proxy,
    ):
        from core.codex_retry_service import run_imported_worker

        result = run_imported_worker(
            1,
            "http://u:p@host:3010",
            sms_service="dr",
            sms_country="187",
            sms_max_price="0.22",
        )

        self.assertTrue(result["ok"])
        kwargs = run_worker.call_args.kwargs
        self.assertEqual(kwargs["driver_override"], "cloak")
        self.assertEqual(kwargs["auth_source_override"], "local")
        self.assertEqual(kwargs["proxy"], "http://u:p@host:3010")
        self.assertEqual(kwargs["imported_account_id"], 1)
        self.assertEqual(kwargs["sms_service"], "dr")
        self.assertEqual(kwargs["sms_country"], "187")
        self.assertEqual(kwargs["sms_max_price"], "0.22")
        self.assertFalse(kwargs["release_reservation"])
        release_proxy.assert_called_once_with("1")

    @patch("core.codex_retry_service.proxy_registry.release")
    @patch("core.codex_retry_service.proxy_registry.reserve_working", return_value=None)
    @patch("core.codex_retry_service.db.update_account_codex_status")
    @patch("core.codex_retry_service.db.get_account", return_value=READY_ACCOUNT)
    def test_worker_releases_lease_when_all_proxy_preflights_fail(
        self,
        _get_account,
        update_status,
        _reserve_working,
        release_proxy,
    ):
        from core.codex_retry_service import run_imported_worker

        result = run_imported_worker(1, "http://u:p@host:3010")

        self.assertFalse(result["ok"])
        update_status.assert_called_once()
        release_proxy.assert_called_once_with("1")

    def test_sms_number_is_not_acquired_before_phone_page(self):
        from core import roxy_codex_oauth

        http = Mock()
        with patch.object(roxy_codex_oauth.sms_provider, "_http", return_value=http), patch.object(
            roxy_codex_oauth.sms_provider, "acquire_number"
        ) as acquire, patch.object(
            roxy_codex_oauth, "_has_strict_add_phone_form", return_value=False
        ), patch.object(
            roxy_codex_oauth, "_is_phone_code_page", return_value=False
        ), patch.object(roxy_codex_oauth.time, "time", side_effect=[0.0, 9.0]):
            roxy_codex_oauth._do_phone_verification_if_present(object())

        acquire.assert_not_called()
        http.close.assert_called_once()

    @patch("core.codex_oauth.BrowserSession")
    @patch(
        "core.cloakbrowser_driver.build_cloak_driver",
        side_effect=ImportError("cloak unavailable"),
    )
    @patch("core.db.get_account", return_value=READY_ACCOUNT)
    def test_imported_oauth_never_falls_back_to_mailbox_protocol(
        self,
        _get_account,
        _build_cloak,
        browser_session,
    ):
        from core.codex_oauth import run_codex_oauth

        result = run_codex_oauth(
            "ready@example.com",
            imported_account_id=1,
            driver_override="cloak",
            auth_source_override="local",
            force=True,
        )

        self.assertFalse(result["ok"])
        self.assertIn("Cloak", result["message"])
        browser_session.assert_not_called()

    @patch("core.codex_oauth.BrowserSession")
    @patch("core.cloakbrowser_driver.build_cloak_driver")
    @patch("core.db.get_account", return_value=READY_ACCOUNT)
    def test_imported_oauth_rejects_disabled_cloak_proxy_before_browser_launch(
        self,
        _get_account,
        build_cloak,
        browser_session,
    ):
        from config import cloakbrowser as cloak_config
        from core.codex_oauth import run_codex_oauth

        build_cloak.return_value = (Mock(), Mock())
        with patch.object(cloak_config, "CLOAK_USE_PROXY", False), patch(
            "core.roxy_codex_oauth.run_roxy_codex_oauth",
            return_value={"ok": False, "status": "failed", "message": "unexpected browser launch"},
        ):
            result = run_codex_oauth(
                "ready@example.com",
                imported_account_id=1,
                proxy="http://u:p@host:3010",
                driver_override="cloak",
                auth_source_override="local",
                force=True,
            )

        self.assertFalse(result["ok"])
        self.assertIn("CLOAK_USE_PROXY", result["message"])
        build_cloak.assert_not_called()
        browser_session.assert_not_called()

    @patch("core.db.get_account", return_value=READY_ACCOUNT)
    def test_imported_oauth_forces_ephemeral_cloak_and_always_closes_browser(self, _get_account):
        from config import cloakbrowser as cloak_config
        from core import codex_oauth

        driver = Mock()
        opened = Mock()
        with patch(
            "core.cloakbrowser_driver.build_cloak_driver", return_value=(driver, opened)
        ) as build_cloak, patch(
            "core.roxy_codex_oauth.run_roxy_codex_oauth",
            return_value={"ok": True, "status": "success"},
        ) as run_roxy, patch.object(
            cloak_config, "CLOAK_USE_PROXY", True
        ), patch.object(
            cloak_config, "CLOAK_KEEP_BROWSER_OPEN", True
        ), patch.object(
            cloak_config, "CLOAK_USER_DATA_DIR", "/shared/profile"
        ):
            result = codex_oauth.run_codex_oauth(
                "ready@example.com",
                imported_account_id=1,
                proxy="http://u:p@host:3010",
                driver_override="cloak",
                auth_source_override="local",
                sms_service="dr",
                sms_country="187",
                sms_max_price="0.22",
                force=True,
            )

        self.assertTrue(result["ok"])
        build_cloak.assert_called_once_with(
            proxy="http://u:p@host:3010",
            user_data_dir_override="",
        )
        roxy_kwargs = run_roxy.call_args.kwargs
        self.assertEqual(roxy_kwargs["sms_service"], "dr")
        self.assertEqual(roxy_kwargs["sms_country"], "187")
        self.assertEqual(roxy_kwargs["sms_max_price"], "0.22")
        driver.quit.assert_called_once()

    def test_phone_and_sms_code_are_not_written_to_browser_logs(self):
        from core import roxy_codex_oauth

        http = Mock()
        with patch.object(roxy_codex_oauth.sms_provider, "_http", return_value=http), patch.object(
            roxy_codex_oauth.sms_provider, "acquire_number", return_value=("act-1", "12025550123")
        ) as acquire, patch.object(
            roxy_codex_oauth.sms_provider, "wait_for_sms_code", return_value="654321"
        ), patch.object(roxy_codex_oauth.sms_provider, "set_status"), patch.object(
            roxy_codex_oauth.sms_provider, "complete"
        ), patch.object(
            roxy_codex_oauth, "_has_strict_add_phone_form", return_value=True
        ), patch.object(
            roxy_codex_oauth, "_is_phone_code_page", return_value=False
        ), patch.object(roxy_codex_oauth, "_ensure_add_phone_input"), patch.object(
            roxy_codex_oauth,
            "_set_phone_value",
            return_value={"e164": "+12025550123", "actualVisible": "+12025550123"},
        ), patch.object(
            roxy_codex_oauth,
            "_verify_add_phone_value_before_submit",
            return_value={"visibleValue": "+12025550123"},
        ), patch.object(roxy_codex_oauth, "_blur_active_input_and_wait"), patch.object(
            roxy_codex_oauth, "_select_sms_channel_or_raise"
        ), patch.object(
            roxy_codex_oauth, "_click_add_phone_continue_button", return_value={"ok": True}
        ), patch.object(roxy_codex_oauth, "_wait_page_settle_after_submit"), patch.object(
            roxy_codex_oauth, "_wait_after_phone_send"
        ), patch.object(roxy_codex_oauth, "_type_otp"), patch.object(
            roxy_codex_oauth, "_click_if_present", return_value=True
        ), patch.object(
            roxy_codex_oauth, "_wait_after_phone_otp_submit", return_value="left_phone_flow"
        ), patch.object(roxy_codex_oauth, "human_delay"), patch.object(
            roxy_codex_oauth.logger, "info"
        ) as info:
            roxy_codex_oauth._do_phone_verification_if_present(
                object(),
                sms_service="dr",
                sms_country="187",
                sms_max_price="0.22",
            )

        rendered = []
        for call in info.call_args_list:
            template, *values = call.args
            rendered.append(str(template) % tuple(values) if values else str(template))
        output = "\n".join(rendered)
        self.assertNotIn("12025550123", output)
        self.assertNotIn("654321", output)
        acquire.assert_called_once_with(
            http,
            service="dr",
            country="187",
            max_price="0.22",
        )

    def test_phone_page_state_drops_input_values_and_redacts_phone_text(self):
        from core import roxy_codex_oauth

        driver = Mock()
        driver.execute_script.return_value = {
            "url": "https://auth.openai.com/add-phone?phone=12025550123",
            "inputs": [{"type": "tel", "value": "+1 202-555-0123"}],
            "bodyText": "We sent a code to +1 202-555-0123",
        }

        state = roxy_codex_oauth._phone_page_state(driver)

        self.assertNotIn("value", state["inputs"][0])
        self.assertNotIn("12025550123", str(state))
        self.assertNotIn("202-555-0123", str(state))

    def test_phone_write_validation_failure_does_not_expose_dom_values(self):
        from core import roxy_codex_oauth

        driver = Mock()
        driver.execute_script.side_effect = [
            True,
            {
                "ok": True,
                "e164": "+12025550123",
                "visibleValue": "2025550123",
                "actualVisible": "12025550999",
                "hiddenValue": "+12025550123",
            },
            {
                "url": "https://auth.openai.com/add-phone",
                "inputs": [{"type": "tel", "value": "+12025550123"}],
                "bodyText": "Phone +12025550123 is invalid",
            },
        ]

        with self.assertRaises(RuntimeError) as raised:
            roxy_codex_oauth._set_phone_value(driver, "+12025550123")

        rendered = str(raised.exception)
        self.assertNotIn("12025550123", rendered)
        self.assertNotIn("12025550999", rendered)

    def test_phone_navigation_diagnostics_redact_raw_urls(self):
        from core import roxy_codex_oauth

        driver = Mock()
        driver.current_url = "https://auth.openai.com/add-phone?phone=12025550123"
        driver.execute_script.return_value = {
            "ok": True,
            "method": "requestSubmit",
            "url": "https://auth.openai.com/add-phone?phone=12025550123",
        }
        with patch.object(
            roxy_codex_oauth, "_has_strict_add_phone_form", return_value=False
        ), patch.object(
            roxy_codex_oauth, "_find_any", return_value=Mock()
        ), patch.object(
            roxy_codex_oauth, "human_delay"
        ), self.assertLogs("core.roxy_codex_oauth", level="INFO") as captured:
            roxy_codex_oauth._ensure_add_phone_input(driver, reason="retry")
            submit_info = roxy_codex_oauth._force_submit_add_phone_form(driver)
            roxy_codex_oauth.logger.info("submit=%s", submit_info)

        rendered = "\n".join(captured.output)
        self.assertNotIn("12025550123", rendered)
        self.assertNotIn("12025550123", str(submit_info))

    def test_number_is_not_acquired_when_attempt_cannot_restore_add_phone_form(self):
        from core import roxy_codex_oauth

        http = Mock()
        with patch.object(roxy_codex_oauth.sms_provider, "_http", return_value=http), patch.object(
            roxy_codex_oauth.sms_provider._cfg, "SMS_MAX_RETRIES", 1
        ), patch.object(
            roxy_codex_oauth, "_has_strict_add_phone_form", return_value=True
        ), patch.object(
            roxy_codex_oauth, "_is_phone_code_page", return_value=False
        ), patch.object(
            roxy_codex_oauth, "_ensure_add_phone_input", side_effect=RuntimeError("form unavailable")
        ), patch.object(
            roxy_codex_oauth.sms_provider, "acquire_number"
        ) as acquire, patch.object(
            roxy_codex_oauth, "_sleep_before_phone_retry"
        ):
            with self.assertRaises(RuntimeError):
                roxy_codex_oauth._do_phone_verification_if_present(object())

        acquire.assert_not_called()

    def test_ambiguous_phone_otp_outcomes_cancel_without_completion(self):
        from core import roxy_codex_oauth

        for outcome in ("still_code_page", "unknown"):
            with self.subTest(outcome=outcome), ExitStack() as stack:
                http = Mock()
                stack.enter_context(patch.object(roxy_codex_oauth.sms_provider, "_http", return_value=http))
                stack.enter_context(patch.object(roxy_codex_oauth.sms_provider._cfg, "SMS_MAX_RETRIES", 1))
                stack.enter_context(patch.object(
                    roxy_codex_oauth.sms_provider,
                    "acquire_number",
                    return_value=("act-1", "12025550123"),
                ))
                stack.enter_context(patch.object(
                    roxy_codex_oauth.sms_provider, "wait_for_sms_code", return_value="654321"
                ))
                stack.enter_context(patch.object(roxy_codex_oauth.sms_provider, "set_status"))
                complete = stack.enter_context(patch.object(roxy_codex_oauth.sms_provider, "complete"))
                cancel = stack.enter_context(patch.object(roxy_codex_oauth.sms_provider, "cancel"))
                stack.enter_context(patch.object(roxy_codex_oauth, "_has_strict_add_phone_form", return_value=True))
                stack.enter_context(patch.object(roxy_codex_oauth, "_is_phone_code_page", return_value=False))
                stack.enter_context(patch.object(roxy_codex_oauth, "_ensure_add_phone_input"))
                stack.enter_context(patch.object(roxy_codex_oauth, "_set_phone_value", return_value={"ok": True}))
                stack.enter_context(patch.object(
                    roxy_codex_oauth, "_verify_add_phone_value_before_submit", return_value={"ok": True}
                ))
                for name in (
                    "_blur_active_input_and_wait",
                    "_select_sms_channel_or_raise",
                    "_wait_page_settle_after_submit",
                    "_wait_after_phone_send",
                    "_type_otp",
                    "human_delay",
                    "_sleep_before_phone_retry",
                ):
                    stack.enter_context(patch.object(roxy_codex_oauth, name))
                stack.enter_context(patch.object(
                    roxy_codex_oauth, "_click_add_phone_continue_button", return_value={"ok": True}
                ))
                stack.enter_context(patch.object(roxy_codex_oauth, "_click_if_present", return_value=True))
                stack.enter_context(patch.object(
                    roxy_codex_oauth, "_wait_after_phone_otp_submit", return_value=outcome
                ))

                with self.assertRaises(RuntimeError):
                    roxy_codex_oauth._do_phone_verification_if_present(object())

                complete.assert_not_called()
                cancel.assert_called_once_with("act-1", http)

    def test_terminal_sms_errors_cancel_once_and_do_not_purchase_another_number(self):
        from core import codex_retry_service, roxy_codex_oauth, sms_provider

        terminal_errors = (
            sms_provider.SmsNoBalanceError("no balance"),
            sms_provider.SmsNoNumbersError("no numbers"),
            codex_retry_service.CodexRetryStopped("stopped"),
        )
        for terminal_error in terminal_errors:
            with self.subTest(error=type(terminal_error).__name__):
                http = Mock()
                with patch.object(roxy_codex_oauth.sms_provider, "_http", return_value=http), patch.object(
                    roxy_codex_oauth.sms_provider,
                    "acquire_number",
                    return_value=("act-1", "12025550123"),
                ) as acquire, patch.object(
                    roxy_codex_oauth.sms_provider,
                    "wait_for_sms_code",
                    side_effect=terminal_error,
                ), patch.object(roxy_codex_oauth.sms_provider, "set_status"), patch.object(
                    roxy_codex_oauth.sms_provider, "cancel"
                ) as cancel, patch.object(
                    roxy_codex_oauth, "_has_strict_add_phone_form", return_value=True
                ), patch.object(
                    roxy_codex_oauth, "_is_phone_code_page", return_value=False
                ), patch.object(roxy_codex_oauth, "_ensure_add_phone_input"), patch.object(
                    roxy_codex_oauth,
                    "_set_phone_value",
                    return_value={"e164": "+12025550123"},
                ), patch.object(
                    roxy_codex_oauth,
                    "_verify_add_phone_value_before_submit",
                    return_value={"ok": True},
                ), patch.object(roxy_codex_oauth, "_blur_active_input_and_wait"), patch.object(
                    roxy_codex_oauth, "_select_sms_channel_or_raise"
                ), patch.object(
                    roxy_codex_oauth, "_click_add_phone_continue_button", return_value={"ok": True}
                ), patch.object(roxy_codex_oauth, "_wait_page_settle_after_submit"), patch.object(
                    roxy_codex_oauth, "_wait_after_phone_send"
                ), patch.object(
                    roxy_codex_oauth, "_refresh_add_phone_for_retry"
                ), patch.object(roxy_codex_oauth, "_sleep_before_phone_retry"):
                    with self.assertRaises(type(terminal_error)):
                        roxy_codex_oauth._do_phone_verification_if_present(object())

                acquire.assert_called_once()
                cancel.assert_called_once_with("act-1", http)
                http.close.assert_called_once()

    def test_completion_failure_cancels_activation_and_stops_retrying(self):
        from core import roxy_codex_oauth, sms_provider

        http = Mock()
        with ExitStack() as stack:
            stack.enter_context(patch.object(roxy_codex_oauth.sms_provider, "_http", return_value=http))
            acquire = stack.enter_context(patch.object(
                roxy_codex_oauth.sms_provider,
                "acquire_number",
                return_value=("act-1", "12025550123"),
            ))
            stack.enter_context(patch.object(
                roxy_codex_oauth.sms_provider, "wait_for_sms_code", return_value="654321"
            ))
            stack.enter_context(patch.object(roxy_codex_oauth.sms_provider, "set_status"))
            stack.enter_context(patch.object(
                roxy_codex_oauth.sms_provider,
                "complete",
                side_effect=sms_provider.SmsProviderError("not confirmed"),
            ))
            cancel = stack.enter_context(patch.object(roxy_codex_oauth.sms_provider, "cancel"))
            stack.enter_context(patch.object(roxy_codex_oauth, "_has_strict_add_phone_form", return_value=True))
            stack.enter_context(patch.object(roxy_codex_oauth, "_is_phone_code_page", return_value=False))
            stack.enter_context(patch.object(roxy_codex_oauth, "_ensure_add_phone_input"))
            stack.enter_context(patch.object(
                roxy_codex_oauth, "_set_phone_value", return_value={"e164": "+12025550123"}
            ))
            stack.enter_context(patch.object(
                roxy_codex_oauth,
                "_verify_add_phone_value_before_submit",
                return_value={"ok": True},
            ))
            for name in (
                "_blur_active_input_and_wait",
                "_select_sms_channel_or_raise",
                "_wait_page_settle_after_submit",
                "_wait_after_phone_send",
                "_type_otp",
                "human_delay",
                "_refresh_add_phone_for_retry",
                "_sleep_before_phone_retry",
            ):
                stack.enter_context(patch.object(roxy_codex_oauth, name))
            stack.enter_context(patch.object(
                roxy_codex_oauth, "_click_add_phone_continue_button", return_value={"ok": True}
            ))
            stack.enter_context(patch.object(roxy_codex_oauth, "_click_if_present", return_value=True))
            stack.enter_context(patch.object(
                roxy_codex_oauth, "_wait_after_phone_otp_submit", return_value="left_phone_flow"
            ))
            with self.assertRaises(sms_provider.SmsProviderError):
                roxy_codex_oauth._do_phone_verification_if_present(object())

        acquire.assert_called_once()
        cancel.assert_called_once_with("act-1", http)
        http.close.assert_called_once()

    def test_oauth_source_does_not_log_full_authorize_url_or_code_preview(self):
        from core import roxy_codex_oauth

        source = inspect.getsource(roxy_codex_oauth)
        self.assertNotIn("完整授权地址", source)
        self.assertNotIn("code[:24]", source)


class CodexRetryOwnershipTests(unittest.TestCase):
    EMAIL = "owned@example.com"

    def setUp(self):
        from core import codex_retry_service

        self.service = codex_retry_service
        self.service.release(self.EMAIL)
        with self.service._RETRYING_LOCK:
            self.service._STOP_REQUESTED.discard(self.EMAIL)

    def tearDown(self):
        self.service.release(self.EMAIL)
        with self.service._RETRYING_LOCK:
            self.service._STOP_REQUESTED.discard(self.EMAIL)

    def test_reserve_never_replaces_a_still_running_stopped_worker(self):
        key = self.EMAIL
        self.assertTrue(self.service.reserve(key))
        with self.service._RETRYING_LOCK:
            self.service._RUNNING_THREADS[key] = threading.get_ident()
            self.service._STOP_REQUESTED.add(key)
            self.service._RESERVED_AT[key] = 0

        with patch.object(
            self.service.db,
            "get_account_by_email",
            return_value={"codex_status": "stopped"},
        ), patch.object(self.service.time, "time", return_value=1000):
            self.assertFalse(self.service.reserve(key))

    def test_stop_keeps_ownership_until_original_worker_releases_it(self):
        key = self.EMAIL
        self.assertTrue(self.service.reserve(key))
        with self.service._RETRYING_LOCK:
            self.service._RUNNING_THREADS[key] = 12345

        with tempfile.TemporaryDirectory() as tmpdir, patch.object(
            self.service,
            "_thread_alive",
            return_value=True,
        ), patch.object(
            self.service,
            "_async_raise",
            return_value=True,
        ), patch.object(
            self.service.db,
            "update_account_codex_status",
        ), patch.object(
            self.service.db,
            "get_account_by_email",
            return_value={"codex_status": "stopped"},
        ), patch.object(
            self.service,
            "log_path",
            return_value=Path(tmpdir) / "stop.log",
        ), patch.object(
            self.service.time,
            "sleep",
            return_value=None,
        ), patch.object(
            self.service.threading,
            "Thread",
            ImmediateThread,
        ):
            result = self.service.request_stop(key)

        self.assertTrue(result["injected"])
        self.assertTrue(self.service.is_retrying(key))
        self.service.release(key)
        self.assertFalse(self.service.is_retrying(key))


if __name__ == "__main__":
    unittest.main()
