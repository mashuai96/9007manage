import threading
import unittest
from unittest.mock import Mock, patch

from core import roxybrowser_client
from core.roxybrowser_client import RoxyBrowserClient


class RoxyClientRetryTests(unittest.TestCase):
    def setUp(self):
        roxybrowser_client._LAST_PROFILE_LAUNCH_AT = None

    def test_create_retries_explicit_503(self):
        failed = Mock(status_code=503, text="Request failed with status code 503")
        failed.json.return_value = {"code": 503, "msg": "Request failed with status code 503"}
        success = Mock(status_code=200, text='{"code":0,"data":{"dirId":"abc"}}')
        success.json.return_value = {"code": 0, "data": {"dirId": "abc"}}
        client = RoxyBrowserClient(api_base="http://127.0.0.1:50000", token="test")
        client.http.request = Mock(side_effect=[failed, success])

        with patch("core.roxybrowser_client.time.sleep"):
            result = client.request("POST", "/browser/create", json_body={})

        self.assertEqual(result["data"]["dirId"], "abc")
        self.assertEqual(client.http.request.call_count, 2)

    def test_proxy_preflight_skips_failed_candidates(self):
        pool = [
            "socks5h://user:pass@bad.example:10000",
            "socks5h://user:pass@good.example:10000",
        ]
        with patch("config.proxy.PROXY_POOL", pool), patch.object(
            roxybrowser_client._cfg, "ROXY_PROXY_PREFLIGHT_ENABLED", True, create=True
        ), patch.object(
            roxybrowser_client._cfg, "ROXY_PROXY_PREFLIGHT_MODE", "local", create=True
        ), patch.object(
            roxybrowser_client._cfg, "ROXY_PROXY_PREFLIGHT_MAX_ATTEMPTS", 2, create=True
        ), patch.object(
            roxybrowser_client.random, "shuffle", side_effect=lambda values: None
        ), patch(
            "core.proxy_leases.preflight_proxy", side_effect=[False, True]
        ) as preflight:
            selected = roxybrowser_client._pick_roxy_proxy()

        self.assertEqual(selected, pool[1])
        self.assertEqual(preflight.call_count, 2)

    def test_proxy_preflight_fails_before_profile_creation(self):
        pool = ["socks5h://user:pass@bad.example:10000"]
        client = RoxyBrowserClient(api_base="http://127.0.0.1:50000", token="test")
        with patch("config.proxy.PROXY_POOL", pool), patch.object(
            roxybrowser_client._cfg, "ROXY_CREATE_USE_PROXY_POOL", True
        ), patch.object(
            roxybrowser_client._cfg, "ROXY_PROXY_PREFLIGHT_ENABLED", True, create=True
        ), patch.object(
            roxybrowser_client._cfg, "ROXY_PROXY_PREFLIGHT_MODE", "local", create=True
        ), patch.object(
            roxybrowser_client._cfg, "ROXY_PROXY_PREFLIGHT_MAX_ATTEMPTS", 1, create=True
        ), patch(
            "core.proxy_leases.preflight_proxy", return_value=False
        ), patch.object(client, "request") as request:
            with self.assertRaisesRegex(RuntimeError, "no reachable candidate"):
                client.create_profile({"workspaceId": "1"})

        request.assert_not_called()

    def test_auto_preflight_defers_to_browser_inside_wsl(self):
        pool = ["http://user:pass@proxy.example:10000"]
        with patch("config.proxy.PROXY_POOL", pool), patch.object(
            roxybrowser_client._cfg, "ROXY_PROXY_PREFLIGHT_ENABLED", True, create=True
        ), patch.object(
            roxybrowser_client._cfg, "ROXY_PROXY_PREFLIGHT_MODE", "auto", create=True
        ), patch.object(
            roxybrowser_client, "_running_inside_wsl", return_value=True
        ), patch.object(
            roxybrowser_client, "_wsl_networking_mode", return_value="mirrored"
        ), patch("core.proxy_leases.preflight_proxy") as preflight:
            selected = roxybrowser_client._pick_roxy_proxy()

        self.assertEqual(selected, pool[0])
        preflight.assert_not_called()

    def test_auto_preflight_stays_local_outside_wsl(self):
        with patch.object(
            roxybrowser_client._cfg, "ROXY_PROXY_PREFLIGHT_MODE", "auto", create=True
        ), patch.object(
            roxybrowser_client, "_running_inside_wsl", return_value=False
        ):
            self.assertEqual(roxybrowser_client._roxy_proxy_preflight_mode(), "local")

    def test_enabled_proxy_pool_rejects_empty_valid_pool(self):
        client = RoxyBrowserClient(api_base="http://127.0.0.1:50000", token="test")
        with patch("config.proxy.PROXY_POOL", ["not-a-valid-proxy"]), patch.object(
            roxybrowser_client._cfg, "ROXY_CREATE_USE_PROXY_POOL", True
        ), patch.object(client, "request") as request:
            with self.assertRaisesRegex(RuntimeError, "no valid candidates"):
                client.create_profile({"workspaceId": "1"})

        request.assert_not_called()

    def test_explicit_proxy_is_written_to_profile_payload(self):
        proxy = "socks5h://user:pass@proxy.example:1080"
        client = RoxyBrowserClient(api_base="http://127.0.0.1:50000", token="test")
        client.request = Mock(return_value={"code": 0, "data": {"dirId": "abc"}})

        profile_id = client.create_profile({"workspaceId": "1"}, proxy_url=proxy)

        self.assertEqual(profile_id, "abc")
        payload = client.request.call_args.kwargs["json_body"]
        self.assertEqual(payload["proxyInfo"]["protocol"], "SOCKS5")
        self.assertEqual(payload["proxyInfo"]["host"], "proxy.example")
        self.assertEqual(payload["proxyInfo"]["port"], "1080")
        self.assertEqual(payload["proxyInfo"]["proxyUserName"], "user")
        self.assertEqual(payload["proxyInfo"]["proxyPassword"], "pass")
        self.assertEqual(client._created_profile_proxies["abc"], proxy)

    def test_create_does_not_retry_timeout(self):
        client = RoxyBrowserClient(api_base="http://127.0.0.1:50000", token="test")
        client.http.request = Mock(side_effect=TimeoutError("timed out"))

        with self.assertRaises(TimeoutError):
            client.request("POST", "/browser/create", json_body={})

        client.http.request.assert_called_once()

    def test_create_waits_one_minute_and_retries_window_quota_error(self):
        quota = Mock(status_code=200, text='{"code":1,"msg":"窗口额度不足"}')
        quota.json.return_value = {"code": 1, "msg": "窗口额度不足"}
        success = Mock(status_code=200, text='{"code":0,"data":{"dirId":"abc"}}')
        success.json.return_value = {"code": 0, "data": {"dirId": "abc"}}
        client = RoxyBrowserClient(api_base="http://127.0.0.1:50000", token="test")
        client.http.request = Mock(side_effect=[quota, success])

        with patch.object(roxybrowser_client._cfg, "ROXY_WINDOW_QUOTA_RETRY_DELAY", 60), patch(
            "core.roxybrowser_client.time.sleep"
        ) as sleep:
            result = client.request("POST", "/browser/create", json_body={})

        self.assertEqual(result["data"]["dirId"], "abc")
        self.assertEqual(client.http.request.call_count, 2)
        sleep.assert_called_once_with(60.0)

    def test_create_waits_one_minute_for_real_chinese_quota_message(self):
        quota = Mock(status_code=200, text='{"code":1,"msg":"窗口额度不足"}')
        quota.json.return_value = {"code": 1, "msg": "窗口额度不足"}
        success = Mock(status_code=200, text='{"code":0,"data":{"dirId":"abc"}}')
        success.json.return_value = {"code": 0, "data": {"dirId": "abc"}}
        client = RoxyBrowserClient(api_base="http://127.0.0.1:50000", token="test")
        client.http.request = Mock(side_effect=[quota, success])

        with patch.object(roxybrowser_client._cfg, "ROXY_WINDOW_QUOTA_RETRY_DELAY", 60), patch(
            "core.roxybrowser_client.time.sleep"
        ) as sleep:
            result = client.request("POST", "/browser/create", json_body={})

        self.assertEqual(result["data"]["dirId"], "abc")
        sleep.assert_called_once_with(60.0)

    def test_profile_launch_stagger_skips_first_and_delays_second(self):
        with patch.object(roxybrowser_client._cfg, "ROXY_LAUNCH_STAGGER_MIN_SECONDS", 5.0), patch.object(
            roxybrowser_client._cfg, "ROXY_LAUNCH_STAGGER_MAX_SECONDS", 10.0
        ), patch("core.roxybrowser_client.random.uniform", return_value=7.0), patch(
            "core.roxybrowser_client.time.monotonic", side_effect=[100.0, 100.0, 101.0, 108.0]
        ), patch("core.roxybrowser_client.time.sleep") as sleep:
            first_delay = roxybrowser_client._wait_for_profile_launch_slot()
            second_delay = roxybrowser_client._wait_for_profile_launch_slot()

        self.assertEqual(first_delay, 0.0)
        self.assertEqual(second_delay, 6.0)
        sleep.assert_called_once_with(6.0)

    def test_open_profile_serializes_only_profile_launch(self):
        active = 0
        peak = 0
        state_lock = threading.Lock()
        release_first = threading.Event()
        first_entered = threading.Event()

        def fake_open(profile_id=None):
            nonlocal active, peak
            with state_lock:
                active += 1
                peak = max(peak, active)
                is_first = not first_entered.is_set()
                first_entered.set()
            if is_first:
                release_first.wait(timeout=2)
            with state_lock:
                active -= 1
            return profile_id

        clients = [
            RoxyBrowserClient(api_base="http://127.0.0.1:50000", token="test"),
            RoxyBrowserClient(api_base="http://127.0.0.1:50000", token="test"),
        ]
        threads = []
        with patch.object(roxybrowser_client._cfg, "ROXY_LAUNCH_STAGGER_MIN_SECONDS", 0.0), patch.object(
            roxybrowser_client._cfg, "ROXY_LAUNCH_STAGGER_MAX_SECONDS", 0.0
        ):
            for index, client in enumerate(clients):
                client._open_profile_now = Mock(side_effect=fake_open)
                thread = threading.Thread(target=client.open_profile, args=(str(index),))
                thread.start()
                threads.append(thread)
            self.assertTrue(first_entered.wait(timeout=1))
            release_first.set()
            for thread in threads:
                thread.join(timeout=2)

        self.assertEqual(peak, 1)
        self.assertTrue(all(not thread.is_alive() for thread in threads))


if __name__ == "__main__":
    unittest.main()
