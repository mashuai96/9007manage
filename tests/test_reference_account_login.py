import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from core import reference_account_login as login
from core.openai_auth import AccountUnusableError


class ReferenceAccountLoginTests(unittest.TestCase):
    def setUp(self):
        self.worker = Mock(returncode=0)
        self.worker.poll.return_value = 0
        self.reply = {"ok": True, "session": {"accessToken": "private-token",
                     "user": {"email": "user@example.com"}, "account": {"planType": "free"}}}
        for target, value in (("reference_root", Path("/reference")), ("shutil.which", "/usr/bin/node")):
            patcher = patch(f"core.reference_account_login.{target}", return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch("core.reference_account_login.subprocess.Popen", return_value=self.worker)
        self.spawn = patcher.start()
        self.addCleanup(patcher.stop)

    def run_login(self):
        self.worker.communicate.return_value = (json.dumps(self.reply), None)
        return login.login_with_reference_flow("http://127.0.0.1:41000", "user@example.com",
                                              "private-password", "JBSWY3DPEHPK3PXP")

    def test_credentials_only_travel_in_stdin_and_route_is_preserved(self):
        with patch.dict(os.environ, {"APP_PROXY": "http://wrong.invalid", "HTTPS_PROXY": "http://wrong.invalid",
                                    "PROXY_CHAIN_URL": "http://wrong.invalid",
                                    "ACCOUNT_LOGIN_CHROMIUM": "/fixture/chrome"}):
            session, proxy = self.run_login()
        self.assertEqual(session["accessToken"], "private-token")
        self.assertEqual(proxy, "http://127.0.0.1:41000")
        args, kwargs = self.spawn.call_args
        self.assertNotIn("private-password", repr(args))
        self.assertNotIn("JBSWY3DPEHPK3PXP", repr(args))
        self.assertNotIn("APP_PROXY", kwargs["env"])
        self.assertNotIn("HTTPS_PROXY", kwargs["env"])
        self.assertNotIn("PROXY_CHAIN_URL", kwargs["env"])
        self.assertEqual(kwargs["env"]["PYTHON"], sys.executable)
        self.assertEqual(kwargs["env"]["PYTHON_PATH"], sys.executable)
        self.assertEqual(kwargs["env"]["PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"], "/fixture/chrome")
        self.assertEqual(kwargs["stderr"], subprocess.DEVNULL)
        payload = json.loads(self.worker.communicate.call_args.args[0])
        self.assertEqual(payload["password"], "private-password")
        self.assertEqual(payload["proxy_url"], proxy)
        self.assertNotIn("reset_2fa", payload)
        self.assertNotIn("logout_all", payload)

    def test_missing_or_wrong_session_identity_is_rejected(self):
        for email in (None, "other@example.com"):
            self.reply["session"]["user"]["email"] = email
            with self.assertRaisesRegex(RuntimeError, "TOKEN_IDENTITY"):
                self.run_login()

    def test_missing_token_and_failed_exit_are_not_success(self):
        self.worker.returncode = 1
        with self.assertRaisesRegex(RuntimeError, "LOGIN_WORKER_FAILED"):
            self.run_login()
        self.worker.returncode = 0
        self.reply["session"]["accessToken"] = ""
        with self.assertRaisesRegex(RuntimeError, "LOGIN_WORKER_FAILED"):
            self.run_login()

    def test_only_explicit_account_codes_mark_deactivated(self):
        for code in ("account_deactivated", "account_deleted", "account_banned"):
            self.reply = {"ok": False, "code": code}
            with self.assertRaises(AccountUnusableError) as error:
                self.run_login()
            self.assertEqual(error.exception.error_code, code)
        self.reply = {"ok": False, "code": "UPSTREAM_FORBIDDEN",
                      "diagnostic": {"http_status": 403, "stage": "web_login", "message": "private-token"}}
        with self.assertRaisesRegex(RuntimeError, "UPSTREAM_FORBIDDEN stage=web_login HTTP 403") as error:
            self.run_login()
        self.assertNotIn("private-token", str(error.exception))

    def test_malformed_failure_and_output_never_echo_credentials(self):
        self.reply = {"ok": False, "code": "private-password", "diagnostic": {"stage": "private-password"}}
        with self.assertRaisesRegex(RuntimeError, "^UPSTREAM_FAILED$"):
            self.run_login()
        self.worker.communicate.return_value = ("private-password", None)
        with self.assertRaisesRegex(RuntimeError, "^LOGIN_WORKER_FAILED: no valid login result$"):
            login.login_with_reference_flow(None, "user@example.com", "private-password", "secret")

    def test_mfa_diagnostics_only_log_allowlisted_values(self):
        self.reply = {"ok": False, "code": "MFA_UNCONFIRMED", "diagnostic": {"mfa": {
            "http_status": 200, "has_error": False, "has_continue": False, "nested_continue": True,
            "query_mentions_mfa": "private-password", "is_mfa": False, "page": "private-token",
            "path": "/authorize/resume?state=private-cookie", "raw": "private-totp",
        }}}
        with self.assertLogs(login.logger, level="WARNING") as logs:
            with self.assertRaisesRegex(RuntimeError, "^MFA_UNCONFIRMED$"):
                self.run_login()
        self.assertNotIn("private-", repr(logs.output))
        self.assertIn('"http_status": 200', logs.output[0])
        self.assertIn('"nested_continue": true', logs.output[0])

    def test_stage_diagnostics_do_not_log_arbitrary_worker_fields(self):
        self.reply = {"ok": False, "code": "EMAIL_VERIFICATION_REQUIRED", "diagnostic": {"steps": [
            {"stage": "password_alternative", "state": "skipped", "secret": "private-token"},
            {"stage": "private-password", "state": "failed"},
            {"stage": "password", "state": "private-cookie"},
            {"stage": [], "state": "failed"},
        ]}}
        with self.assertLogs(login.logger, level="WARNING") as logs:
            with self.assertRaisesRegex(RuntimeError, "EMAIL_VERIFICATION_REQUIRED"):
                self.run_login()
        self.assertIn("password_alternative:skipped", logs.output[0])
        self.assertNotIn("private-", repr(logs.output))

    def test_timeout_requests_cleanup_and_waits_for_exit(self):
        self.worker.poll.return_value = None
        self.worker.communicate.side_effect = [subprocess.TimeoutExpired("node", 260), ("", None)]
        with self.assertRaisesRegex(RuntimeError, "LOGIN_TIMEOUT"):
            self.run_login()
        self.worker.terminate.assert_called_once_with()
        self.assertEqual(self.worker.communicate.call_count, 2)

    def test_missing_node_fails_before_spawning(self):
        with patch("core.reference_account_login.shutil.which", return_value=None):
            with self.assertRaisesRegex(RuntimeError, "LOGIN_NODE_MISSING"):
                self.run_login()
        self.spawn.assert_not_called()


class ReferenceRootTests(unittest.TestCase):
    def test_both_directories_are_required(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"ACCOUNT_LOGIN_REFERENCE_ROOT": directory}):
            root = Path(directory)
            (root / "account-login-worker").mkdir()
            (root / "account-login-worker/flow.mjs").touch()
            with self.assertRaisesRegex(RuntimeError, "LOGIN_REFERENCE_MISSING"):
                login.reference_root()

    @unittest.skipIf(os.name == "nt", "WSL path translation")
    def test_windows_configuration_path_works_under_wsl(self):
        with patch.dict(os.environ, {"ACCOUNT_LOGIN_REFERENCE_ROOT": r"F:\code\AI\sub9007\wuli29008"}), patch.object(Path, "is_file", return_value=True):
            self.assertEqual(str(login.reference_root()), "/mnt/f/code/AI/sub9007/wuli29008")


if __name__ == "__main__":
    unittest.main()
