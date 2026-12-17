import os
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch

from cryptography.fernet import Fernet

from app import call_provider, create_app


class GatewayTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.temp.name, "test.sqlite3")
        self.app = create_app({
            "TESTING": True, "SECRET_KEY": "test-session-secret",
            "ENCRYPTION_KEY": Fernet.generate_key().decode(),
            "DATABASE": self.path, "SESSION_COOKIE_SECURE": False,
        })
        self.client = self.app.test_client()
        with sqlite3.connect(self.path) as db:
            from werkzeug.security import generate_password_hash
            db.execute("INSERT INTO admin(id, password_hash) VALUES(1, ?)", (generate_password_hash("test-password-123"),))

    def tearDown(self):
        self.temp.cleanup()

    def login(self):
        self.client.get("/login")
        with self.client.session_transaction() as session:
            csrf = session["csrf"]
        response = self.client.post("/login", data={"password": "test-password-123", "csrf": csrf})
        self.assertEqual(response.status_code, 302)
        with self.client.session_transaction() as session:
            return session["csrf"]

    def register(self, csrf):
        response = self.client.post("/clients", data={"name": "Example", "csrf": csrf})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        import re
        return re.search(rb"gw_[A-Za-z0-9_-]+", response.data).group().decode()

    def test_login_and_admin_protection(self):
        self.assertEqual(self.client.get("/dashboard").status_code, 302)
        self.assertEqual(self.client.post("/clients", data={"name": "X"}).status_code, 400)
        self.login()
        self.assertEqual(self.client.get("/dashboard").status_code, 200)

    def test_register_revoke_and_authentication(self):
        csrf = self.login()
        token = self.register(csrf)
        with sqlite3.connect(self.path) as db:
            stored = db.execute("SELECT key_hash FROM clients").fetchone()[0]
            self.assertNotEqual(stored, token)
        self.assertEqual(self.client.post("/api/v1/generate", json={"prompt": "Hi"}).status_code, 401)
        self.assertEqual(self.client.post("/api/v1/generate", json={"prompt": "Hi"}, headers={"Authorization": "Bearer wrong"}).status_code, 401)
        response = self.client.post("/api/v1/generate", json={"prompt": "Hi"}, headers={"Authorization": f"Bearer {token}"})
        self.assertEqual(response.status_code, 503)
        self.client.post("/clients/1/revoke", data={"csrf": csrf})
        response = self.client.post("/api/v1/generate", json={"prompt": "Hi"}, headers={"Authorization": f"Bearer {token}"})
        self.assertEqual(response.status_code, 401)

    def test_encryption_validation_and_success(self):
        csrf = self.login()
        token = self.register(csrf)
        self.client.post("/providers/openai", data={"csrf": csrf, "api_key": "provider-secret"})
        with sqlite3.connect(self.path) as db:
            encrypted = db.execute("SELECT encrypted_key FROM provider_keys WHERE provider='openai'").fetchone()[0]
            self.assertNotIn(b"provider-secret", encrypted)
        headers = {"Authorization": f"Bearer {token}"}
        response = self.client.post("/api/v1/generate", json={"prompt": " "}, headers=headers)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json["error"]["code"], "invalid_request")
        with patch("app.call_provider", return_value="Hello!") as provider:
            response = self.client.post("/api/v1/generate", json={"prompt": "Hi"}, headers=headers)
        self.assertEqual(response.json, {"output": "Hello!", "provider": "openai", "model": "gpt-4o-mini"})
        provider.assert_called_once_with("openai", "gpt-4o-mini", "provider-secret", "Hi", 30)

    def test_gemini_selection_and_provider_errors(self):
        csrf = self.login()
        token = self.register(csrf)
        self.client.post("/providers/gemini", data={"csrf": csrf, "api_key": "gemini-secret"})
        self.client.post("/settings", data={"csrf": csrf, "provider": "gemini", "model": "gemini-3.5-flash-lite"})
        headers = {"Authorization": f"Bearer {token}"}
        with patch("app.call_provider", return_value="Hi!"):
            response = self.client.post("/api/v1/generate", json={"prompt": "Hi"}, headers=headers)
        self.assertEqual(response.json["provider"], "gemini")
        with patch("app.call_provider", side_effect=ValueError("bad provider response")):
            response = self.client.post("/api/v1/generate", json={"prompt": "Hi"}, headers=headers)
        self.assertEqual(response.status_code, 502)
        self.assertNotIn("bad provider response", response.get_data(as_text=True))

    @patch("app.requests.post")
    def test_provider_adapters(self, post):
        post.return_value = Mock()
        post.return_value.json.return_value = {"choices": [{"message": {"content": "OpenAI output"}}]}
        self.assertEqual(call_provider("openai", "gpt-4o-mini", "key", "Hi", 30), "OpenAI output")
        post.return_value.json.return_value = {"candidates": [{"content": {"parts": [{"text": "Gemini output"}]}}]}
        self.assertEqual(call_provider("gemini", "gemini-3.5-flash-lite", "key", "Hi", 30), "Gemini output")
        self.assertIn("x-goog-api-key", post.call_args.kwargs["headers"])


if __name__ == "__main__":
    unittest.main()
