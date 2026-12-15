import json
import unittest
from unittest.mock import patch

from config import codex as codex_config
from config import env_loader
from core import sms_provider
from webui import config_editor


class FakeResponse:
    def __init__(self, text, status_code=200):
        self.text = text
        self.status_code = status_code


class FakeHttp:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def get(self, url, params=None):
        self.calls.append({"url": url, "params": dict(params or {})})
        return self.responses.pop(0)

    def close(self):
        pass


class HeroSmsProviderTests(unittest.TestCase):
    def hero_config(self):
        return patch.multiple(
            codex_config,
            SMS_PROVIDER="hero",
            HERO_SMS_API_BASE="https://hero-sms.com/stubs/handler_api.php",
            HERO_SMS_API_KEY="hero-test-key",
            SMS_SERVICE="dr",
            SMS_COUNTRY="187",
            SMS_MAX_PRICE="",
        )

    def test_config_registers_hero_secret_and_fields(self):
        self.assertIn("HERO_SMS_API_KEY", env_loader.SECRET_ENV_KEYS)
        fields = {field["key"]: field for field in config_editor.EDITABLE_FIELDS}
        self.assertTrue(fields["HERO_SMS_API_KEY"]["secret"])
        self.assertEqual(fields["HERO_SMS_API_KEY"]["storage"], "env")
        self.assertIn("HERO_SMS_API_BASE", fields)
        self.assertIn("HERO_SMS_SERVICE", fields)
        self.assertEqual(fields["HERO_SMS_SERVICE"]["storage"], "env")
        self.assertIn("SMS_POLL_INTERVAL", fields)
        self.assertIn("SMS_REQUEST_TIMEOUT", fields)

    def test_get_number_uses_hero_sms_activate_endpoint(self):
        http = FakeHttp([FakeResponse("ACCESS_NUMBER:act-1:12025550123")])

        with self.hero_config():
            activation_id, phone = sms_provider.acquire_number(http=http)

        self.assertEqual((activation_id, phone), ("act-1", "12025550123"))
        self.assertEqual(http.calls[0]["url"], "https://hero-sms.com/stubs/handler_api.php")
        self.assertEqual(http.calls[0]["params"]["api_key"], "hero-test-key")
        self.assertEqual(http.calls[0]["params"]["service"], "dr")
        self.assertEqual(http.calls[0]["params"]["country"], "187")

    def test_get_number_uses_batch_scoped_max_price(self):
        http = FakeHttp([FakeResponse("ACCESS_NUMBER:act-1:12025550123")])

        with self.hero_config(), patch.object(codex_config, "SMS_MAX_PRICE", "9.99"):
            activation_id, _phone = sms_provider.acquire_number(
                http=http,
                service="dr",
                country="187",
                max_price="0.22",
            )

        sms_provider._ACQUIRED_AT.pop(activation_id, None)
        self.assertEqual(http.calls[0]["params"]["maxPrice"], "0.22")

    def test_list_hero_sms_options_joins_country_names_prices_and_inventory(self):
        countries = {
            "187": {"eng": "United States", "chn": "美国", "visible": 1},
            "117": {"eng": "Portugal", "chn": "葡萄牙", "visible": 1},
            "999": {"eng": "No Price", "chn": "无价格", "visible": 1},
        }
        prices = {
            "187": {"dr": {"cost": 0.22, "count": 30, "physicalCount": 2}},
            "117": {"dr": {"cost": 0.11, "count": 7, "physicalCount": 0}},
        }
        http = FakeHttp([
            FakeResponse(json.dumps(countries, ensure_ascii=False)),
            FakeResponse(json.dumps(prices)),
        ])

        with self.hero_config():
            options = sms_provider.list_hero_sms_options(service="dr", http=http)

        self.assertEqual([item["country"] for item in options], ["117", "187"])
        self.assertEqual(options[0], {
            "country": "117",
            "name": "葡萄牙",
            "name_en": "Portugal",
            "price": "0.11",
            "count": 7,
            "physical_count": 0,
        })
        self.assertEqual(
            [call["params"]["action"] for call in http.calls],
            ["getCountries", "getPrices"],
        )
        self.assertEqual(http.calls[1]["params"]["service"], "dr")

    def test_hero_uses_provider_specific_service_with_shared_default_unchanged(self):
        http = FakeHttp([FakeResponse("ACCESS_NUMBER:act-1:12025550123")])

        with self.hero_config(), patch.object(codex_config, "SMS_SERVICE", "openai"):
            activation_id, _phone = sms_provider.acquire_number(http=http)

        sms_provider._ACQUIRED_AT.pop(activation_id, None)
        self.assertEqual(http.calls[0]["params"]["service"], "dr")

    def test_no_balance_and_no_numbers_are_specific(self):
        with self.hero_config():
            with self.assertRaises(sms_provider.SmsNoBalanceError):
                sms_provider.acquire_number(http=FakeHttp([FakeResponse("NO_BALANCE")]))
            with self.assertRaises(sms_provider.SmsNoNumbersError):
                sms_provider.acquire_number(http=FakeHttp([FakeResponse("NO_NUMBERS")]))

    @patch("core.sms_provider.time.sleep", return_value=None)
    def test_wait_and_complete_use_hero_endpoint(self, _sleep):
        http = FakeHttp([
            FakeResponse("STATUS_WAIT_CODE"),
            FakeResponse("STATUS_OK:123456"),
            FakeResponse("ACCESS_ACTIVATION"),
        ])

        with self.hero_config():
            code = sms_provider.wait_for_sms_code(
                "act-1", http=http, max_wait=2, poll_interval=1
            )
            sms_provider.complete("act-1", http=http)

        self.assertEqual(code, "123456")
        self.assertEqual(
            [call["params"]["action"] for call in http.calls],
            ["getStatus", "getStatus", "setStatus"],
        )
        self.assertEqual(http.calls[-1]["params"]["status"], "6")

    def test_complete_raises_when_status_six_is_not_confirmed(self):
        http = FakeHttp([
            FakeResponse("ACCESS_NUMBER:act-1:12025550123"),
            FakeResponse("ACCESS_READY"),
        ])

        with self.hero_config():
            activation_id, _phone = sms_provider.acquire_number(http=http)
            try:
                with self.assertRaises(sms_provider.SmsProviderError):
                    sms_provider.complete(activation_id, http=http)
                self.assertIn(activation_id, sms_provider._ACQUIRED_AT)
            finally:
                sms_provider._ACQUIRED_AT.pop(activation_id, None)

    def test_timeout_is_specific(self):
        with self.hero_config():
            with self.assertRaises(sms_provider.SmsCodeTimeout):
                sms_provider.wait_for_sms_code(
                    "act-1", http=FakeHttp([]), max_wait=-1, poll_interval=1
                )

    def test_cancel_uses_supplied_session_and_status_eight(self):
        http = FakeHttp([FakeResponse("ACCESS_CANCEL")])

        with self.hero_config():
            sms_provider.cancel("not-tracked", http=http, background=False)

        self.assertEqual(http.calls[0]["params"]["status"], "8")

    def test_phone_and_sms_code_are_not_written_to_provider_logs(self):
        http = FakeHttp([
            FakeResponse("ACCESS_NUMBER:act-1:12025550123"),
            FakeResponse("STATUS_OK:654321"),
        ])

        with self.hero_config(), self.assertLogs("core.sms_provider", level="INFO") as captured:
            activation_id, _phone = sms_provider.acquire_number(http=http)
            sms_provider.wait_for_sms_code(activation_id, http=http, max_wait=1, poll_interval=1)

        rendered = "\n".join(captured.output)
        self.assertNotIn("12025550123", rendered)
        self.assertNotIn("654321", rendered)


if __name__ == "__main__":
    unittest.main()
