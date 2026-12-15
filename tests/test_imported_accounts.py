import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core import db
from core.imported_accounts import parse_imported_account_text


class ImportedAccountTests(unittest.TestCase):
    def test_account_credentials_line_requires_all_three_values(self):
        self.assertEqual(
            db.account_credentials_line({
                "email": "user@example.com",
                "openai_password": "real-password",
                "totp_secret": "JBSWY3DPEHPK3PXP",
                "access_token": "must-not-be-exported",
            }),
            "user@example.com----real-password----JBSWY3DPEHPK3PXP",
        )
        self.assertEqual(db.account_credentials_line({
            "email": "user@example.com",
            "openai_password": "real-password",
        }), "")

    def test_static_viewer_omits_imported_login_secrets(self):
        from core import db

        snapshot = db._viewer_snapshot([], [{
            "id": 1,
            "email": "viewer@example.com",
            "email_source": "imported_openai",
            "openai_password": "viewer-private-password",
            "totp_secret": "JBSWY3DPEHPK3PXP",
            "password": "mailbox-password",
            "client_id": "mailbox-client-id",
            "refresh_token": "mailbox-refresh-token",
            "original_email_line": "viewer@example.com----mailbox-password----mailbox-client-id----mailbox-refresh-token",
            "access_token": "",
        }])

        rendered = str(snapshot)
        self.assertNotIn("viewer-private-password", rendered)
        self.assertNotIn("JBSWY3DPEHPK3PXP", rendered)
        self.assertNotIn("mailbox-password", rendered)
        self.assertNotIn("mailbox-client-id", rendered)
        self.assertNotIn("mailbox-refresh-token", rendered)
        self.assertTrue(snapshot["accounts"][0]["totp_enabled"])

    def test_account_search_does_not_match_imported_secrets(self):
        from core import db

        row = {
            "email": "search@example.com",
            "note": "visible note",
            "openai_password": "secret-password-fragment",
            "totp_secret": "JBSWY3DPEHPK3PXP",
        }

        self.assertTrue(db._account_matches_query(row, "search@example"))
        self.assertTrue(db._account_matches_query(row, "visible note"))
        self.assertFalse(db._account_matches_query(row, "secret-password"))
        self.assertFalse(db._account_matches_query(row, "JBSWY3D"))

    def test_account_at_filter_distinguishes_present_and_missing_tokens(self):
        with_at = {"access_token": "account-token"}
        without_at = {"access_token": ""}

        self.assertTrue(db._account_matches_at_filter(with_at, "1"))
        self.assertFalse(db._account_matches_at_filter(without_at, "1"))
        self.assertTrue(db._account_matches_at_filter(without_at, "0"))
        self.assertFalse(db._account_matches_at_filter(with_at, "0"))
        self.assertTrue(db._account_matches_at_filter(with_at, ""))

    def test_parse_normalizes_totp_and_preserves_password_hyphens(self):
        records, errors = parse_imported_account_text(
            "user@example.com----pa-ss-word----jbswy3dpehpk3pxp"
        )

        self.assertEqual(errors, [])
        self.assertEqual(records[0].email, "user@example.com")
        self.assertEqual(records[0].openai_password, "pa-ss-word")
        self.assertEqual(records[0].totp_secret, "JBSWY3DPEHPK3PXP")

    def test_parser_ignores_blank_and_comment_lines(self):
        records, errors = parse_imported_account_text(
            "\n# imported accounts\nuser@example.com----pass----JBSWY3DPEHPK3PXP\n"
        )

        self.assertEqual(len(records), 1)
        self.assertEqual(errors, [])

    def test_invalid_totp_reports_line_without_echoing_secret(self):
        records, errors = parse_imported_account_text(
            "user@example.com----secret-password----not-base32!"
        )

        self.assertEqual(records, [])
        self.assertEqual(errors[0]["line"], 1)
        self.assertNotIn("not-base32", errors[0]["reason"])
        self.assertNotIn("secret-password", errors[0]["reason"])

    def test_upsert_inserts_updates_and_survives_oauth_write(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            accounts_path = Path(temp_dir) / "accounts.json"
            accounts_path.write_text("[]\n", encoding="utf-8")
            records, errors = parse_imported_account_text(
                "user@example.com----first-pass----JBSWY3DPEHPK3PXP"
            )
            self.assertEqual(errors, [])

            with patch.object(db, "_ACCOUNTS_JSON", accounts_path), patch.object(
                db, "_LEGACY_ACCOUNTS_JSON", Path(temp_dir) / "legacy.json"
            ), patch.object(db, "_sync_accounts_txt"), patch.object(
                db, "_sync_tokens_txt"
            ), patch.object(db, "_render_static_viewer"):
                first = db.upsert_imported_accounts(records)
                self.assertEqual(first, {"inserted": 1, "updated": 0})

                records[0] = records[0].with_password("second-pass")
                second = db.upsert_imported_accounts(records)
                self.assertEqual(second, {"inserted": 0, "updated": 1})

                db.insert_account(email="user@example.com", access_token="oauth-token")
                row = db.get_account_by_email("user@example.com")
                self.assertEqual(row["openai_password"], "second-pass")
                self.assertEqual(row["totp_secret"], "JBSWY3DPEHPK3PXP")
                self.assertEqual(row["email_source"], "imported_openai")

                db.insert_account(
                    email="registered@example.com",
                    access_token="registered-token",
                    openai_password="generated-password",
                )
                registered = db.get_account_by_email("registered@example.com")
                self.assertEqual(registered["openai_password"], "generated-password")


if __name__ == "__main__":
    unittest.main()
