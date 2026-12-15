import io
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from core import roxy_registration


class RoxyWslDriverBridgeTests(unittest.TestCase):
    def test_reads_windows_host_gateway_from_wsl_route_table(self):
        route = (
            "Iface Destination Gateway Flags RefCnt Use Metric Mask MTU Window IRTT\n"
            "eth0 00000000 013019AC 0003 0 0 0 00000000 0 0 0\n"
        )
        with patch("builtins.open", return_value=io.StringIO(route)):
            self.assertEqual(roxy_registration._wsl_default_gateway(), "172.25.48.1")

    def test_detects_roxy_windows_driver_inside_wsl(self):
        with (
            patch.object(roxy_registration.platform, "system", return_value="Linux"),
            patch.object(roxy_registration.platform, "release", return_value="6.6.87-microsoft-standard-WSL2"),
            patch.object(roxy_registration.os.path, "isfile", return_value=True),
        ):
            self.assertTrue(roxy_registration._is_wsl_windows_driver("/mnt/c/Roxy/chromedriver.exe"))

    def test_mirrored_network_prefers_windows_localhost(self):
        with (
            patch.object(roxy_registration, "_wsl_networking_mode", return_value="mirrored"),
            patch.object(roxy_registration, "_wsl_default_gateway", return_value="192.168.5.220"),
            patch.object(roxy_registration, "_wsl_source_ip", return_value="192.168.5.43"),
        ):
            targets = roxy_registration._wsl_chromedriver_targets()

        self.assertEqual(targets, [("127.0.0.1", "127.0.0.1", "localhost")])

    def test_nat_network_keeps_gateway_fallback(self):
        with (
            patch.object(roxy_registration, "_wsl_networking_mode", return_value="nat"),
            patch.object(roxy_registration, "_wsl_default_gateway", return_value="172.25.48.1"),
            patch.object(roxy_registration, "_wsl_source_ip", return_value="172.25.55.118"),
        ):
            targets = roxy_registration._wsl_chromedriver_targets()

        self.assertEqual(targets[0], ("127.0.0.1", "127.0.0.1", "localhost"))
        self.assertEqual(targets[1], ("172.25.48.1", "172.25.55.118", "nat"))

    def test_quit_driver_also_stops_bridge_process(self):
        process = Mock()
        process.wait.return_value = 0
        driver = Mock(_roxy_chromedriver_process=process)

        roxy_registration._quit_driver(driver)

        driver.quit.assert_called_once_with()
        process.terminate.assert_called_once_with()
        process.wait.assert_called_once_with(timeout=5)

    def test_bridge_failure_includes_chromedriver_output(self):
        processes = []

        def failed_popen(*_args, **kwargs):
            kwargs["stdout"].write(b"ChromeDriver startup failed: bind failed\n")
            kwargs["stdout"].flush()
            process = Mock(returncode=1)
            process.poll.return_value = 1
            process.wait.return_value = 1
            processes.append(process)
            return process

        with (
            patch.object(roxy_registration, "_wsl_networking_mode", return_value="mirrored"),
            patch.object(roxy_registration, "_wsl_default_gateway", return_value="172.25.48.1"),
            patch.object(roxy_registration, "_wsl_source_ip", return_value="172.25.55.118"),
            patch.object(roxy_registration.subprocess, "Popen", side_effect=failed_popen) as popen,
            patch.object(roxy_registration.time, "sleep"),
        ):
            with self.assertRaisesRegex(RuntimeError, "bind failed"):
                roxy_registration._start_wsl_windows_chromedriver("/mnt/c/Roxy/chromedriver.exe")

        self.assertEqual(popen.call_count, 8)
        self.assertEqual(len(processes), 8)
        first_args = popen.call_args_list[0].args[0]
        self.assertTrue(any(arg.startswith("--port=4") for arg in first_args))
        self.assertIn("--allowed-ips=127.0.0.1", first_args)

    def test_build_driver_uses_remote_session_for_windows_driver_in_wsl(self):
        opened = SimpleNamespace(
            debugger_address="127.0.0.1:65525",
            webdriver_url=None,
            raw={"data": {"driver": "C:\\Roxy\\chromedriver.exe"}},
        )
        process = Mock()
        remote_driver = Mock()
        with (
            patch.object(roxy_registration, "_driver_path_for_runtime", return_value="/mnt/c/Roxy/chromedriver.exe"),
            patch.object(roxy_registration, "_is_wsl_windows_driver", return_value=True),
            patch.object(
                roxy_registration,
                "_start_wsl_windows_chromedriver",
                return_value=(process, "http://172.25.48.1:59515"),
            ),
            patch("selenium.webdriver.remote.webdriver.WebDriver", return_value=remote_driver) as remote,
            patch.object(roxy_registration, "_apply_browser_automation_mask"),
        ):
            result = roxy_registration._build_driver(opened)

        self.assertIs(result, remote_driver)
        self.assertIs(remote_driver._roxy_chromedriver_process, process)
        self.assertEqual(remote.call_args.kwargs["command_executor"], "http://172.25.48.1:59515")


class RoxyHomeLoginFallbackTests(unittest.TestCase):
    def test_stalled_home_login_opens_direct_auth_entry(self):
        clock = [100.0]
        direct_auth_opened = [False]
        driver = Mock()
        driver.execute_script.return_value = Mock()

        def fake_sleep(seconds):
            clock[0] += float(seconds)

        def fake_safe_get(_driver, url, **_kwargs):
            if url == "https://auth.openai.com/log-in":
                direct_auth_opened[0] = True

        def email_state(_driver):
            if direct_auth_opened[0]:
                return {"url": "https://auth.openai.com/log-in", "inputs": [{"type": "email"}]}
            return {"url": "https://chatgpt.com/", "inputs": [], "actions": [{"attrs": "login-button"}]}

        with (
            patch.object(roxy_registration.time, "time", side_effect=lambda: clock[0]),
            patch.object(roxy_registration.time, "sleep", side_effect=fake_sleep),
            patch.object(roxy_registration, "_safe_get", side_effect=fake_safe_get) as safe_get,
            patch.object(roxy_registration, "_maybe_accept"),
            patch.object(roxy_registration, "_switch_to_auth_window_if_any", return_value=False),
            patch.object(roxy_registration, "_has_access_token", return_value=False),
            patch.object(roxy_registration, "_is_login_password_page", return_value=False),
            patch.object(roxy_registration, "_is_signup_password_page", return_value=False),
            patch.object(roxy_registration, "_is_email_verification_page", return_value=False),
            patch.object(roxy_registration, "_email_entry_state", side_effect=email_state),
            patch.object(roxy_registration, "_is_cloudflare_wait_page", return_value=False),
            patch.object(roxy_registration, "_submit_email_via_browser_nextauth", return_value={"ok": False, "stage": "timeout"}),
            patch.object(roxy_registration, "_human_click"),
            patch.object(roxy_registration, "_submit_email_and_wait_next", return_value="otp") as submit,
            patch.object(roxy_registration.registration_progress, "report"),
        ):
            result = roxy_registration._open_roxy_home_login(driver, "user@example.com", timeout=90)

        self.assertEqual(result, "otp")
        self.assertTrue(any(call.args[1] == "https://auth.openai.com/log-in" for call in safe_get.call_args_list))
        submit.assert_called_once()


if __name__ == "__main__":
    unittest.main()
