# -*- coding: utf-8 -*-
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from core import db
from core.mailcom_split_client import (
    MailcomCredential,
    MailcomSplitError,
    parse_credentials,
    split_credentials,
)
from webui.app import create_app


class _Response:
    def __init__(self, status_code=200, payload=None, text=""):
        self.status_code = status_code
        self._payload = payload
        self.text = text

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


class _Session:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        return self.responses.pop(0)


class MailcomSplitClientTests(unittest.TestCase):
    def test_parse_credentials_deduplicates_and_preserves_password_suffix(self):
        records = parse_credentials(
            "User@Mail.com----pass----suffix\nuser@mail.com----ignored\nother@mail.com====secret"
        )
        self.assertEqual([row.email for row in records], ["user@mail.com", "other@mail.com"])
        self.assertEqual(records[0].password, "pass----suffix")

    def test_parse_credentials_rejects_bad_lines(self):
        with self.assertRaisesRegex(ValueError, "第 2 行"):
            parse_credentials("ok@mail.com----password\nmissing-delimiter")

    def test_split_credentials_collects_base_and_alias_routes(self):
        session = _Session([
            _Response(payload={
                "imported": 1,
                "lines": ["base@mail.com----https://mail.example/code/base"],
                "results": [{"email": "base@mail.com", "verification": {"ok": True}}],
            }),
            _Response(payload={
                "routes": [
                    {"address": "alias@mail.com", "url": "https://mail.example/code/alias"},
                    {"address": "alias@mail.com", "url": "https://mail.example/code/alias"},
                ]
            }),
        ])

        result = split_credentials(
            [MailcomCredential("base@mail.com", "top-secret")],
            split_count=2,
            base_url="https://split.example",
            session=session,
        )

        self.assertEqual(result["route_count"], 2)
        self.assertEqual(result["results"][0]["split_count"], 2)
        self.assertTrue(result["results"][0]["verified"])
        self.assertEqual(session.calls[0][2]["params"]["verify"], "true")
        self.assertEqual(session.calls[1][2]["json"]["count"], 2)

    def test_remote_error_redacts_password(self):
        session = _Session([
            _Response(status_code=400, payload={"detail": "password=top-secret is invalid"})
        ])
        with self.assertRaises(MailcomSplitError) as caught:
            split_credentials(
                [MailcomCredential("base@mail.com", "top-secret")],
                split_count=0,
                base_url="https://split.example",
                session=session,
            )
        self.assertNotIn("top-secret", str(caught.exception))
        self.assertIn("password=***", str(caught.exception))


class MailcomSplitWebUiTests(unittest.TestCase):
    def setUp(self):
        self.client = create_app(auth_code="test-auth").test_client()
        self.client.environ_base["HTTP_X_AUTH_CODE"] = "test-auth"

    @patch("webui.app.db.upsert_generic_api_emails", return_value=(2, 0, 0))
    @patch("webui.app.mailcom_split_client.split_credentials")
    def test_split_import_inserts_generic_api_records(self, split_credentials_mock, import_mock):
        split_credentials_mock.return_value = {
            "records": [
                {"email": "base@mail.com", "code_url": "https://mail.example/code/base"},
                {"email": "alias@mail.com", "code_url": "https://mail.example/code/alias"},
            ],
            "lines": [
                "base@mail.com----https://mail.example/code/base",
                "alias@mail.com----https://mail.example/code/alias",
            ],
            "results": [{"email": "base@mail.com", "verified": True, "split_count": 1, "error": ""}],
            "source_count": 1,
            "route_count": 2,
            "errors": [],
        }

        response = self.client.post("/api/mailcom/split-import", json={
            "text": "base@mail.com----top-secret",
            "split_count": 1,
            "verify_login": True,
        })

        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertEqual(body["source"], "generic_api")
        self.assertEqual(body["inserted"], 2)
        self.assertEqual(body["updated"], 0)
        self.assertNotIn("top-secret", response.get_data(as_text=True))
        import_mock.assert_called_once_with(split_credentials_mock.return_value["records"])

    def test_page_exposes_mailcom_split_import_mode(self):
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertIn("mail.com 分裂邮箱", html)
        self.assertIn("/api/mailcom/split-import", html)


class MailcomSplitDatabaseTests(unittest.TestCase):
    def test_upsert_refreshes_url_without_resetting_lease_state(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            with patch.object(db, "_GENERIC_API_EMAIL_JSON", root / "generic.json"), patch.object(
                db, "_GENERIC_API_EMAIL_TXT", root / "generic.txt"
            ):
                db.import_generic_api_emails([{
                    "email": "base@mail.com",
                    "code_url": "https://old.example/code/old",
                }])
                db.claim_generic_api_email("base@mail.com", lease_job_id=77)

                result = db.upsert_generic_api_emails([{
                    "email": "base@mail.com",
                    "code_url": "http://127.0.0.1:8788/code/new",
                }])
                row = db.get_generic_api_email_by_email("base@mail.com")

        self.assertEqual(result, (0, 1, 0))
        self.assertEqual(row["status"], "used")
        self.assertEqual(row["lease_job_id"], 77)
        self.assertEqual(row["code_url"], "http://127.0.0.1:8788/code/new")


if __name__ == "__main__":
    unittest.main()
