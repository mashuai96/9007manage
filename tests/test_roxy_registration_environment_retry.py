import unittest
from unittest.mock import Mock, patch

from core import roxy_registration


class RoxyRegistrationEnvironmentRetryTests(unittest.TestCase):
    def test_environment_error_classifier_covers_roxy_network_pages(self):
        self.assertTrue(roxy_registration._is_roxy_environment_error(
            "WebDriverException: net::ERR_SOCKS_CONNECTION_FAILED"
        ))
        self.assertTrue(roxy_registration._is_roxy_environment_error(
            "WebDriverException: net::ERR_CONNECTION_TIMED_OUT"
        ))
        self.assertTrue(roxy_registration._is_retryable_auth_error_state({
            "url": "chrome-error://chromewebdata/",
            "text": "このサイトにアクセスできません",
        }))
        self.assertTrue(roxy_registration._is_retryable_auth_error_state({
            "url": "https://auth.openai.com/email-verification",
            "text": "Failed to fetch",
        }))
        self.assertFalse(roxy_registration._is_roxy_environment_error(
            "New email reached the login password page; the email may already be registered"
        ))
        self.assertTrue(roxy_registration._is_roxy_environment_error(
            "StaleElementReferenceException: stale element reference"
        ))
        self.assertTrue(roxy_registration._is_roxy_environment_error(
            "Auth login_with transition stalled before the OpenAI form rendered"
        ))
        self.assertTrue(roxy_registration._is_roxy_environment_error(
            "等待 /api/auth/session accessToken 超时，最后响应: TimeoutException"
        ))
        self.assertTrue(roxy_registration._is_roxy_environment_error(
            "RuntimeError: Roxy API returned failure POST /browser/create: Request failed with status code 502"
        ))
        self.assertTrue(roxy_registration._is_roxy_environment_error(
            "Roxy API returned failure POST /browser/create: HTTP 503"
        ))
        self.assertTrue(roxy_registration._is_roxy_environment_error(
            "Roxy API 返回失败 POST /browser/create: 窗口额度不足"
        ))

        self.assertTrue(roxy_registration._is_roxy_environment_error(
            "RuntimeError: WSL could not connect to Windows ChromeDriver: ChromeDriver exited early with code 1"
        ))

    def test_quota_retry_uses_long_backoff(self):
        with patch.object(roxy_registration._cfg, "ROXY_WINDOW_QUOTA_RETRY_DELAY", 60, create=True):
            self.assertEqual(
                roxy_registration._roxy_environment_retry_delay(
                    "Roxy API returned failure POST /browser/create: window quota exhausted", 2
                ), 60
            )
            self.assertEqual(
                roxy_registration._roxy_environment_retry_delay(
                    "Roxy API 返回失败 POST /browser/create: 窗口额度不足", 2
                ), 60
            )

    def test_create_502_retries_same_email_and_waits(self):
        failed = {
            "success": False,
            "email": "same@example.com",
            "error": "RuntimeError: Roxy API returned failure POST /browser/create: Request failed with status code 502",
        }
        success = {"success": True, "email": "same@example.com", "account_id": 42}
        with patch.object(roxy_registration, "_run_roxy_registration_once", side_effect=[failed, success]) as once, patch.object(
            roxy_registration, "_check_manual_stop"
        ), patch.object(roxy_registration.registration_progress, "report"), patch.object(
            roxy_registration.time, "sleep"
        ) as sleep, patch.object(roxy_registration._cfg, "ROXY_REGISTRATION_ENV_MAX_ATTEMPTS", 3, create=True), patch.object(
            roxy_registration._cfg, "ROXY_REGISTRATION_ENV_RETRY_DELAY", 2, create=True
        ):
            result = roxy_registration.run_roxy_registration("same@example.com", "Test User", "1990-01-01")
        self.assertTrue(result["success"])
        self.assertEqual(once.call_count, 2)
        self.assertEqual([c.kwargs["email"] for c in once.call_args_list], ["same@example.com", "same@example.com"])
        sleep.assert_called_once_with(2)

    def test_proxy_pool_retry_uses_a_different_proxy(self):
        proxies = [
            "http://user:pass@proxy-one.example:10001",
            "http://user:pass@proxy-two.example:10002",
        ]
        failed = {
            "success": False,
            "email": "same@example.com",
            "error": "RoxyEnvironmentError: net::ERR_TIMED_OUT",
        }
        success = {"success": True, "email": "same@example.com", "account_id": 42}
        with patch("config.proxy.PROXY_POOL", proxies), patch.object(
            roxy_registration._cfg, "ROXY_CREATE_USE_PROXY_POOL", True, create=True
        ), patch.object(
            roxy_registration._cfg, "ROXY_REGISTRATION_ENV_MAX_ATTEMPTS", 2, create=True
        ), patch.object(
            roxy_registration._cfg, "ROXY_REGISTRATION_ENV_RETRY_DELAY", 0, create=True
        ), patch.object(
            roxy_registration, "_run_roxy_registration_once", side_effect=[failed, success]
        ) as once, patch.object(
            roxy_registration, "_check_manual_stop"
        ), patch.object(roxy_registration.registration_progress, "report"):
            result = roxy_registration.run_roxy_registration(
                "same@example.com", "Test User", "1990-01-01"
            )

        self.assertTrue(result["success"])
        used = [call.kwargs["proxy"] for call in once.call_args_list]
        self.assertEqual(used, proxies)

    def test_home_network_error_page_fails_immediately(self):
        state = {
            "url": "chrome-error://chromewebdata/",
            "title": "chatgpt.com",
            "body": "This site can't be reached ERR_TIMED_OUT",
            "inputs": [],
        }
        driver = Mock()
        with patch.object(roxy_registration, "_safe_get"), patch.object(
            roxy_registration, "_maybe_accept"
        ), patch.object(
            roxy_registration, "_switch_to_auth_window_if_any"
        ), patch.object(
            roxy_registration, "_has_access_token", return_value=False
        ), patch.object(
            roxy_registration, "_is_login_password_page", return_value=False
        ), patch.object(
            roxy_registration, "_is_signup_password_page", return_value=False
        ), patch.object(
            roxy_registration, "_is_email_verification_page", return_value=False
        ), patch.object(roxy_registration, "_email_entry_state", return_value=state), patch.object(
            roxy_registration.time, "sleep"
        ):
            with self.assertRaisesRegex(roxy_registration.RoxyEnvironmentError, "proxy/network error"):
                roxy_registration._open_roxy_home_login(
                    driver, "same@example.com", timeout=90
                )

    def test_profile_age_input_is_not_mistaken_for_otp(self):
        driver = Mock(current_url="https://auth.openai.com/about-you")
        state = {
            "url": "https://auth.openai.com/about-you",
            "inputs": [
                {"type": "text", "name": "name", "autocomplete": "name"},
                {"type": "number", "name": "age", "inputmode": "numeric"},
            ],
        }

        self.assertEqual(
            roxy_registration._email_verification_state(driver, state),
            "other",
        )

    def test_numeric_input_is_otp_on_email_verification_page(self):
        driver = Mock(current_url="https://auth.openai.com/email-verification")
        state = {
            "url": "https://auth.openai.com/email-verification",
            "inputs": [{"type": "text", "name": "pin", "inputmode": "numeric"}],
        }

        self.assertEqual(
            roxy_registration._email_verification_state(driver, state),
            "input",
        )

    def test_new_roxy_profile_clears_inherited_openai_state(self):
        driver = Mock()

        roxy_registration._clear_registration_browser_state(driver)

        driver.execute_cdp_cmd.assert_any_call("Network.clearBrowserCookies", {})
        origins = [
            call.args[1]["origin"]
            for call in driver.execute_cdp_cmd.call_args_list
            if call.args and call.args[0] == "Storage.clearDataForOrigin"
        ]
        self.assertIn("https://auth.openai.com", origins)
        self.assertIn("https://chatgpt.com", origins)
        driver.get.assert_called_once_with("about:blank")

    def test_same_email_uses_fresh_attempt_after_environment_failure(self):
        failed = {
            "success": False,
            "email": "same@example.com",
            "error": "WebDriverException: net::ERR_SOCKS_CONNECTION_FAILED",
        }
        success = {"success": True, "email": "same@example.com", "account_id": 42}
        with patch.object(
            roxy_registration,
            "_run_roxy_registration_once",
            side_effect=[failed, success],
        ) as once, patch.object(roxy_registration, "_check_manual_stop"), patch.object(
            roxy_registration.registration_progress, "report"
        ), patch.object(roxy_registration.time, "sleep"), patch.object(
            roxy_registration._cfg, "ROXY_REGISTRATION_ENV_MAX_ATTEMPTS", 3, create=True
        ), patch.object(
            roxy_registration._cfg, "ROXY_REGISTRATION_ENV_RETRY_DELAY", 0, create=True
        ):
            result = roxy_registration.run_roxy_registration(
                "same@example.com", "Test User", "1990-01-01", otp_code="123456"
            )

        self.assertTrue(result["success"])
        self.assertEqual(once.call_count, 2)
        self.assertEqual(
            [call.kwargs["email"] for call in once.call_args_list],
            ["same@example.com", "same@example.com"],
        )
        self.assertEqual(once.call_args_list[0].kwargs["otp_code"], "123456")
        self.assertIsNone(once.call_args_list[1].kwargs["otp_code"])

    def test_non_environment_failure_is_not_retried(self):
        terminal = {
            "success": False,
            "email": "used@example.com",
            "error": "RuntimeError: 该邮箱已被注册",
        }
        with patch.object(
            roxy_registration, "_run_roxy_registration_once", return_value=terminal
        ) as once, patch.object(roxy_registration, "_check_manual_stop"), patch.object(
            roxy_registration._cfg, "ROXY_REGISTRATION_ENV_MAX_ATTEMPTS", 4, create=True
        ):
            result = roxy_registration.run_roxy_registration(
                "used@example.com", "Test User", "1990-01-01"
            )

        self.assertEqual(result, terminal)
        once.assert_called_once()

    def test_unreachable_proxy_pool_does_not_repeat_outer_environment_loop(self):
        failed = {
            "success": False,
            "email": "same@example.com",
            "error": "RuntimeError: Roxy proxy pool has no reachable candidate after 8 preflight attempts",
        }
        with patch.object(
            roxy_registration, "_run_roxy_registration_once", return_value=failed
        ) as once, patch.object(roxy_registration, "_check_manual_stop"), patch.object(
            roxy_registration._cfg, "ROXY_REGISTRATION_ENV_MAX_ATTEMPTS", 4, create=True
        ):
            result = roxy_registration.run_roxy_registration(
                "same@example.com", "Test User", "1990-01-01"
            )

        self.assertEqual(result, failed)
        once.assert_called_once()

    def test_explicit_retry_action_requires_recognized_error_page(self):
        button = Mock()
        button.text = "Try again"
        button.get_attribute.return_value = ""
        driver = Mock()
        driver.execute_script.return_value = button
        failed_state = {
            "url": "https://auth.openai.com/email-verification",
            "text": "Failed to fetch",
        }

        with patch.object(roxy_registration, "_human_click") as click:
            self.assertTrue(roxy_registration._click_retryable_auth_action(driver, failed_state))
            click.assert_called_once_with(driver, button, label="auth_retry")

        driver.reset_mock()
        with patch.object(roxy_registration, "_human_click") as click:
            self.assertFalse(roxy_registration._click_retryable_auth_action(
                driver,
                {"url": "https://auth.openai.com/about-you", "text": "Continue"},
            ))
            driver.execute_script.assert_not_called()
            click.assert_not_called()

    def test_login_with_empty_transition_rotates_environment(self):
        driver = Mock(current_url="https://chatgpt.com/auth/login_with?login_hint=test@example.com")
        with patch.object(roxy_registration, "_email_input_value_state", return_value={
            "url": driver.current_url,
            "inputs": [],
        }), patch.object(roxy_registration, "_email_entry_state", return_value={
            "url": driver.current_url,
            "inputs": [],
            "title": "ChatGPT",
            "body": "",
        }), patch.object(roxy_registration.time, "sleep"):
            with self.assertRaises(roxy_registration.RoxyEnvironmentError):
                roxy_registration._wait_email_submit_next_state(driver, "test@example.com", timeout=0)

    def test_profile_page_limits_retry_clicks_then_rotates_environment(self):
        state = {
            "url": "https://auth.openai.com/email-verification",
            "text": "Failed to fetch",
            "inputs": [],
        }
        driver = Mock()
        with patch.object(roxy_registration, "_has_access_token", return_value=False), patch.object(
            roxy_registration, "_page_snapshot", return_value=state
        ), patch.object(
            roxy_registration, "_click_retryable_auth_action", return_value=True
        ) as click, patch.object(roxy_registration.time, "sleep"):
            with self.assertRaises(roxy_registration.RoxyEnvironmentError):
                roxy_registration._complete_profile_page(
                    driver, "Test User", "1990-01-01", timeout=60
                )

        self.assertEqual(click.call_count, 2)

    def test_password_snapshot_script_collects_visible_errors(self):
        driver = Mock()
        driver.execute_script.return_value = {
            "url": "https://auth.openai.com/create-account/password",
            "text": "Failed to fetch",
            "error_text": "Failed to fetch",
        }

        state = roxy_registration._password_page_state(driver)

        self.assertEqual(state["error_text"], "Failed to fetch")
        script = driver.execute_script.call_args.args[0]
        self.assertIn("role=\"alert\"", script)
        self.assertIn("document.body?.innerText", script)

    def test_static_password_rules_are_not_a_validation_error(self):
        state = {
            "title": "Create a password - OpenAI",
            "text": "Your password must contain: At least 12 characters. Complete.",
            "error_text": "",
            "inputs": [{"type": "password", "name": "password", "ariaInvalid": ""}],
        }

        self.assertEqual(roxy_registration._password_validation_error(state), "")

    def test_password_field_error_is_reported(self):
        state = {
            "text": "Your password must contain: At least 12 characters.",
            "error_text": "Password must contain at least 12 characters",
            "inputs": [{"type": "password", "name": "password", "ariaInvalid": "true"}],
        }

        self.assertIn("at least 12", roxy_registration._password_validation_error(state).lower())

    def test_environment_failure_keeps_email_lease_for_outer_retry(self):
        opened = Mock(profile_id="profile-1", proxy_url="socks5://proxy.example:1080", raw={})
        client = Mock()
        client.open_profile.return_value = opened
        with patch.object(roxy_registration, "RoxyBrowserClient", return_value=client), patch.object(
            roxy_registration, "_build_driver", side_effect=RuntimeError("ERR_SOCKS_CONNECTION_FAILED")
        ), patch("core.email_provider.release_email") as release, patch(
            "core.email_provider.release_email_if_unconsumed"
        ) as release_unconsumed:
            result = roxy_registration._run_roxy_registration_once(
                "same@example.com", "Test User", "1990-01-01"
            )

        self.assertFalse(result["success"])
        release.assert_not_called()
        release_unconsumed.assert_not_called()
        client.cleanup_profile.assert_called_once_with(opened)

    def test_explicit_proxy_is_forwarded_to_roxy_profile_creation(self):
        proxy = "socks5h://user:pass@proxy.example:1080"
        opened = Mock(profile_id="profile-1", proxy_url=proxy, raw={})
        client = Mock()
        client.open_profile.return_value = opened
        with patch.object(roxy_registration, "RoxyBrowserClient", return_value=client), patch.object(
            roxy_registration, "_build_driver", side_effect=RuntimeError("ERR_SOCKS_CONNECTION_FAILED")
        ), patch("core.email_provider.release_email"), patch(
            "core.email_provider.release_email_if_unconsumed"
        ):
            roxy_registration._run_roxy_registration_once(
                "same@example.com", "Test User", "1990-01-01", proxy=proxy
            )

        client.open_profile.assert_called_once_with(proxy_url=proxy)

    def test_proxy_chain_forwards_local_gateway_to_roxy_and_cleans_it(self):
        upstream = "socks5h://user:pass@proxy.example:1080"
        local = "socks5://127.0.0.1:40123"
        chain = Mock(local_proxy_url=local, upstream_proxy_url=upstream)
        opened = Mock(profile_id="profile-1", proxy_url=local, raw={})
        client = Mock()
        client.open_profile.return_value = opened
        with patch.object(roxy_registration, "RoxyBrowserClient", return_value=client), patch.object(
            roxy_registration._cfg, "ROXY_PROXY_CHAIN_ENABLED", True, create=True
        ), patch(
            "core.roxy_proxy_chain.start_roxy_proxy_chain", return_value=chain
        ) as start_chain, patch.object(
            roxy_registration, "_build_driver", side_effect=RuntimeError("ERR_TIMED_OUT")
        ), patch("core.email_provider.release_email"), patch(
            "core.email_provider.release_email_if_unconsumed"
        ):
            result = roxy_registration._run_roxy_registration_once(
                "same@example.com", "Test User", "1990-01-01", proxy=upstream
            )

        self.assertFalse(result["success"])
        start_chain.assert_called_once_with(upstream)
        client.open_profile.assert_called_once_with(proxy_url=local)
        chain.close.assert_called_once_with()

    def test_saved_password_on_signup_page_resumes_signup_with_same_password(self):
        opened = Mock(profile_id="profile-1", proxy_url="socks5://proxy.example:1080", raw={})
        client = Mock()
        client.open_profile.return_value = opened
        driver = Mock()
        with patch.object(roxy_registration, "RoxyBrowserClient", return_value=client), patch.object(
            roxy_registration, "_build_driver", return_value=driver
        ), patch.object(roxy_registration, "_clear_registration_browser_state"), patch.object(
            roxy_registration, "_safe_get"
        ) as safe_get, patch.object(roxy_registration, "_page_warmup"), patch.object(
            roxy_registration, "_maybe_accept"
        ), patch.object(roxy_registration, "_open_roxy_home_login", return_value="password"), patch.object(
            roxy_registration.db,
            "get_account_by_email",
            return_value={"openai_password": "saved-password", "totp_secret": ""},
        ), patch.object(
            roxy_registration,
            "_fill_password_page_if_present",
            return_value="saved-password",
        ) as fill_password, patch("core.imported_account_login.login_with_imported_credentials") as login, patch.object(
            roxy_registration, "_is_email_verified_page", return_value=True
        ), patch.object(
            roxy_registration, "_complete_profile_page", return_value=False
        ), patch.object(
            roxy_registration, "_fetch_chatgpt_session", side_effect=RuntimeError("stop after login recovery")
        ), patch.object(roxy_registration, "_check_manual_stop"), patch.object(
            roxy_registration, "_quit_driver"
        ), patch.object(roxy_registration, "human_delay"):
            result = roxy_registration._run_roxy_registration_once(
                "same@example.com", "Test User", "1990-01-01"
            )

        self.assertFalse(result["success"])
        login.assert_not_called()
        fill_password.assert_called_once_with(
            driver,
            "same@example.com",
            timeout=25,
            preferred_password="saved-password",
        )
        self.assertFalse(any(
            call.args and call.args[1] == "https://auth.openai.com/log-in/password"
            for call in safe_get.call_args_list
        ))

    def test_checkpoint_is_refreshed_after_email_transition(self):
        opened = Mock(profile_id="profile-1", proxy_url="socks5://proxy.example:1080", raw={})
        client = Mock()
        client.open_profile.return_value = opened
        driver = Mock()
        with patch.object(roxy_registration, "RoxyBrowserClient", return_value=client), patch.object(
            roxy_registration, "_build_driver", return_value=driver
        ), patch.object(roxy_registration, "_clear_registration_browser_state"), patch.object(
            roxy_registration, "_safe_get"
        ), patch.object(roxy_registration, "_page_warmup"), patch.object(
            roxy_registration, "_maybe_accept"
        ), patch.object(roxy_registration, "_open_roxy_home_login", return_value="otp"), patch.object(
            roxy_registration, "_load_registration_checkpoint", side_effect=[{}, {
                "openai_password": "saved-password", "totp_secret": ""
            }, {
                "openai_password": "saved-password", "totp_secret": ""
            }]
        ) as load_checkpoint, patch.object(
            roxy_registration, "_open_signup_password_from_verification", return_value="login_password"
        ) as open_password, patch(
            "core.imported_account_login.login_with_imported_credentials"
        ) as login, patch.object(
            roxy_registration, "_fetch_chatgpt_session", side_effect=RuntimeError("stop after login recovery")
        ), patch.object(roxy_registration, "_check_manual_stop"), patch.object(
            roxy_registration, "_quit_driver"
        ), patch.object(roxy_registration, "human_delay"):
            result = roxy_registration._run_roxy_registration_once(
                "same@example.com", "Test User", "1990-01-01"
            )

        self.assertFalse(result["success"])
        self.assertEqual(load_checkpoint.call_count, 3)
        open_password.assert_called_once_with(driver, timeout=20, allow_login_password=True)
        login.assert_called_once()
        self.assertEqual(login.call_args.kwargs["openai_password"], "saved-password")


if __name__ == "__main__":
    unittest.main()
