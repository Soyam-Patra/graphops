"""
Security, HMAC Webhook Signature, API-Key Auth, CORS, and ADR-009 Approval Gate tests.
"""

import hashlib
import hmac
import json
import os
import unittest
from unittest.mock import patch, MagicMock
from fastapi.testclient import TestClient

from src.api import app, ALLOWED_ORIGINS


class TestSecurityInvariants(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)

    def test_cors_no_wildcard(self):
        self.assertNotIn("*", ALLOWED_ORIGINS)

    @patch("src.api.GitHubWatcher")
    def test_webhook_hmac_verification(self, mock_watcher_cls):
        mock_watcher = MagicMock()
        mock_watcher.handle_push_event.return_value = {"status": "INGESTED", "commits_ingested": 1}
        mock_watcher_cls.return_value = mock_watcher

        payload_bytes = json.dumps({"repository": {"full_name": "org/app"}, "commits": []}).encode("utf-8")
        secret = "super-secret-webhook-key"

        with patch.dict(os.environ, {"GITHUB_WEBHOOK_SECRET": secret}):
            # Missing header -> 401
            r_missing = self.client.post("/api/github/webhook", content=payload_bytes, headers={"X-GitHub-Event": "push"})
            self.assertEqual(r_missing.status_code, 401)

            # Wrong signature -> 401
            r_bad = self.client.post(
                "/api/github/webhook",
                content=payload_bytes,
                headers={"X-GitHub-Event": "push", "X-Hub-Signature-256": "sha256=deadbeef"},
            )
            self.assertEqual(r_bad.status_code, 401)

            # Valid signature -> 200 & signature_verified=True
            sig = "sha256=" + hmac.new(secret.encode("utf-8"), payload_bytes, hashlib.sha256).hexdigest()
            r_ok = self.client.post(
                "/api/github/webhook",
                content=payload_bytes,
                headers={"X-GitHub-Event": "push", "X-Hub-Signature-256": sig},
            )
            self.assertEqual(r_ok.status_code, 200)
            self.assertTrue(r_ok.json()["signature_verified"])

    def test_api_key_middleware_on_mutations(self):
        with patch.dict(os.environ, {"GRAPHOPS_API_KEY": "test-api-key-123"}):
            # GET routes remain accessible
            r_get = self.client.get("/health")
            self.assertEqual(r_get.status_code, 200)

            # Mutating POST without key -> 401
            r_unauth = self.client.post("/api/recovery/cancel", json={"ticket_id": "T-1"})
            self.assertEqual(r_unauth.status_code, 401)
            self.assertEqual(r_unauth.json()["status"], "UNAUTHORIZED")

            # Mutating POST with wrong key -> 401
            r_wrong = self.client.post(
                "/api/recovery/cancel",
                json={"ticket_id": "T-1"},
                headers={"X-API-Key": "wrong"},
            )
            self.assertEqual(r_wrong.status_code, 401)

            # Mutating POST with valid Bearer key passes auth middleware
            with patch("src.api.TargetedRecoveryEngine") as mock_eng_cls:
                mock_eng = MagicMock()
                mock_eng.cancel_proposal.return_value = {"status": "CANCELLED", "ticket_id": "T-1"}
                mock_eng_cls.return_value = mock_eng

                r_ok = self.client.post(
                    "/api/recovery/cancel",
                    json={"ticket_id": "T-1"},
                    headers={"Authorization": "Bearer test-api-key-123"},
                )
                self.assertEqual(r_ok.status_code, 200)
                self.assertEqual(r_ok.json()["status"], "CANCELLED")


if __name__ == "__main__":
    unittest.main()
