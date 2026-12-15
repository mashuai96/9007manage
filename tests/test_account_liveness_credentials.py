import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from core import account_liveness
from core import live_check_service


class AccountLivenessCredentialTests(unittest.TestCase):
    @patch("core.live_check_service._QUEUE_SLOTS")
    @patch("core.live_check_service._append_log")
    @patch("core.live_check_service.resolve_plan_check_route")
    @patch("core.live_check_service.check_account_liveness")
    @patch("core.live_check_service.db.update_account_liveness")
    @patch("core.live_check_service.db.get_account")
    @patch("core.live_check_service.db.mark_account_live_check_running", return_value=True)
    def test_worker_passes_temporary_chain_gateway_to_protocol_login(
        self,
        _mark_running,
        get_account,
        _update_liveness,
        check_liveness,
        resolve_route,
        _append_log,
        queue_slots,
    ):
        residential = "socks5h://user:pass@residential.example:1080"
        local_gateway = "http://127.0.0.1:40001"
        get_account.return_value = {
            "id": 9,
            "email": "user@example.com",
            "openai_password": "private-password",
            "totp_secret": "JBSWY3DPEHPK3PXP",
            "access_token": "",
        }
        resolve_route.return_value = {
            "proxy": residential,
            "network_route": "proxy",
            "proxy_mode": "proxy",
            "proxy_used": "socks5h://***:***@residential.example:1080",
            "proxy_fallback_reason": None,
        }
        check_liveness.return_value = {"ok": True, "status": "live"}

        @contextmanager
        def fake_route(candidate):
            self.assertEqual(candidate, residential)
            yield local_gateway, object()

        with patch.object(
            live_check_service, "_proxy_retry_candidates", return_value=[residential]
        ), patch.object(live_check_service, "protocol_proxy_route", fake_route):
            result = live_check_service._run_live_check(
                account_id=9,
                email="user@example.com",
                proxy=None,
                trigger="manual",
            )

        self.assertTrue(result["ok"])
        self.assertEqual(result["network_route"], "proxy_chain")
        check_liveness.assert_called_once_with(
            "user@example.com",
            proxy=local_gateway,
            clear_log=False,
            current_access_token=None,
            openai_password="private-password",
            totp_secret="JBSWY3DPEHPK3PXP",
        )
        queue_slots.release.assert_called_once_with()

    def test_local_protocol_proxy_is_not_replaced_by_residential_pool(self):
        from core import live_check_service

        with patch("config.proxy.PROXY_POOL", [
            "socks5h://user:pass@residential.example:1080",
        ]):
            candidates = live_check_service._proxy_retry_candidates(
                "socks5h://127.0.0.1:10808"
            )

        self.assertEqual(candidates, ["socks5h://127.0.0.1:10808"])

    def _protocol_session(self, proxy="socks5h://user:pass@proxy.example:1080"):
        transport = Mock()
        return SimpleNamespace(
            proxy=proxy,
            device_id="device-id",
            session=transport,
        )

    def test_password_totp_branch_never_requests_mailbox_otp(self):
        proxy = "socks5h://user:pass@proxy.example:1080"
        with tempfile.TemporaryDirectory() as temp_dir, patch(
            "core.account_liveness.log_path",
            return_value=Path(temp_dir) / "live.log",
        ), patch(
            "core.account_liveness._network_preflight_with_retry",
        ) as protocol_preflight, patch(
            "core.account_liveness._login_with_password_totp",
            return_value=(
                {"accessToken": "fresh-at", "user": {}, "account": {}},
                proxy,
            ),
        ) as password_login, patch(
            "core.account_liveness.wait_for_otp",
        ) as wait_for_otp:
            result = account_liveness.check_account_liveness(
                "user@example.com",
                proxy=proxy,
                openai_password="private-password",
                totp_secret="JBSWY3DPEHPK3PXP",
            )

        self.assertTrue(result["ok"])
        self.assertEqual(result["access_token"], "fresh-at")
        password_login.assert_called_once_with(
            proxy,
            "user@example.com",
            "private-password",
            "JBSWY3DPEHPK3PXP",
        )
        protocol_preflight.assert_not_called()
        wait_for_otp.assert_not_called()
        self.assertNotIn("user:pass", result["proxy_used"])

    def test_valid_existing_access_token_skips_password_login(self):
        proxy = "socks5h://user:pass@proxy.example:1080"
        token_result = {
            "ok": True,
            "status": "live",
            "access_token": "existing-at",
            "session": {
                "user": {"id": "user-id"},
                "account": {"planType": "free"},
            },
            "proxy_used": "socks5h://***:***@proxy.example:1080",
            "token_reused": True,
            "token_expires_at": "2026-08-22T06:06:07Z",
        }
        with tempfile.TemporaryDirectory() as temp_dir, patch(
            "core.account_liveness.log_path",
            return_value=Path(temp_dir) / "live.log",
        ), patch(
            "core.account_liveness._validate_existing_access_token",
            return_value=token_result,
        ) as validate_token, patch(
            "core.account_liveness._login_with_password_totp",
        ) as password_login, patch(
            "core.account_liveness._network_preflight_with_retry",
        ) as otp_login:
            result = account_liveness.check_account_liveness(
                "user@example.com",
                proxy=proxy,
                current_access_token="existing-at",
                openai_password="private-password",
                totp_secret="JBSWY3DPEHPK3PXP",
            )

        self.assertTrue(result["ok"])
        self.assertTrue(result["token_reused"])
        self.assertEqual(result["access_token"], "existing-at")
        validate_token.assert_called_once_with("existing-at", proxy)
        password_login.assert_not_called()
        otp_login.assert_not_called()

    def test_expired_existing_access_token_falls_back_to_password_totp(self):
        proxy = "socks5h://user:pass@proxy.example:1080"
        with tempfile.TemporaryDirectory() as temp_dir, patch(
            "core.account_liveness.log_path",
            return_value=Path(temp_dir) / "live.log",
        ), patch(
            "core.account_liveness._validate_existing_access_token",
            return_value={"ok": False, "needs_live_check": True, "error": "AT expired"},
        ), patch(
            "core.account_liveness._login_with_password_totp",
            return_value=({"accessToken": "fresh-at", "user": {}, "account": {}}, proxy),
        ) as password_login:
            result = account_liveness.check_account_liveness(
                "user@example.com",
                proxy=proxy,
                current_access_token="expired-at",
                openai_password="private-password",
                totp_secret="JBSWY3DPEHPK3PXP",
            )

        self.assertTrue(result["ok"])
        self.assertEqual(result["access_token"], "fresh-at")
        password_login.assert_called_once_with(
            proxy,
            "user@example.com",
            "private-password",
            "JBSWY3DPEHPK3PXP",
        )

    @patch("core.live_check_service._QUEUE_SLOTS")
    @patch("core.live_check_service._append_log")
    @patch("core.live_check_service.resolve_plan_check_route")
    @patch("core.live_check_service.check_account_liveness")
    @patch("core.live_check_service.db.update_account_liveness")
    @patch("core.live_check_service.db.get_account")
    @patch("core.live_check_service.db.mark_account_live_check_running", return_value=True)
    @patch("core.live_check_service.protocol_proxy_route")
    def test_worker_loads_password_and_totp_from_database(
        self,
        protocol_route,
        _mark_running,
        get_account,
        _update_liveness,
        check_liveness,
        resolve_route,
        _append_log,
        queue_slots,
    ):
        @contextmanager
        def identity_route(candidate):
            yield candidate, None

        protocol_route.side_effect = identity_route
        get_account.return_value = {
            "id": 9,
            "email": "user@example.com",
            "openai_password": "private-password",
            "totp_secret": "JBSWY3DPEHPK3PXP",
            "access_token": "existing-at",
        }
        resolve_route.return_value = {
            "proxy": "socks5h://user:pass@proxy.example:1080",
            "network_route": "proxy",
            "proxy_mode": "proxy",
            "proxy_used": "socks5h://***:***@proxy.example:1080",
            "proxy_fallback_reason": None,
        }
        check_liveness.return_value = {"ok": True, "status": "live"}

        result = live_check_service._run_live_check(
            account_id=9,
            email="user@example.com",
            proxy=None,
            trigger="manual",
        )

        self.assertTrue(result["ok"])
        check_liveness.assert_called_once_with(
            "user@example.com",
            proxy="socks5h://user:pass@proxy.example:1080",
            clear_log=False,
            current_access_token="existing-at",
            openai_password="private-password",
            totp_secret="JBSWY3DPEHPK3PXP",
        )
        queue_slots.release.assert_called_once_with()

    @patch("core.live_check_service._QUEUE_SLOTS")
    @patch("core.live_check_service._proxy_retry_candidates")
    @patch("core.live_check_service._append_log")
    @patch("core.live_check_service.resolve_plan_check_route")
    @patch("core.live_check_service.check_account_liveness")
    @patch("core.live_check_service.db.update_account_liveness")
    @patch("core.live_check_service.db.get_account")
    @patch("core.live_check_service.db.mark_account_live_check_running", return_value=True)
    @patch("core.live_check_service.protocol_proxy_route")
    def test_worker_rotates_proxy_for_tls_error_without_direct(
        self,
        protocol_route,
        _mark_running,
        get_account,
        _update_liveness,
        check_liveness,
        resolve_route,
        _append_log,
        proxy_candidates,
        queue_slots,
    ):
        @contextmanager
        def identity_route(candidate):
            yield candidate, None

        protocol_route.side_effect = identity_route
        get_account.return_value = {
            "id": 9,
            "email": "user@example.com",
            "openai_password": "private-password",
            "totp_secret": "JBSWY3DPEHPK3PXP",
            "access_token": "",
        }
        resolve_route.return_value = {
            "proxy": "socks5h://user:pass@proxy.example:1080",
            "network_route": "proxy",
            "proxy_mode": "auto",
            "proxy_used": "socks5h://***:***@proxy.example:1080",
            "proxy_fallback_reason": None,
        }
        check_liveness.side_effect = [
            {"ok": False, "status": "failed", "error": "Page.goto: net::ERR_SSL_PROTOCOL_ERROR"},
            {"ok": True, "status": "live"},
        ]
        proxy_candidates.return_value = [
            "socks5h://user:pass@proxy-one.example:1080",
            "socks5h://user:pass@proxy-two.example:1080",
        ]

        result = live_check_service._run_live_check(
            account_id=9,
            email="user@example.com",
            proxy=None,
            trigger="manual",
        )

        self.assertTrue(result["ok"])
        self.assertEqual(check_liveness.call_count, 2)
        self.assertEqual(
            check_liveness.call_args_list[1].kwargs["proxy"],
            "socks5h://user:pass@proxy-two.example:1080",
        )
        self.assertTrue(all(call.kwargs["proxy"] for call in check_liveness.call_args_list))
        queue_slots.release.assert_called_once_with()

    @patch("core.live_check_service._QUEUE_SLOTS")
    @patch("core.live_check_service._proxy_retry_candidates")
    @patch("core.live_check_service._append_log")
    @patch("core.live_check_service.resolve_plan_check_route")
    @patch("core.live_check_service.check_account_liveness")
    @patch("core.live_check_service.db.update_account_liveness")
    @patch("core.live_check_service.db.get_account")
    @patch("core.live_check_service.db.mark_account_live_check_running", return_value=True)
    @patch("core.live_check_service.protocol_proxy_route")
    def test_worker_rotates_proxy_for_japanese_cloudflare_page_without_direct(
        self,
        protocol_route,
        _mark_running,
        get_account,
        _update_liveness,
        check_liveness,
        resolve_route,
        _append_log,
        proxy_candidates,
        queue_slots,
    ):
        @contextmanager
        def identity_route(candidate):
            yield candidate, None

        protocol_route.side_effect = identity_route
        get_account.return_value = {
            "id": 9,
            "email": "user@example.com",
            "openai_password": "private-password",
            "totp_secret": "JBSWY3DPEHPK3PXP",
            "access_token": "",
        }
        resolve_route.return_value = {
            "proxy": "socks5h://user:pass@proxy.example:1080",
            "network_route": "proxy",
            "proxy_mode": "auto",
            "proxy_used": "socks5h://***:***@proxy.example:1080",
            "proxy_fallback_reason": None,
        }
        check_liveness.side_effect = [
            {"ok": False, "status": "failed", "error": "RuntimeError: title='しばらくお待ちください...'"},
            {"ok": True, "status": "live"},
        ]
        proxy_candidates.return_value = [
            "socks5h://user:pass@proxy-one.example:1080",
            "socks5h://user:pass@proxy-two.example:1080",
        ]

        result = live_check_service._run_live_check(
            account_id=9,
            email="user@example.com",
            proxy=None,
            trigger="manual",
        )

        self.assertTrue(result["ok"])
        self.assertEqual(check_liveness.call_count, 2)
        self.assertEqual(
            check_liveness.call_args_list[1].kwargs["proxy"],
            "socks5h://user:pass@proxy-two.example:1080",
        )
        self.assertTrue(all(call.kwargs["proxy"] for call in check_liveness.call_args_list))
        queue_slots.release.assert_called_once_with()

    def test_live_check_defaults_to_single_worker(self):
        self.assertEqual(live_check_service.queue_settings()["workers"], 1)

    @patch("core.account_liveness.BrowserSession")
    @patch("core.account_liveness.login_with_reference_flow")
    def test_password_totp_login_uses_shared_2fa_login(self, shared_login, browser_session):
        proxy = "socks5h://user:pass@proxy.example:1080"
        shared_login.return_value = ({"accessToken": "fresh-at"}, proxy)
        result, effective_proxy = account_liveness._login_with_password_totp(
            proxy,
            "user@example.com",
            "private-password",
            "JBSWY3DPEHPK3PXP",
        )

        self.assertEqual(result["accessToken"], "fresh-at")
        self.assertEqual(effective_proxy, proxy)
        browser_session.assert_not_called()
        shared_login.assert_called_once_with(
            proxy, "user@example.com", "private-password", "JBSWY3DPEHPK3PXP",
        )

    @patch("core.account_liveness.login_with_reference_flow", side_effect=RuntimeError("EMAIL_VERIFICATION_REQUIRED"))
    @patch("core.account_liveness.BrowserSession")
    def test_shared_login_failure_does_not_repeat_legacy_login(self, browser_session, _shared_login):
        with self.assertRaisesRegex(RuntimeError, "EMAIL_VERIFICATION_REQUIRED"):
            account_liveness._login_with_password_totp(
                "socks5h://user:pass@proxy.example:1080",
                "user@example.com",
                "private-password",
                "JBSWY3DPEHPK3PXP",
            )

        browser_session.assert_not_called()

    def test_failure_redacts_password_totp_and_proxy_credentials(self):
        password = "private-password"
        totp = "JBSWY3DPEHPK3PXP"
        proxy = "socks5h://user:pass@proxy.example:1080"
        leaked_error = RuntimeError(f"failed {password} {totp} via {proxy}")

        with tempfile.TemporaryDirectory() as temp_dir:
            log_file = Path(temp_dir) / "live.log"
            with patch(
                "core.account_liveness.log_path",
                return_value=log_file,
            ), patch(
                "core.account_liveness._network_preflight_with_retry",
            ) as protocol_preflight, patch(
                "core.account_liveness._login_with_password_totp",
                side_effect=leaked_error,
            ), patch(
                "core.account_liveness.wait_for_otp",
            ) as wait_for_otp:
                result = account_liveness.check_account_liveness(
                    "user@example.com",
                    proxy=proxy,
                    openai_password=password,
                    totp_secret=totp,
                )
            log_text = log_file.read_text(encoding="utf-8")

        self.assertFalse(result["ok"])
        for secret in (password, totp, "user:pass"):
            self.assertNotIn(secret, result["error"])
            self.assertNotIn(secret, log_text)
        wait_for_otp.assert_not_called()
        protocol_preflight.assert_not_called()

    def test_shared_proxy_failures_retry_but_credential_failures_do_not(self):
        for code in ("PROXY_FAILED", "BROWSER_PROXY_FAILED", "UPSTREAM_FORBIDDEN"):
            self.assertTrue(live_check_service._should_retry_with_new_proxy({"status": "failed", "error": code}))
        for code in ("CREDENTIALS_OR_MFA", "EMAIL_VERIFICATION_REQUIRED", "LOGIN_RUNTIME_UNAVAILABLE"):
            self.assertFalse(live_check_service._should_retry_with_new_proxy({"status": "failed", "error": code}))
        self.assertFalse(live_check_service._should_retry_with_new_proxy({"status": "deactivated", "error": "403"}))


if __name__ == "__main__":
    unittest.main()
