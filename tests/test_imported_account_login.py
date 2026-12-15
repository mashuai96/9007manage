import unittest
from unittest.mock import Mock, patch

from core.imported_account_login import (
    classify_login_state,
    current_totp,
    login_with_imported_credentials,
)


class FakeDriver:
    def __init__(self, states):
        self.states = list(states)
        self.actions = []
        first = self.states[0] if self.states else {}
        self.current_url = first.get("url", "") if isinstance(first, dict) else ""

    def execute_script(self, script, *args):
        if "imported-account-snapshot" in script:
            if not self.states:
                return {"url": self.current_url}
            state = self.states.pop(0)
            if isinstance(state, BaseException):
                raise state
            self.current_url = state.get("url", self.current_url)
            return state
        if "imported-account-submit-field" in script:
            self.actions.append(("submit", args[0], args[1]))
            return {"ok": True}
        if "imported-account-fill-otp" in script:
            self.actions.append(("otp", args[0]))
            return {"ok": True, "count": 1}
        if "imported-account-choose-password" in script:
            self.actions.append(("choose_password",))
            return {"ok": True}
        if "imported-account-accept-authorization" in script:
            self.actions.append(("authorize",))
            return {"ok": True}
        raise AssertionError("unexpected browser script")

    def refresh(self):
        self.actions.append(("refresh",))


class ImportedAccountLoginTests(unittest.TestCase):
    def test_classifies_password_totp_email_otp_and_accepted_states(self):
        self.assertEqual(
            classify_login_state({"url": "/log-in/password", "has_password": True}),
            "password",
        )
        self.assertEqual(
            classify_login_state({"url": "/log-in", "has_email": True}),
            "email",
        )
        self.assertEqual(
            classify_login_state({"url": "/mfa", "has_otp": True, "text": "Authenticator app"}),
            "totp",
        )
        self.assertEqual(
            classify_login_state({"url": "/email-verification", "has_otp": True}),
            "email_otp_unsupported",
        )
        self.assertEqual(classify_login_state({"url": "/add-phone"}), "accepted")
        self.assertEqual(
            classify_login_state({"url": "https://chatgpt.com/", "has_password": False, "has_otp": False}),
            "accepted",
        )
        self.assertEqual(
            classify_login_state({"url": "https://chatgpt.com/auth/login"}),
            "waiting",
        )
        self.assertEqual(
            classify_login_state({"url": "https://chatgpt.com/auth/login", "accepted_hint": True}),
            "waiting",
        )
        self.assertEqual(
            classify_login_state({"url": "https://auth.openai.com/oauth/consent", "accepted_hint": True}),
            "authorize",
        )
        self.assertEqual(
            classify_login_state({
                "url": (
                    "https://auth.openai.com/api/accounts/authorize"
                    "?redirect_uri=https%3A%2F%2Fchatgpt.com%2Fapi%2Fauth%2Fcallback%2Fopenai"
                ),
            }),
            "waiting",
        )
        self.assertEqual(
            classify_login_state({"url": "https://chatgpt.com/", "text": "Just a moment... Cloudflare"}),
            "waiting",
        )

    @patch("core.imported_account_login.time.time", return_value=1786089600)
    def test_current_totp_returns_six_digits(self, _time):
        code = current_totp("JBSWY3DPEHPK3PXP")
        self.assertEqual(len(code), 6)
        self.assertTrue(code.isdigit())

    def test_login_submits_password_then_fresh_totp(self):
        driver = FakeDriver([
            {"url": "/log-in/password", "has_password": True},
            {"url": "/mfa", "has_otp": True, "text": "Authenticator app"},
            {"url": "/add-phone"},
        ])

        result = login_with_imported_credentials(
            driver,
            openai_password="private-password",
            totp_secret="JBSWY3DPEHPK3PXP",
            timeout=2,
            poll_interval=0,
        )

        self.assertEqual(result, "accepted")
        self.assertEqual(driver.actions[0], ("submit", "password", "private-password"))
        self.assertEqual(driver.actions[1][0], "otp")
        self.assertEqual(len(driver.actions[1][1]), 6)

    def test_login_can_submit_repeated_email_step_before_password(self):
        driver = FakeDriver([
            {"url": "https://auth.openai.com/log-in", "has_email": True},
            {"url": "/log-in/password", "has_password": True},
            {"url": "/mfa", "has_otp": True, "text": "Authenticator app"},
            {"url": "/add-phone"},
        ])

        result = login_with_imported_credentials(
            driver,
            email="user@example.com",
            openai_password="private-password",
            totp_secret="JBSWY3DPEHPK3PXP",
            timeout=2,
            poll_interval=0,
        )

        self.assertEqual(result, "accepted")
        self.assertEqual(driver.actions[0], ("submit", "email", "user@example.com"))
        self.assertEqual(driver.actions[1][0:2], ("submit", "password"))

    def test_login_retries_totp_when_mfa_page_does_not_leave(self):
        driver = FakeDriver([
            {"url": "/mfa", "has_otp": True, "text": "Authenticator app"},
            {"url": "/mfa", "has_otp": True, "text": "Authenticator app"},
            {"url": "/add-phone"},
        ])

        result = login_with_imported_credentials(
            driver,
            openai_password="private-password",
            totp_secret="JBSWY3DPEHPK3PXP",
            timeout=2,
            poll_interval=0,
            totp_retry_interval=0,
        )

        self.assertEqual(result, "accepted")
        self.assertEqual([action[0] for action in driver.actions], ["otp", "otp"])

    def test_login_retries_snapshot_during_page_navigation(self):
        driver = FakeDriver([
            RuntimeError("Page.evaluate_handle: Execution context was destroyed, most likely because of a navigation"),
            {"url": "/log-in/password", "has_password": True},
            {"url": "/mfa", "has_otp": True, "text": "Authenticator app"},
            {"url": "/add-phone"},
        ])

        result = login_with_imported_credentials(
            driver,
            openai_password="private-password",
            totp_secret="JBSWY3DPEHPK3PXP",
            timeout=2,
            poll_interval=0,
        )

        self.assertEqual(result, "accepted")
        self.assertEqual(driver.actions[0][0:2], ("submit", "password"))

    def test_login_can_choose_password_option(self):
        driver = FakeDriver([
            {"url": "/challenge", "has_password_option": True},
            {"url": "/log-in/password", "has_password": True},
            {"url": "https://auth.openai.com/consent", "accepted_hint": True},
            {"url": "https://chatgpt.com/"},
        ])

        login_with_imported_credentials(
            driver,
            openai_password="private-password",
            totp_secret="JBSWY3DPEHPK3PXP",
            timeout=2,
            poll_interval=0,
        )

        self.assertEqual(driver.actions[0], ("choose_password",))
        self.assertEqual(driver.actions[1], ("submit", "password", "private-password"))
        self.assertEqual(driver.actions[2], ("authorize",))

    def test_login_confirms_authorize_page_before_accepting(self):
        driver = FakeDriver([
            {"url": "https://auth.openai.com/api/accounts/authorize", "accepted_hint": True},
            {"url": "https://chatgpt.com/"},
        ])

        result = login_with_imported_credentials(
            driver,
            openai_password="private-password",
            totp_secret="JBSWY3DPEHPK3PXP",
            timeout=2,
            poll_interval=0,
        )

        self.assertEqual(result, "accepted")
        self.assertEqual(driver.actions, [("authorize",)])

    @patch("core.imported_account_login._AUTHORIZE_WAIT_REFRESH_SECONDS", 0)
    def test_login_refreshes_stalled_authorize_transition_before_password(self):
        driver = FakeDriver([
            {"url": "https://auth.openai.com/api/accounts/authorize"},
            {"url": "/log-in/password", "has_password": True},
            {"url": "/mfa", "has_otp": True, "text": "Authenticator app"},
            {"url": "https://chatgpt.com/"},
        ])

        result = login_with_imported_credentials(
            driver,
            email="user@example.com",
            openai_password="private-password",
            totp_secret="JBSWY3DPEHPK3PXP",
            timeout=2,
            poll_interval=0,
        )

        self.assertEqual(result, "accepted")
        self.assertEqual(driver.actions[0], ("refresh",))
        self.assertEqual(driver.actions[1][0:2], ("submit", "password"))
        self.assertEqual(driver.actions[2][0], "otp")

    @patch("core.imported_account_login._PASSWORD_TRANSITION_REFRESH_SECONDS", 0)
    @patch("core.imported_account_login._PASSWORD_TRANSITION_PROXY_ROTATE_SECONDS", 0)
    def test_login_rotates_environment_when_password_transition_stays_empty(self):
        driver = FakeDriver([
            {"url": "https://auth.openai.com/log-in/password", "has_password": True},
            {"url": "https://auth.openai.com/log-in/password"},
            {"url": "https://auth.openai.com/log-in/password"},
        ])

        with self.assertRaisesRegex(RuntimeError, "auth login_with transition stalled"):
            login_with_imported_credentials(
                driver,
                email="user@example.com",
                openai_password="private-password",
                totp_secret="JBSWY3DPEHPK3PXP",
                timeout=2,
                poll_interval=0,
            )

        self.assertEqual(driver.actions[0][0:2], ("submit", "password"))
        self.assertIn(("refresh",), driver.actions)

    def test_email_otp_failure_does_not_echo_credentials(self):
        driver = FakeDriver([{"url": "/email-verification", "has_otp": True}])

        with self.assertRaises(RuntimeError) as raised:
            login_with_imported_credentials(
                driver,
                openai_password="private-password",
                totp_secret="JBSWY3DPEHPK3PXP",
                timeout=2,
                poll_interval=0,
            )

        message = str(raised.exception)
        self.assertIn("邮箱 OTP", message)
        self.assertNotIn("private-password", message)
        self.assertNotIn("JBSWY3DPEHPK3PXP", message)

    @patch("core.roxy_codex_oauth.login_with_imported_credentials")
    @patch("core.roxy_codex_oauth._submit_email_step")
    @patch("core.roxy_codex_oauth._type_email_address")
    @patch("core.roxy_codex_oauth._maybe_accept")
    def test_roxy_imported_login_uses_password_and_totp_not_mailbox_otp(
        self,
        _accept,
        type_email,
        submit_email,
        login_credentials,
    ):
        from core.roxy_codex_oauth import _fill_imported_account_credentials

        driver = Mock()
        _fill_imported_account_credentials(
            driver,
            email="user@example.com",
            openai_password="private-password",
            totp_secret="JBSWY3DPEHPK3PXP",
            auth_url="https://auth.openai.com/oauth/authorize?test=1",
        )

        driver.get.assert_called_once()
        type_email.assert_called_once_with(driver, "user@example.com", timeout=12)
        submit_email.assert_called_once_with(driver)
        login_credentials.assert_called_once_with(
            driver,
            openai_password="private-password",
            totp_secret="JBSWY3DPEHPK3PXP",
        )


if __name__ == "__main__":
    unittest.main()
