import unittest

from core.proxy_leases import (
    ProxyLeaseRegistry,
    mask_proxy,
    normalize_proxy_url,
    preflight_proxy,
)


class FakeResponse:
    status_code = 403


class FakeSession:
    def __init__(self):
        self.calls = []
        self.closed = False

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return FakeResponse()

    def close(self):
        self.closed = True


class ProxyLeaseTests(unittest.TestCase):
    def test_normalize_cliproxy_form(self):
        value = normalize_proxy_url("host.example:3010:user-name:password-value")
        self.assertEqual(value, "http://user-name:password-value@host.example:3010")

    def test_normalize_supported_url_form(self):
        value = normalize_proxy_url("socks5h://user:pass@host.example:1080")
        self.assertEqual(value, "socks5h://user:pass@host.example:1080")

    def test_invalid_proxy_is_rejected_without_echoing_credentials(self):
        with self.assertRaises(ValueError) as raised:
            normalize_proxy_url("host:not-a-port:private-user:private-password")
        self.assertNotIn("private-user", str(raised.exception))
        self.assertNotIn("private-password", str(raised.exception))

    def test_credentials_are_masked(self):
        self.assertEqual(
            mask_proxy("http://user:password@host.example:3010"),
            "http://***:***@host.example:3010",
        )

    def test_leases_are_exclusive_and_shortage_returns_none(self):
        registry = ProxyLeaseRegistry(lambda: [
            "host.example:3010:user-a:pass-a",
            "host.example:3010:user-b:pass-b",
            "host.example:3010:user-a:pass-a",
        ])

        first = registry.reserve("account-1")
        second = registry.reserve("account-2")

        self.assertNotEqual(first, second)
        self.assertIsNone(registry.reserve("account-3"))
        registry.release("account-1")
        self.assertEqual(registry.reserve("account-3"), first)

    def test_failed_preflight_rotates_before_login(self):
        registry = ProxyLeaseRegistry(lambda: [
            "host.example:3010:user-a:pass-a",
            "host.example:3010:user-b:pass-b",
        ])
        checked = []

        def checker(proxy):
            checked.append(proxy)
            return "user-b" in proxy

        selected = registry.reserve_working("account-1", checker, max_attempts=2)

        self.assertEqual(selected, "http://user-b:pass-b@host.example:3010")
        self.assertEqual(len(checked), 2)

    def test_preflight_uses_proxy_for_http_and_https(self):
        session = FakeSession()

        result = preflight_proxy(
            "http://user:password@host.example:3010",
            timeout=7,
            session_factory=lambda: session,
        )

        self.assertTrue(result)
        self.assertTrue(session.closed)
        _url, kwargs = session.calls[0]
        self.assertEqual(kwargs["timeout"], 7)
        self.assertEqual(kwargs["proxies"]["https"], "http://user:password@host.example:3010")


if __name__ == "__main__":
    unittest.main()
