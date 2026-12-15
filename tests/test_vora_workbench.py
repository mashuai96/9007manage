# -*- coding: utf-8 -*-
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

from core import db, vora_service


class VoraDbStateTests(unittest.TestCase):
    def test_update_account_vora_state_only_writes_vora_fields(self):
        rows = [{"id": 1, "email": "a@example.com"}]
        with patch.object(db, "_load_accounts", return_value=rows), patch.object(db, "_save_accounts") as save:
            changed = db.update_account_vora_state(1, {
                "vora_extract_status": "succeeded",
                "access_token": "should-not-be-written",
            })
        self.assertTrue(changed)
        self.assertEqual(rows[0]["vora_extract_status"], "succeeded")
        self.assertNotIn("access_token", rows[0])
        self.assertTrue(save.called)

    def test_claim_account_vora_job_rejects_active_job(self):
        rows = [{
            "id": 1,
            "vora_extract_status": "running",
            "vora_extract_updated_at": datetime.now().isoformat(timespec="seconds"),
        }]
        with patch.object(db, "_load_accounts", return_value=rows), patch.object(db, "_save_accounts"):
            self.assertFalse(db.claim_account_vora_job(1, "extract"))

    def test_claim_account_vora_job_allows_stale_job(self):
        rows = [{
            "id": 1,
            "vora_extract_status": "running",
            "vora_extract_updated_at": (datetime.now() - timedelta(minutes=20)).isoformat(timespec="seconds"),
        }]
        with patch.object(db, "_load_accounts", return_value=rows), patch.object(db, "_save_accounts"):
            self.assertTrue(db.claim_account_vora_job(1, "extract"))
        self.assertEqual(rows[0]["vora_extract_status"], "queued")

    def test_list_vora_accounts_keeps_trial_and_pipeline_history(self):
        rows = [
            {"id": 1, "email": "trial@example.com", "plus_trial_eligible": True, "archived": False},
            {"id": 2, "email": "activated@example.com", "current_plan_type": "plus", "vora_extract_status": "succeeded", "archived": False},
            {"id": 3, "email": "plain@example.com", "archived": False},
        ]
        with patch.object(db, "_load_accounts", return_value=rows):
            result = db.list_vora_accounts(limit=50, offset=0, q=None)
        ids = [int(item.get("id")) for item in result["items"]]
        self.assertEqual(sorted(ids), [1, 2])


class VoraServiceTests(unittest.TestCase):
    def test_extract_link_parses_top_level_and_result_shapes(self):
        self.assertEqual(vora_service._extract_link({"link": "https://paypal.example/x"}), "https://paypal.example/x")
        self.assertEqual(vora_service._extract_link({"result": {"long_url": "https://paypal.example/y"}}), "https://paypal.example/y")
        self.assertEqual(vora_service._extract_link({"status": "succeeded"}), "")

    def test_protocol_values_maps_awaiting_otp_to_running(self):
        values = vora_service._protocol_values({
            "status": "running",
            "phase": "awaiting_otp",
            "stage": "Waiting for SMS code",
            "percent": 78,
            "authorized": False,
        })
        self.assertEqual(values["vora_protocol_status"], "running")
        self.assertEqual(values["vora_protocol_phase"], "awaiting_otp")
        self.assertEqual(values["vora_protocol_percent"], 78)
        self.assertFalse(values["vora_protocol_authorized"])

    def test_protocol_values_marks_succeeded_on_authorized(self):
        values = vora_service._protocol_values({
            "status": "running",
            "phase": "completed",
            "authorized": True,
        })
        self.assertEqual(values["vora_protocol_status"], "succeeded")
        self.assertTrue(values["vora_protocol_authorized"])

    def test_settings_redacts_cdk_value(self):
        with patch("config.vora.VORA_CDK", "secret-cdk"):
            settings = vora_service.settings()
        self.assertTrue(settings["cdk_configured"])
        self.assertNotIn("secret-cdk", str(settings))


if __name__ == "__main__":
    unittest.main()
