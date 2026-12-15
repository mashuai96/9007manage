import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core import db
from core.registration_progress import classify_failure
from webui.app import _compact_job_for_list, _job_status_counts, create_app


class RegistrationReliabilityTests(unittest.TestCase):
    def test_only_registered_email_failures_disable_pool_address(self):
        from core import registration_service

        self.assertTrue(registration_service._should_disable_failed_registration_email(
            "邮箱验证页未显示“使用密码继续”，该邮箱已被注册"
        ))
        self.assertTrue(registration_service._should_disable_failed_registration_email(
            "邮箱提交后进入登录密码页，按已注册邮箱处理"
        ))
        self.assertTrue(registration_service._should_disable_failed_registration_email(
            "已点击使用密码继续，但未进入 create-account/password"
        ))
        self.assertTrue(registration_service._should_disable_failed_registration_email(
            "New email reached the login password page; the email may already be registered"
        ))
        self.assertFalse(registration_service._should_disable_failed_registration_email(
            "等待 /api/auth/session accessToken 超时"
        ))
        self.assertFalse(registration_service._should_disable_failed_registration_email(
            "HTTP Error 403: Cloudflare challenge timeout"
        ))
        self.assertFalse(registration_service._should_disable_failed_registration_email(
            "OpenAI 密码/TOTP 登录超时，state={'url': 'https://auth.openai.com/log-in/password'}"
        ))
        self.assertFalse(registration_service._should_disable_failed_registration_email(
            "页面转场超时 url=/log-in/password"
        ))

    def test_failed_job_uses_forced_email_restore(self):
        from core import registration_service

        with patch(
            "core.email_provider.restore_email_after_registration_failure",
            return_value=True,
        ) as restore:
            registration_service._restore_failed_job_email("retry@example.com", "proxy timeout")

        restore.assert_called_once()
        self.assertEqual(restore.call_args.args[0], "retry@example.com")
        self.assertIn("proxy timeout", restore.call_args.kwargs["note"])

    def test_generic_email_restore_rejects_partial_account_and_preserves_disabled(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            patches = [
                patch.object(db, "_GENERIC_API_EMAIL_JSON", root / "generic.json"),
                patch.object(db, "_ACCOUNTS_JSON", root / "accounts.json"),
                patch.object(db, "_LEGACY_ACCOUNTS_JSON", root / "legacy.json"),
                patch.object(db, "_ACCOUNTS_TXT", root / "accounts.txt"),
                patch.object(db, "_TOKENS_TXT", root / "tokens.txt"),
                patch.object(db, "_CREDENTIAL_JOURNAL", root / "journal.jsonl"),
                patch.object(db, "_render_static_viewer"),
            ]
            for item in patches:
                item.start()
            self.addCleanup(lambda: [item.stop() for item in reversed(patches)])

            db.import_generic_api_emails([{
                "email": "partial@example.com",
                "code_url": "https://mail.example/code",
            }])
            db.claim_next_generic_api_email(lease_job_id=9)
            db.save_credential_checkpoint(
                "partial@example.com", openai_password="saved-password", event="password_filled"
            )

            from core.email_provider import restore_email_after_registration_failure

            self.assertFalse(restore_email_after_registration_failure(
                "partial@example.com", note="network failed"
            ))
            consumed = db.get_generic_api_email_by_email("partial@example.com")
            self.assertEqual(consumed["status"], "used")
            self.assertEqual(consumed.get("lease_job_id"), 9)

            db.release_generic_api_email("partial@example.com", status="disabled")
            self.assertFalse(restore_email_after_registration_failure(
                "partial@example.com"
            ))
            disabled = db.get_generic_api_email_by_email("partial@example.com")
            self.assertEqual(disabled["status"], "disabled")

    def test_generic_email_without_credentials_is_restored(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            with patch.object(db, "_GENERIC_API_EMAIL_JSON", root / "generic.json"), patch.object(
                db, "_ACCOUNTS_JSON", root / "accounts.json"
            ), patch.object(db, "_LEGACY_ACCOUNTS_JSON", root / "legacy.json"):
                db.import_generic_api_emails([{
                    "email": "fresh@example.com",
                    "code_url": "https://mail.example/code",
                }])
                db.claim_next_generic_api_email(lease_job_id=10)

                self.assertTrue(db.release_unconsumed_generic_api_email(
                    "fresh@example.com", lease_job_id=10, note="proxy failed"
                ))
                restored = db.get_generic_api_email_by_email("fresh@example.com")
                self.assertEqual(restored["status"], "available")
                self.assertIsNone(restored.get("lease_job_id"))

    def test_partial_password_and_at_checkpoint_retries_only_totp(self):
        from core import registration_service

        partial = {
            "id": 24,
            "email": "partial@example.com",
            "openai_password": "password",
            "access_token": "access-token",
            "totp_secret": "",
            "registration_status": "partial",
        }
        job = {"id": 9, "status": "failed", "email": partial["email"]}
        with (
            patch.object(db, "get_successful_retry_for_job", return_value=None),
            patch.object(registration_service, "_account_for_job", return_value=partial),
        ):
            result = registration_service.get_retry_info(job)

        self.assertTrue(result["retryable"])
        self.assertEqual(result["retry_action"], "totp")
        self.assertEqual(result["display_status"], "partial_success")

    def test_partial_password_only_checkpoint_resumes_same_registration(self):
        from core import registration_service

        partial = {
            "id": 25,
            "email": "partial-password@example.com",
            "openai_password": "saved-password",
            "access_token": "",
            "totp_secret": "",
            "registration_status": "partial",
        }
        job = {"id": 10, "status": "failed", "email": partial["email"]}
        with (
            patch.object(db, "get_successful_retry_for_job", return_value=None),
            patch.object(registration_service, "_account_for_job", return_value=partial),
        ):
            result = registration_service.get_retry_info(job)

        self.assertTrue(result["retryable"])
        self.assertEqual(result["retry_action"], "registration_resume")
        self.assertEqual(result["display_status"], "partial_success")

    def test_partial_saved_totp_checkpoint_uses_totp_confirmation(self):
        from core import registration_service

        partial = {
            "id": 26,
            "email": "partial-totp@example.com",
            "openai_password": "saved-password",
            "access_token": "access-token",
            "totp_secret": "BASE32SECRET",
            "registration_status": "partial",
        }
        job = {"id": 11, "status": "stopped", "email": partial["email"]}
        with (
            patch.object(db, "get_successful_retry_for_job", return_value=None),
            patch.object(registration_service, "_account_for_job", return_value=partial),
        ):
            result = registration_service.get_retry_info(job)

        self.assertTrue(result["retryable"])
        self.assertEqual(result["retry_action"], "totp")

    def test_credential_checkpoints_preserve_partial_results_and_export_only_complete(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            patches = [
                patch.object(db, "_ACCOUNTS_JSON", root / "accounts.json"),
                patch.object(db, "_LEGACY_ACCOUNTS_JSON", root / "legacy.json"),
                patch.object(db, "_ACCOUNTS_TXT", root / "accounts.txt"),
                patch.object(db, "_TOKENS_TXT", root / "tokens.txt"),
                patch.object(db, "_CREDENTIAL_JOURNAL", root / "journal.jsonl"),
                patch.object(db, "_render_static_viewer"),
            ]
            for item in patches:
                item.start()
            self.addCleanup(lambda: [item.stop() for item in reversed(patches)])

            row_id = db.save_credential_checkpoint(
                "user@example.com", openai_password="password", event="password_filled"
            )
            partial = db.get_account(row_id)
            self.assertEqual(partial["registration_status"], "partial")
            self.assertEqual((root / "accounts.txt").read_text(encoding="utf-8"), "")
            self.assertEqual((root / "tokens.txt").read_text(encoding="utf-8"), "")

            db.save_credential_checkpoint(
                "user@example.com", access_token="access-token", event="access_token_received"
            )
            db.save_credential_checkpoint(
                "user@example.com",
                totp_secret="BASE32SECRET",
                totp_enrollment_id="enrollment-1",
                event="totp_secret_received",
            )
            pending_activation = db.get_account(row_id)
            self.assertEqual(pending_activation["registration_status"], "partial")
            self.assertEqual(pending_activation["totp_enrollment_id"], "enrollment-1")
            self.assertEqual((root / "tokens.txt").read_text(encoding="utf-8"), "")
            db.save_credential_checkpoint(
                "user@example.com", totp_secret="BASE32SECRET", event="totp_activated"
            )
            complete = db.get_account(row_id)
            self.assertEqual(complete["registration_status"], "complete")
            self.assertEqual(complete["openai_password"], "password")
            self.assertEqual(complete["access_token"], "access-token")
            self.assertEqual(complete["totp_secret"], "BASE32SECRET")
            self.assertIn("user@example.com", (root / "accounts.txt").read_text(encoding="utf-8"))
            self.assertEqual((root / "tokens.txt").read_text(encoding="utf-8").strip(), "access-token")
            journal = [json.loads(line) for line in (root / "journal.jsonl").read_text(encoding="utf-8").splitlines()]
            self.assertEqual([item["event"] for item in journal], [
                "password_filled", "access_token_received", "totp_secret_received", "totp_activated",
            ])
            latest = db.get_latest_credential_checkpoint("USER@example.com")
            self.assertEqual(latest["event"], "totp_activated")
            self.assertEqual(latest["openai_password"], "password")
            self.assertEqual(latest["totp_secret"], "BASE32SECRET")

    def test_failure_classification_separates_terminal_and_environment_errors(self):
        terminal = classify_failure("邮箱验证页未显示使用密码继续，该邮箱已被注册")
        network = classify_failure("HTTP Error 403: Cloudflare challenge timeout")

        self.assertEqual(terminal["retry_class"], "terminal")
        self.assertFalse(terminal["retryable"])
        self.assertEqual(network["failure_kind"], "proxy_network")
        self.assertTrue(network["retryable"])

    def test_job_api_and_workbench_expose_structured_progress(self):
        row = _compact_job_for_list({
            "id": 7,
            "status": "running",
            "current_stage": "otp",
            "stage_index": 4,
            "stage_label": "验证码",
            "stage_message": "等待新的邮箱验证码",
            "proxy_label": "socks5h://***@proxy:10000",
            "profile_id": "cloakbrowser",
        })
        self.assertEqual(row["current_stage"], "otp")
        self.assertEqual(row["stage_index"], 4)
        self.assertEqual(_job_status_counts([row])["active"], 1)

        html = create_app(auth_code="test-auth").test_client().get(
            "/", headers={"X-Auth-Code": "test-auth"}
        ).get_data(as_text=True)
        self.assertIn('id="jobStatRunningV2"', html)
        self.assertIn("JOB_FLOW_STAGES", html)
        self.assertIn('class="col-flow">流程</th>', html)
        self.assertIn("代理 / Profile", html)


if __name__ == "__main__":
    unittest.main()
