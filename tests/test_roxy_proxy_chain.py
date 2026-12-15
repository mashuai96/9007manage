import unittest
from unittest.mock import MagicMock, Mock, patch

from core import roxy_proxy_chain


class RoxyProxyChainTests(unittest.TestCase):
    def test_protocol_chain_is_only_used_for_remote_socks(self):
        with patch.object(
            roxy_proxy_chain._cfg, "ROXY_PROXY_CHAIN_ENABLED", True, create=True
        ):
            self.assertTrue(roxy_proxy_chain.should_chain_protocol_proxy(
                "socks5h://user:pass@proxy.example:1080"
            ))
            self.assertFalse(roxy_proxy_chain.should_chain_protocol_proxy(
                "socks5h://127.0.0.1:10808"
            ))
            self.assertFalse(roxy_proxy_chain.should_chain_protocol_proxy(
                "http://proxy.example:8080"
            ))

    def test_loaded_config_is_removed_as_soon_as_inbound_is_ready(self):
        process = Mock()
        process.poll.return_value = None
        process.wait.return_value = 0
        connection = MagicMock()

        with patch.object(
            roxy_proxy_chain, "_discover_sing_box", return_value="sing-box.exe"
        ), patch.object(
            roxy_proxy_chain, "_windows_path", return_value=r"C:\temp\chain.json"
        ), patch.object(
            roxy_proxy_chain.subprocess,
            "run",
            return_value=Mock(returncode=0, stdout="", stderr=""),
        ), patch.object(
            roxy_proxy_chain.subprocess, "Popen", return_value=process
        ), patch.object(
            roxy_proxy_chain.socket, "create_connection", return_value=connection
        ), patch.object(
            roxy_proxy_chain.random, "randint", return_value=40001
        ), patch.object(
            roxy_proxy_chain._cfg,
            "ROXY_PROXY_CHAIN_FRONT",
            "socks5h://127.0.0.1:10808",
            create=True,
        ):
            chain = roxy_proxy_chain.start_roxy_proxy_chain(
                "socks5h://user:pass@proxy.example:1080"
            )

        self.assertFalse(chain.config_path.exists())
        chain.close()
        process.terminate.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
