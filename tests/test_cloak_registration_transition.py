import unittest
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import Mock, patch

from core.cloakbrowser_registration import (
    _open_home_login,
    _open_signup_authorization,
    _playwright_cookies_from_session,
    _prepare_registration_authorization,
    _registration_proxy_candidates,
    _resolve_registration_proxy,
    _recover_registration_session_with_password,
    run_cloak_registration,
)
from core.roxy_registration import (
    _click_resend_email_otp,
    _email_verification_state,
    _fill_password_page_if_present,
    _has_explicit_otp_error,
    _open_signup_password_from_verification,
    _type_otp,
    _submit_email_and_wait_next,
    _submit_email_step,
    _wait_email_submit_next_state,
)


class CloakRegistrationTransitionTests(unittest.TestCase):
    def test_registration_browser_rotates_sticky_proxy_after_cloudflare_timeout(self):
        candidates = [
            "socks5h://user:pass@proxy-one.example:10000",
            "socks5h://user:pass@proxy-two.example:10000",
        ]
        first_driver = Mock()
        second_driver = Mock()
        first_opened = SimpleNamespace(profile_id="first", raw={"proxy": candidates[0]})
        second_opened = SimpleNamespace(profile_id="second", raw={"proxy": candidates[1]})
        session_info = {"accessToken": "fresh-at", "user": {}, "account": {}}

        with ExitStack() as stack:
            stack.enter_context(patch(
                "core.cloakbrowser_registration._registration_proxy_candidates",
                return_value=candidates,
            ))
            build_context = stack.enter_context(patch(
                "core.cloakbrowser_registration._build_signup_authorization_context",
                return_value=("https://auth.openai.com/authorize", []),
            ))
            build_driver = stack.enter_context(patch(
                "core.cloakbrowser_registration.build_cloak_driver",
                side_effect=[(first_driver, first_opened), (second_driver, second_opened)],
            ))
            stack.enter_context(patch("core.cloakbrowser_registration._clear_registration_browser_state"))
            stack.enter_context(patch(
                "core.cloakbrowser_registration._open_home_login",
                side_effect=[RuntimeError("Cloudflare challenge timeout"), "otp"],
            ))
            stack.enter_context(patch("core.cloakbrowser_registration._capture_challenge_diagnostic"))
            stack.enter_context(patch(
                "core.cloakbrowser_registration._prefer_password_registration",
                return_value=False,
            ))
            stack.enter_context(patch("core.cloakbrowser_registration.wait_for_otp", return_value="123456"))
            stack.enter_context(patch("core.cloakbrowser_registration._clear_otp_inputs"))
            stack.enter_context(patch("core.cloakbrowser_registration._type_otp"))
            stack.enter_context(patch("core.cloakbrowser_registration._click_continue"))
            stack.enter_context(patch(
                "core.cloakbrowser_registration._wait_after_email_otp_submit",
                return_value="accepted",
            ))
            stack.enter_context(patch(
                "core.cloakbrowser_registration._complete_profile_page",
                return_value=False,
            ))
            stack.enter_context(patch(
                "core.cloakbrowser_registration._fetch_chatgpt_session",
                return_value=session_info,
            ))
            stack.enter_context(patch("core.cloakbrowser_registration.save_account_data", return_value=42))
            stack.enter_context(patch(
                "core.cloakbrowser_registration.resolve_email_source",
                return_value="generic_api",
            ))
            stack.enter_context(patch("core.cloakbrowser_registration.human_delay"))
            stack.enter_context(patch("core.cloakbrowser_registration._maybe_accept"))
            stack.enter_context(patch("core.cloakbrowser_registration._check_manual_stop"))
            stack.enter_context(patch("core.cloakbrowser_registration._twofa_cfg.ENABLE_2FA", False))
            stack.enter_context(patch("core.cloakbrowser_registration._cfg.CLOAK_KEEP_BROWSER_OPEN", False))
            stack.enter_context(patch("config.codex.ENABLE_CODEX_AUTO", False))
            result = run_cloak_registration(
                "user@example.com",
                "Example User",
                "1990-01-01",
            )

        self.assertTrue(result["success"])
        build_context.assert_not_called()
        self.assertEqual([call.kwargs["proxy"] for call in build_driver.call_args_list], candidates)
        first_driver.quit.assert_called_once_with()
        second_driver.quit.assert_called_once_with()

    def test_homepage_login_is_dom_driven_even_when_url_stays_homepage(self):
        login_button = Mock()
        driver = Mock(current_url="https://chatgpt.com/")
        driver.execute_script.return_value = login_button
        email_state = {
            "url": "https://chatgpt.com/",
            "inputs": [{"type": "email", "name": "email", "autocomplete": "email"}],
        }

        with patch("core.cloakbrowser_registration._safe_get") as safe_get, patch(
            "core.cloakbrowser_registration._maybe_accept"
        ), patch(
            "core.cloakbrowser_registration._has_access_token", return_value=False
        ), patch(
            "core.cloakbrowser_registration._is_login_password_page", return_value=False
        ), patch(
            "core.cloakbrowser_registration._is_signup_password_page", return_value=False
        ), patch(
            "core.cloakbrowser_registration._is_email_verification_page", return_value=False
        ), patch(
            "core.cloakbrowser_registration._email_entry_state",
            side_effect=[{"url": "https://chatgpt.com/", "inputs": []}, email_state],
        ), patch(
            "core.cloakbrowser_registration._submit_email_and_wait_next", return_value="otp"
        ) as submit_email, patch("core.cloakbrowser_registration.time.sleep"):
            result = _open_home_login(driver, "test@example.com", timeout=2)

        self.assertEqual(result, "otp")
        safe_get.assert_called_once_with(
            driver, "https://chatgpt.com/", timeout=45, attempts=2, accept_hosts=("chatgpt.com",)
        )
        login_button.click.assert_called_once_with()
        submit_email.assert_called_once()

    def test_registration_worker_count_is_normalized(self):
        from core import live_check_service, registration_service

        self.assertEqual(registration_service._normalize_workers(None), 3)
        self.assertEqual(registration_service._normalize_workers(5), 5)
        self.assertEqual(registration_service._normalize_workers(99), 16)
        self.assertEqual(registration_service._normalize_workers(0), 1)
        self.assertEqual(live_check_service._PROXY_ATTEMPTS, 10)

    def test_registered_email_is_disabled_and_replaced_in_same_job(self):
        from core import registration_service

        run_registration = Mock(side_effect=[
            {
                "success": False,
                "email": "used@example.com",
                "error": "选择密码注册后进入了登录密码页，邮箱可能已注册",
            },
            {
                "success": True,
                "email": "fresh@example.com",
                "account_id": 42,
            },
        ])
        with patch(
            "core.registration_service._prepare_registration_args",
            side_effect=[
                ("used@example.com", "Example User", "1990-01-01"),
                ("fresh@example.com", "Example User", "1990-01-01"),
            ],
        ), patch(
            "core.registration_service.db.get_job",
            return_value={"id": 200, "email": ""},
        ), patch(
            "core.registration_service.db.update_job",
        ), patch(
            "core.registration_service.check_stop_requested",
        ), patch(
            "core.registration_service._disable_job_email",
            return_value=True,
        ) as disable_email, patch(
            "core.registration_service._can_retry_with_fresh_email",
            return_value=True,
        ):
            result, email, handled = registration_service._run_registration_with_fresh_email_retry(
                200,
                run_registration,
            )

        self.assertTrue(result["success"])
        self.assertEqual(email, "fresh@example.com")
        self.assertFalse(handled)
        self.assertEqual(run_registration.call_count, 2)
        disable_email.assert_called_once()

    def test_preassigned_registered_email_does_not_steal_next_job_email(self):
        from core import registration_service

        error = "选择密码注册后进入了登录密码页，邮箱可能已注册"
        run_registration = Mock(return_value={
            "success": False,
            "email": "reserved@example.com",
            "error": error,
        })
        with patch(
            "core.registration_service.db.get_job",
            return_value={"id": 202, "email": "reserved@example.com"},
        ), patch(
            "core.registration_service._prepare_registration_args",
            return_value=("reserved@example.com", "Example User", "1990-01-01"),
        ) as prepare, patch(
            "core.registration_service.db.update_job",
        ) as update_job, patch(
            "core.registration_service.check_stop_requested",
        ), patch(
            "core.registration_service._disable_job_email",
            return_value=True,
        ) as disable_email, patch(
            "core.registration_service._can_retry_with_fresh_email",
            return_value=True,
        ):
            result, email, handled = registration_service._run_registration_with_fresh_email_retry(
                202,
                run_registration,
            )

        self.assertFalse(result["success"])
        self.assertEqual(email, "reserved@example.com")
        self.assertTrue(handled)
        run_registration.assert_called_once()
        prepare.assert_called_once()
        disable_email.assert_called_once_with("reserved@example.com", error)
        self.assertNotIn(((202,), {"email": ""}), [
            (call.args, call.kwargs) for call in update_job.call_args_list
        ])

    def test_resume_pending_registration_jobs_preserves_preassigned_email(self):
        from core import registration_service

        jobs = [
            {"id": 3, "status": "pending", "email": "three@example.com", "log_file": "three.log"},
            {"id": 2, "status": "pending", "email": "two@example.com", "log_file": "two.log"},
            {"id": 1, "status": "success", "email": "done@example.com", "log_file": "done.log"},
        ]
        executor = Mock()
        with patch.object(registration_service.db, "list_jobs", return_value=jobs), patch.object(
            registration_service, "get_executor", return_value=executor
        ), patch.object(registration_service, "_resumed_pending_job_ids", set()):
            resumed = registration_service.resume_pending_registration_jobs(max_workers=3)

        self.assertEqual(resumed, 2)
        self.assertEqual(executor.submit.call_args_list, [
            unittest.mock.call(registration_service._run_one_job, 2, "two.log"),
            unittest.mock.call(registration_service._run_one_job, 3, "three.log"),
        ])

    def test_missing_password_registration_entry_stops_without_replacing_email(self):
        from core import registration_service

        error = "邮箱验证页未显示“使用密码继续”，该邮箱已被注册"
        run_registration = Mock(return_value={
            "success": False,
            "email": "used@example.com",
            "error": error,
        })
        with patch(
            "core.registration_service._prepare_registration_args",
            return_value=("used@example.com", "Example User", "1990-01-01"),
        ), patch(
            "core.registration_service.db.get_job",
            return_value={"id": 201, "email": ""},
        ), patch(
            "core.registration_service.db.update_job",
        ), patch(
            "core.registration_service.check_stop_requested",
        ), patch(
            "core.registration_service._disable_job_email",
            return_value=True,
        ) as disable_email, patch(
            "core.registration_service._can_retry_with_fresh_email",
            return_value=True,
        ):
            result, email, handled = registration_service._run_registration_with_fresh_email_retry(
                201,
                run_registration,
            )

        self.assertFalse(result["success"])
        self.assertEqual(result["error"], error)
        self.assertEqual(email, "used@example.com")
        self.assertTrue(handled)
        run_registration.assert_called_once()
        disable_email.assert_called_once_with("used@example.com", error)

    def test_session_recovery_rotates_proxy_and_never_uses_direct(self):
        candidates = [
            "socks5h://user:pass@failed.example:10000",
            "socks5h://user:pass@proxy-two.example:10000",
            "socks5h://user:pass@proxy-three.example:10000",
        ]
        with patch(
            "core.cloakbrowser_registration._registration_proxy_candidates",
            return_value=candidates,
        ), patch(
            "core.account_liveness._login_with_password_totp",
            side_effect=[
                RuntimeError("Cloudflare challenge timeout"),
                ({"accessToken": "fresh-at"}, candidates[2]),
            ],
        ) as password_login:
            session, effective_proxy = _recover_registration_session_with_password(
                "user@example.com",
                "private-password",
                None,
                candidates[0],
            )

        self.assertEqual(session["accessToken"], "fresh-at")
        self.assertEqual(effective_proxy, candidates[2])
        self.assertEqual(
            [call.args[0] for call in password_login.call_args_list],
            candidates[1:],
        )
        self.assertTrue(all(call.args[0] for call in password_login.call_args_list))

    def test_registration_proxy_keeps_socks5h_for_protocol_requests(self):
        proxy = "socks5h://user:pass@proxy.example:10000"

        self.assertEqual(_resolve_registration_proxy(proxy), proxy)

    def test_registration_proxy_is_selected_once_before_browser_launch(self):
        proxy = "socks5h://user:pass@proxy.example:10000"

        with patch("config.proxy.pick_proxy", return_value=proxy) as pick_proxy:
            self.assertEqual(_resolve_registration_proxy(None), proxy)

        pick_proxy.assert_called_once_with()

    def test_registration_proxy_pool_uses_ten_distinct_candidates(self):
        pool = [f"socks5h://user:pass@proxy-{i}.example:10000" for i in range(12)]

        with patch(
            "core.cloakbrowser_registration._resolve_registration_proxy",
            return_value=pool[0],
        ), patch(
            "core.proxy_leases.normalized_proxy_pool", return_value=pool
        ), patch("core.cloakbrowser_registration.random.shuffle"):
            candidates = _registration_proxy_candidates(None)

        self.assertEqual(len(candidates), 10)
        self.assertEqual(len(set(candidates)), 10)
        self.assertEqual(candidates[0], pool[0])

    def test_registration_authorization_rotates_blocked_pool_proxy(self):
        candidates = [
            "socks5h://user:pass@blocked.example:10000",
            "socks5h://user:pass@working.example:10000",
        ]
        prepared = ("https://auth.openai.com/authorize", [])

        with patch(
            "core.cloakbrowser_registration._registration_proxy_candidates",
            return_value=candidates,
        ), patch(
            "core.cloakbrowser_registration._build_signup_authorization_context",
            side_effect=[RuntimeError("HTTP Error 403"), prepared],
        ) as build_context:
            selected, result = _prepare_registration_authorization("test@example.com", None)

        self.assertEqual(selected, candidates[1])
        self.assertEqual(result, prepared)
        self.assertEqual(build_context.call_count, 2)

    def test_registration_authorization_does_not_rotate_business_error(self):
        candidates = [
            "socks5h://user:pass@first.example:10000",
            "socks5h://user:pass@second.example:10000",
        ]

        with patch(
            "core.cloakbrowser_registration._registration_proxy_candidates",
            return_value=candidates,
        ), patch(
            "core.cloakbrowser_registration._build_signup_authorization_context",
            side_effect=RuntimeError("invalid authorize response"),
        ) as build_context:
            with self.assertRaisesRegex(RuntimeError, "invalid authorize response"):
                _prepare_registration_authorization("test@example.com", None)

        build_context.assert_called_once_with("test@example.com", candidates[0])

    def test_protocol_cookies_are_converted_for_cloak_context(self):
        item = SimpleNamespace(
            name="session-cookie",
            value="opaque",
            domain=".chatgpt.com",
            path="/",
            secure=True,
            expires=2_000_000_000,
        )
        session = SimpleNamespace(session=SimpleNamespace(cookies=SimpleNamespace(jar=[item])))

        self.assertEqual(
            _playwright_cookies_from_session(session),
            [{
                "name": "session-cookie",
                "value": "opaque",
                "domain": ".chatgpt.com",
                "path": "/",
                "secure": True,
                "expires": 2_000_000_000.0,
            }],
        )

    def test_authorization_context_retries_transient_tls_error_with_new_session(self):
        class SSLError(Exception):
            pass

        sessions = [
            SimpleNamespace(session=SimpleNamespace(close=lambda: None)),
            SimpleNamespace(session=SimpleNamespace(close=lambda: None)),
        ]
        driver = SimpleNamespace(
            context=SimpleNamespace(add_cookies=lambda _cookies: None),
            get=lambda _url: None,
        )
        cookie = SimpleNamespace(
            name="session-cookie",
            value="opaque",
            domain=".chatgpt.com",
            path="/",
            secure=True,
            expires=None,
        )
        sessions[1].session.cookies = SimpleNamespace(jar=[cookie])

        with patch(
            "core.cloakbrowser_registration.BrowserSession", side_effect=sessions
        ) as session_factory, patch(
            "core.cloakbrowser_registration.get_providers",
            side_effect=[SSLError("curl: (35) TLS connect error"), {"openai": {}}],
        ) as providers, patch(
            "core.cloakbrowser_registration.get_csrf_token", return_value="csrf"
        ), patch(
            "core.cloakbrowser_registration.signin_openai", return_value="https://auth.openai.com/authorize"
        ), patch("core.cloakbrowser_registration.time.sleep") as sleep:
            _open_signup_authorization(driver, "test@example.com", "socks5://proxy")

        self.assertEqual(session_factory.call_count, 2)
        self.assertEqual(providers.call_count, 2)
        sleep.assert_called_once_with(1.0)

    def test_authorization_context_does_not_retry_business_error(self):
        session = SimpleNamespace(session=SimpleNamespace(close=lambda: None))
        driver = SimpleNamespace(context=SimpleNamespace(add_cookies=lambda _cookies: None))

        with patch(
            "core.cloakbrowser_registration.BrowserSession", return_value=session
        ) as session_factory, patch(
            "core.cloakbrowser_registration.get_providers",
            side_effect=RuntimeError("HTTP 403 business rejection"),
        ), patch("core.cloakbrowser_registration.time.sleep") as sleep:
            with self.assertRaisesRegex(RuntimeError, "business rejection"):
                _open_signup_authorization(driver, "test@example.com", "socks5://proxy")

        session_factory.assert_called_once()
        sleep.assert_not_called()

    def test_unrelated_page_alert_is_not_an_otp_error(self):
        state = {
            "inputs": [{"ariaInvalid": "false"}],
            "errors": ["Try our new voice experience"],
        }

        self.assertFalse(_has_explicit_otp_error(state))

    def test_invalid_or_expired_code_is_an_explicit_otp_error(self):
        self.assertTrue(_has_explicit_otp_error({"inputs": [{"ariaInvalid": "true"}]}))
        self.assertTrue(_has_explicit_otp_error({"errors": ["This code has expired"]}))

    def test_cloak_email_submit_prefers_browser_nextauth_without_logging_url(self):
        class CloakSeleniumDriver:
            pass

        nextauth_result = {
            "ok": True,
            "stage": "redirect",
            "url": "https://auth.openai.com/authorize?sensitive=query",
        }
        with patch(
            "core.roxy_registration._submit_email_via_browser_nextauth",
            return_value=nextauth_result,
        ) as nextauth, patch(
            "core.roxy_registration._prefer_password_registration", return_value=False
        ), patch(
            "core.roxy_registration._stabilize_email_input_before_submit"
        ) as stable_submit, patch("core.roxy_registration.time.sleep"), self.assertLogs(
            "core.roxy_registration", level="INFO"
        ) as logs:
            _submit_email_step(CloakSeleniumDriver(), "test@example.com")

        nextauth.assert_called_once()
        stable_submit.assert_not_called()
        rendered = "\n".join(logs.output)
        self.assertIn("NextAuth", rendered)
        self.assertNotIn("sensitive=query", rendered)

    def test_cloak_password_registration_uses_page_form_not_nextauth(self):
        class CloakSeleniumDriver:
            pass

        with patch(
            "core.roxy_registration._prefer_password_registration", return_value=True
        ), patch(
            "core.roxy_registration._submit_email_via_browser_nextauth"
        ) as nextauth, patch(
            "core.roxy_registration._stabilize_email_input_before_submit",
            return_value={"ok": True, "value": "test@example.com"},
        ), patch(
            "core.roxy_registration._submit_email_form_stable",
            return_value={"ok": True, "reason": "stable"},
        ), patch(
            "core.roxy_registration._assert_not_external_idp"
        ), patch("core.roxy_registration.time.sleep"):
            _submit_email_step(CloakSeleniumDriver(), "test@example.com")

        nextauth.assert_not_called()

    def test_auth_error_is_returned_without_midflight_resubmit(self):
        class CloakSeleniumDriver:
            current_url = "https://chatgpt.com/auth/error?error=undefined"

        with patch("core.roxy_registration._has_access_token", return_value=False), patch(
            "core.roxy_registration._is_login_password_page", return_value=False
        ), patch("core.roxy_registration._is_email_verification_page", return_value=False), patch(
            "core.roxy_registration._is_signup_password_page", return_value=False
        ), patch(
            "core.roxy_registration._email_input_value_state",
            return_value={"url": "https://chatgpt.com/auth/error?error=undefined", "inputs": []},
        ), patch("core.roxy_registration._recover_email_submit_if_stuck") as recover:
            state = _wait_email_submit_next_state(CloakSeleniumDriver(), "test@example.com", timeout=1)

        self.assertEqual(state, "auth_error")
        recover.assert_not_called()

    def test_password_registration_does_not_click_passwordless_option(self):
        class CloakSeleniumDriver:
            current_url = "https://auth.openai.com/log-in/password"

        with patch("core.roxy_registration._is_email_verification_page", return_value=False), patch(
            "core.roxy_registration._has_access_token", return_value=False
        ), patch(
            "core.roxy_registration._password_page_state", return_value={"url": CloakSeleniumDriver.current_url}
        ), patch(
            "core.roxy_registration._is_signup_password_page", return_value=False
        ), patch(
            "core.roxy_registration._is_login_password_page", return_value=True
        ), patch(
            "core.roxy_registration._prefer_password_registration", return_value=True
        ), patch(
            "core.roxy_registration._click_passwordless_signup_if_present"
        ) as passwordless:
            result = _fill_password_page_if_present(CloakSeleniumDriver(), "test@example.com", timeout=1)

        self.assertIsNone(result)
        passwordless.assert_not_called()

    def test_password_registration_opens_password_page_before_otp(self):
        driver = object()
        with patch("core.roxy_registration._type_email_address"), patch(
            "core.roxy_registration._email_input_value_state",
            return_value={"inputs": [{"value": "test@example.com"}]},
        ), patch("core.roxy_registration._submit_email_step"), patch(
            "core.roxy_registration._wait_email_submit_next_state", return_value="otp"
        ), patch(
            "core.roxy_registration._prefer_password_registration", return_value=True
        ), patch(
            "core.roxy_registration._open_signup_password_from_verification", return_value="password"
        ) as open_password, patch("core.roxy_registration.human_delay"):
            result = _submit_email_and_wait_next(driver, "test@example.com", attempts=1)

        self.assertEqual(result, "password")
        open_password.assert_called_once_with(driver, timeout=20)

    def test_login_password_transition_is_returned_for_checkpoint_recovery(self):
        driver = object()
        with patch("core.roxy_registration._type_email_address"), patch(
            "core.roxy_registration._email_input_value_state",
            return_value={"inputs": [{"value": "test@example.com"}]},
        ), patch("core.roxy_registration._submit_email_step"), patch(
            "core.roxy_registration._wait_email_submit_next_state", return_value="login_password"
        ), patch("core.roxy_registration.human_delay"):
            result = _submit_email_and_wait_next(driver, "test@example.com", attempts=1)

        self.assertEqual(result, "login_password")

    def test_password_registration_target_click_waits_for_create_account_password(self):
        class Driver:
            def execute_script(self, _script):
                return {"ok": True, "clicked": True, "text": "Continue with password"}

        driver = Driver()
        with patch("core.roxy_registration._is_signup_password_page", side_effect=[False, True]), patch(
            "core.roxy_registration._is_login_password_page", return_value=False
        ), patch("core.roxy_registration._is_email_verification_page", return_value=True), patch(
            "core.roxy_registration.time.sleep"
        ):
            result = _open_signup_password_from_verification(driver, timeout=1)

        self.assertEqual(result, "password")

    def test_checkpoint_accepts_login_password_target_before_spa_navigation(self):
        class Driver:
            def execute_script(self, _script):
                return {
                    "ok": True,
                    "clicked": True,
                    "href": "/log-in/password",
                    "text": "Continue with password",
                }

        with patch("core.roxy_registration._is_signup_password_page", return_value=False), patch(
            "core.roxy_registration._is_login_password_page", return_value=False
        ), patch("core.roxy_registration._is_email_verification_page", return_value=True):
            result = _open_signup_password_from_verification(Driver(), timeout=1, allow_login_password=True)

        self.assertEqual(result, "login_password")

    def test_missing_password_registration_target_marks_email_registered(self):
        class Driver:
            def execute_script(self, _script):
                return {"ok": False, "reason": "missing_password_registration_target", "candidates": []}

        with patch("core.roxy_registration._is_signup_password_page", return_value=False), patch(
            "core.roxy_registration._is_login_password_page", return_value=False
        ), patch("core.roxy_registration._is_email_verification_page", return_value=True), patch(
            "core.roxy_registration.time.time", side_effect=[0, 0, 2]
        ), patch("core.roxy_registration.time.sleep"):
            with self.assertRaisesRegex(RuntimeError, "该邮箱已被注册"):
                _open_signup_password_from_verification(Driver(), timeout=1)

    def test_cloak_password_page_uses_native_element_wrappers(self):
        password_input = object()
        submit_button = object()

        class CloakSeleniumDriver:
            current_url = "https://auth.openai.com/create-account/password"

            def find_elements(self, _by, selector):
                if selector.startswith("input"):
                    return [password_input]
                return [submit_button]

        driver = CloakSeleniumDriver()
        with patch("core.roxy_registration._is_email_verification_page", side_effect=[False, True]), patch(
            "core.roxy_registration._has_access_token", return_value=False
        ), patch("core.roxy_registration._password_page_state", return_value={"url": driver.current_url}), patch(
            "core.roxy_registration._is_signup_password_page", return_value=True
        ), patch("core.roxy_registration._is_login_password_page", return_value=False), patch(
            "core.roxy_registration._prefer_password_registration", return_value=True
        ), patch("core.roxy_registration._visible", return_value=True), patch(
            "core.roxy_registration._registration_password", return_value="real-generated-password"
        ), patch("core.roxy_registration._human_type_text") as type_password, patch(
            "core.roxy_registration._human_click"
        ) as click_submit, patch("core.roxy_registration.human_delay"), patch(
            "core.roxy_registration.time.sleep"
        ):
            result = _fill_password_page_if_present(driver, "test@example.com", timeout=1)

        self.assertEqual(result, "real-generated-password")
        type_password.assert_called_once_with(driver, password_input, "real-generated-password", clear=True)
        click_submit.assert_called_once_with(driver, submit_button, label="password_submit")

    def test_email_verified_page_is_not_treated_as_otp_input_page(self):
        class Driver:
            current_url = "https://auth.openai.com/email-verification"

        snapshot = {
            "url": Driver.current_url,
            "title": "メールが確認されました - OpenAI",
            "text": "お使いのメールアドレス test@example.com はすでに確認済みです。",
            "inputs": [],
        }

        self.assertEqual(_email_verification_state(Driver(), snapshot), "verified")

    def test_resend_returns_verified_when_confirmation_page_has_no_button(self):
        class Driver:
            current_url = "https://auth.openai.com/email-verification"

        with patch("core.roxy_registration._is_email_verified_page", return_value=True):
            result = _click_resend_email_otp(Driver(), timeout=1)

        self.assertEqual(result["reason"], "already_verified")

    def test_type_otp_skips_when_email_is_already_verified(self):
        class Driver:
            pass

        with patch("core.roxy_registration._is_email_verified_page", return_value=True), patch(
            "core.roxy_registration._has_access_token", return_value=False
        ):
            self.assertFalse(_type_otp(Driver(), "123456", timeout=1))


if __name__ == "__main__":
    unittest.main()
