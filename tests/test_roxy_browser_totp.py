import unittest
from unittest.mock import Mock, patch

from core import roxy_registration


class RoxyBrowserTotpTests(unittest.TestCase):
    def test_totp_recovery_rotates_only_before_secret_is_saved(self):
        environment_error = RuntimeError("ChatGPT home Login did not reach the email step")
        success = {"success": True, "account_id": 24}
        with (
            patch.object(
                roxy_registration,
                "_complete_partial_roxy_totp_once",
                side_effect=[environment_error, success],
            ) as once,
            patch.object(roxy_registration.db, "get_account", return_value={"totp_secret": ""}),
        ):
            result = roxy_registration.complete_partial_roxy_totp(24, max_attempts=2)

        self.assertEqual(result, success)
        self.assertEqual(once.call_count, 2)

    def test_totp_recovery_can_rotate_safely_after_secret_is_saved(self):
        success = {"success": True, "account_id": 24}
        with (
            patch.object(
                roxy_registration,
                "_complete_partial_roxy_totp_once",
                side_effect=[RuntimeError("connection reset"), success],
            ) as once,
            patch.object(
                roxy_registration.db,
                "get_account",
                return_value={"totp_secret": "BASE32SECRET"},
            ),
        ):
            result = roxy_registration.complete_partial_roxy_totp(24, max_attempts=3)

        self.assertEqual(result, success)
        self.assertEqual(once.call_count, 2)

    def test_enroll_uses_browser_context(self):
        driver = Mock()
        driver.execute_async_script.return_value = {
            "ok": True,
            "status": 200,
            "data": {"secret": "BASE32SECRET", "session_id": "session-1"},
        }

        result = roxy_registration._enroll_totp_in_browser(driver, "access-token")

        self.assertEqual(result, ("BASE32SECRET", "session-1"))
        driver.execute_async_script.assert_called_once()

    def test_activate_requires_explicit_success(self):
        driver = Mock()
        driver.execute_async_script.return_value = {
            "ok": True,
            "status": 200,
            "data": {"success": False},
        }
        with patch.object(roxy_registration.pyotp.TOTP, "now", return_value="123456"):
            with self.assertRaisesRegex(RuntimeError, "success=false"):
                roxy_registration._activate_totp_in_browser(
                    driver, "access-token", "BASE32SECRET", "session-1"
                )

    def test_activate_retries_one_400_in_next_totp_window(self):
        driver = Mock()
        with patch.object(
            roxy_registration,
            "_browser_json_request",
            side_effect=[RuntimeError("status=400 error=Invalid request"), {"success": True}],
        ) as request, patch.object(roxy_registration.time, "sleep") as sleep, patch.object(
            roxy_registration.pyotp.TOTP, "now", side_effect=["123456", "654321"]
        ):
            self.assertTrue(roxy_registration._activate_totp_in_browser(
                driver, "access-token", "BASE32SECRET", "session-1"
            ))

        self.assertEqual(request.call_count, 2)
        sleep.assert_called_once()

    def test_browser_request_rejects_http_error_without_leaking_token(self):
        driver = Mock()
        driver.execute_async_script.return_value = {
            "ok": False,
            "status": 403,
            "text": "forbidden",
        }

        with self.assertRaisesRegex(RuntimeError, "status=403") as ctx:
            roxy_registration._browser_json_request(
                driver,
                "/backend-api/accounts/mfa/enroll",
                access_token="sensitive-token",
                body={"factor_type": "totp"},
            )

        self.assertNotIn("sensitive-token", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
