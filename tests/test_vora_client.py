# -*- coding: utf-8 -*-
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from core import vora_client


class FakeHttp:
    def __init__(self, payload=None, status=200, headers=None):
        self.payload = payload if payload is not None else {}
        self.status = status
        self.headers = headers or {}
        self.calls = []

    def request(self, method, url, **kwargs):
        self.calls.append({"method": method, "url": url, **kwargs})
        return SimpleNamespace(
            status_code=self.status,
            json=lambda: self.payload,
            text="",
            headers=self.headers,
        )


class VoraClientTests(unittest.TestCase):
    def test_request_builds_auth_headers_and_preserves_cookie(self):
        fake = FakeHttp(headers={"set-cookie": "paypal_web_device_id=abc123; Path=/; HttpOnly"})
        with patch.object(vora_client, "_http", fake), patch.object(vora_client, "_cdk", return_value="cdk-x"):
            payload, cookie = vora_client._request(
                "POST", "https://example/api/x", cdk="cdk-x",
                json_body={"a": 1}, cookie="paypal_web_device_id=abc123",
            )

        self.assertEqual(payload, {})
        self.assertEqual(cookie, "paypal_web_device_id=abc123")
        call = fake.calls[0]
        self.assertEqual(call["headers"]["X-CDK"], "cdk-x")
        self.assertEqual(call["headers"]["Authorization"], "Bearer cdk-x")
        self.assertEqual(call["headers"]["Cookie"], "paypal_web_device_id=abc123")

    def test_create_extract_requires_job_id(self):
        with patch.object(vora_client, "_request", return_value=({}, "")) as req, patch.object(vora_client, "_base", return_value="https://api.example/api/v1"), patch.object(vora_client, "_cdk", return_value="cdk-x"):
            with self.assertRaises(vora_client.VoraApiError):
                vora_client.create_extract(
                    "token",
                    plan="plus",
                    link_type="paypal",
                    country="GB",
                    currency="GBP",
                    entry_proxies=["host:port:user:pass"],
                    paypal_billing_rotate=False,
                    use_promo=True,
                    retry_count=5,
                )
            body = req.call_args.kwargs["json_body"]
            self.assertEqual(body["token"], "token")
            self.assertEqual(body["entry_proxies"], ["host:port:user:pass"])
            self.assertNotIn("cdk-x", str(body))

    def test_create_protocol_captures_set_cookie(self):
        with patch.object(vora_client, "_request", return_value=({"job_id": "j1"}, "paypal_web_device_id=xyz")), patch.object(vora_client, "_base", return_value="https://api.example/api/v1"), patch.object(vora_client, "_cdk", return_value="cdk-x"):
            job, cookie = vora_client.create_protocol(
                paypal_url="https://www.paypal.com/agreements/approve?ba_token=BA-1",
                phone="+447911123456",
                country="GB",
                buyer_mode="identity_elevation",
                proxies=["socks5h://user:pass@host:3000"],
            )

        self.assertEqual(job["job_id"], "j1")
        self.assertEqual(cookie, "paypal_web_device_id=xyz")

    def test_get_protocol_supports_log_offset(self):
        with patch.object(vora_client, "_request", return_value=({}, "")) as req, patch.object(vora_client, "_base", return_value="https://api.example/api/v1"), patch.object(vora_client, "_cdk", return_value="cdk-x"):
            vora_client.get_protocol("j1", cookie="k=v", log_offset=24)
        self.assertIn("log_offset=24", req.call_args.args[1])

    def test_missing_cdk_raises_clear_error(self):
        with patch("config.vora.VORA_CDK", ""):
            with self.assertRaisesRegex(vora_client.VoraApiError, "未配置 VORA_CDK"):
                vora_client.verify_cdk()


if __name__ == "__main__":
    unittest.main()
