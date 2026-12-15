import logging
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import Mock, patch


PROXY = "http://proxy-user:proxy-password@host.example:3010"


def _fake_cloak_module(captured_options):
    page = Mock()
    context = Mock()
    context.new_page.return_value = page
    browser = Mock()
    browser.new_context.return_value = context

    def launch(**options):
        captured_options.append(dict(options))
        return browser

    return types.SimpleNamespace(
        launch=launch,
        launch_persistent_context=Mock(),
    )


class CloakProxySecurityTests(unittest.TestCase):
    def _build_driver(self, captured_options):
        from core import cloakbrowser_driver

        fake_module = _fake_cloak_module(captured_options)
        return patch.dict(sys.modules, {"cloakbrowser": fake_module}), patch.multiple(
            cloakbrowser_driver._cfg,
            CLOAK_USE_PROXY=True,
            CLOAK_USER_DATA_DIR="",
            CLOAK_EXTRA_ARGS=[],
            CLOAK_FINGERPRINT_SEED="",
            CLOAK_LICENSE_KEY="",
        ), patch.object(
            cloakbrowser_driver,
            "_build_cloak_locale_options",
            return_value={},
        )

    def test_cloak_launch_uses_assigned_proxy_without_logging_credentials(self):
        from core import cloakbrowser_driver

        captured_options = []
        module_patch, config_patch, locale_patch = self._build_driver(captured_options)
        with module_patch, config_patch, locale_patch, self.assertLogs(level="INFO") as captured:
            driver, _opened = cloakbrowser_driver.build_cloak_driver(proxy=PROXY)
            driver.quit()

        self.assertEqual(captured_options[0]["proxy"], PROXY)
        rendered = "\n".join(captured.output)
        self.assertNotIn("proxy-user", rendered)
        self.assertNotIn("proxy-password", rendered)
        self.assertIn("host.example:3010", rendered)

    def test_per_account_retry_log_does_not_contain_proxy_credentials(self):
        from core import cloakbrowser_driver, codex_oauth, codex_retry_service

        captured_options = []
        module_patch, config_patch, locale_patch = self._build_driver(captured_options)

        def run_oauth(*_args, **_kwargs):
            driver, _opened = cloakbrowser_driver.build_cloak_driver(proxy=PROXY)
            driver.quit()
            return {"ok": True, "status": "success", "message": "ok"}

        with tempfile.TemporaryDirectory() as tmpdir:
            target = Path(tmpdir) / "retry.log"
            with module_patch, config_patch, locale_patch, patch.object(
                codex_oauth, "run_codex_oauth", side_effect=run_oauth
            ), patch("config.reload_all"), patch.object(
                codex_retry_service.db, "update_account_codex_status"
            ), self.assertLogs(level="INFO"):
                self.assertTrue(codex_retry_service.reserve("safe@example.com"))
                result = codex_retry_service.run_worker(
                    "safe@example.com",
                    target_log_path=target,
                    proxy=PROXY,
                    imported_account_id=1,
                    driver_override="cloak",
                    auth_source_override="local",
                )

            self.assertTrue(result["ok"])
            rendered = target.read_text(encoding="utf-8")

        self.assertNotIn("proxy-user", rendered)
        self.assertNotIn("proxy-password", rendered)
        self.assertIn("host.example:3010", rendered)

    def test_explicit_ephemeral_override_ignores_shared_persistent_profile(self):
        from core import cloakbrowser_driver

        captured_options = []
        fake_module = _fake_cloak_module(captured_options)
        with patch.dict(sys.modules, {"cloakbrowser": fake_module}), patch.multiple(
            cloakbrowser_driver._cfg,
            CLOAK_USE_PROXY=True,
            CLOAK_USER_DATA_DIR="/shared/profile",
            CLOAK_EXTRA_ARGS=[],
            CLOAK_FINGERPRINT_SEED="",
            CLOAK_LICENSE_KEY="",
        ), patch.object(
            cloakbrowser_driver, "_build_cloak_locale_options", return_value={}
        ):
            driver, _opened = cloakbrowser_driver.build_cloak_driver(
                proxy=PROXY,
                user_data_dir_override="",
            )
            driver.quit()

        self.assertEqual(captured_options[0]["proxy"], PROXY)
        fake_module.launch_persistent_context.assert_not_called()


if __name__ == "__main__":
    unittest.main()
