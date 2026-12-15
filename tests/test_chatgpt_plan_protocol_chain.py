import unittest
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import Mock, patch

from core import chatgpt_plan


class ChatGptPlanProtocolChainTests(unittest.TestCase):
    def test_bearer_plan_query_clears_anonymous_cookies_and_reports_chain(self):
        response = Mock(status_code=200, text='{"accounts": {}}')
        response.json.return_value = {"accounts": {}}
        session = Mock()
        session.get.return_value = response
        env = SimpleNamespace(
            session=session,
            device_id="device-id",
            navigator_language=lambda: "en-GB",
            _get_common_headers=lambda: {"User-Agent": "test"},
        )

        @contextmanager
        def fake_route(_proxy):
            yield "http://127.0.0.1:40000", object()

        with patch.object(
            chatgpt_plan,
            "resolve_plan_check_route",
            return_value={
                "proxy": "socks5h://user:pass@residential.example:1080",
                "proxy_mode": "proxy",
                "network_route": "proxy",
                "proxy_used": "socks5h://***:***@residential.example:1080",
                "proxy_fallback_reason": None,
            },
        ), patch.object(
            chatgpt_plan, "BrowserSession", return_value=env
        ), patch.object(
            chatgpt_plan, "parse_accounts_check", return_value={"ok": True}
        ), patch(
            "core.roxy_proxy_chain.protocol_proxy_route", fake_route
        ):
            result = chatgpt_plan.check_account_plan(
                "not-an-expired-token",
                max_attempts=1,
            )

        self.assertTrue(result["ok"])
        self.assertEqual(result["network_route"], "proxy_chain")
        session.cookies.clear.assert_called_once_with()
        session.close.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
