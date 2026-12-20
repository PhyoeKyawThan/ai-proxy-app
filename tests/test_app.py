import os
import re
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock, patch

import requests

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
        return re.search(rb"gw_[A-Za-z0-9_-]+", response.data).group().decode()

    def customer_login(self, token):
        browser = self.app.test_client()
        browser.get("/portal")
        with browser.session_transaction() as state:
            csrf = state["csrf"]
        page = browser.post("/portal", data={"csrf": csrf, "client_key": token}, follow_redirects=True)
        self.assertEqual(page.status_code, 200)
        self.assertIn(b"Playground", page.data)
        self.assertNotIn(token.encode(), page.data)
        self.assertEqual(page.headers["Cache-Control"], "no-store")
        with browser.session_transaction() as state:
            self.assertNotIn(token, str(state))
            return browser, state["csrf"]

    @patch("app.call_provider", return_value="<script>alert(1)</script>")
    def test_customer_isolation_and_shared_quota(self, provider):
        admin = self.login()
        token = self.register(admin)
        other = self.register(admin)
        self.client.post("/clients/1/limit", data={"csrf": admin, "request_limit": "2"})
        self.client.post("/providers/openai", data={"csrf": admin, "api_key": "hidden-key"})
        browser, csrf = self.customer_login(token)
        auth = {"Authorization": f"Bearer {token}"}
        self.assertEqual(browser.get("/dashboard").location, "/login")
        self.assertEqual(browser.post("/clients/1/rotate", data={"csrf": csrf}).location, "/login")
        self.assertEqual(browser.get("/api/v1/usage").status_code, 401)
        self.assertEqual(browser.post("/portal/generate", data={"prompt": "Hi"}).status_code, 400)
        self.assertEqual(browser.get("/api/v1/usage", headers=auth).json["remaining"], 2)
        page = browser.post("/portal/generate", data={"csrf": csrf, "prompt": "Hi"})
        self.assertIn(b"&lt;script&gt;alert(1)&lt;/script&gt;", page.data)
        self.assertNotIn(b"hidden-key", page.data)
        self.assertNotIn(b"alert(1)", browser.get("/portal").data)
        self.assertEqual(browser.post("/api/v1/generate", headers=auth, json={"prompt": "Hi"}).status_code, 200)
        blocked = browser.post("/portal/generate", data={"csrf": csrf, "prompt": "Hi"})
        self.assertEqual(blocked.status_code, 429)
        self.assertGreater(int(blocked.headers["Retry-After"]), 0)
        self.assertEqual(browser.get("/api/v1/usage", headers=auth).json["used"], 2)
        self.assertEqual(browser.get("/api/v1/usage", headers={"Authorization": f"Bearer {other}"}).json["used"], 0)
        self.client.post("/clients/1/limit", data={"csrf": admin, "request_limit": "3"})
        self.assertEqual(browser.post("/portal/generate", data={"csrf": csrf, "prompt": "Hi"}).status_code, 200)
        self.assertEqual(provider.call_count, 3)
        self.assertIn(b"3 / 3", self.client.get("/dashboard").data)

    def test_key_replacement_revocation_and_session_expiry(self):
        admin = self.login()
        token = self.register(admin)
        self.client.post("/providers/openai", data={"csrf": admin, "api_key": "hidden-key"})
        browser, csrf = self.customer_login(token)
        with patch("app.call_provider", return_value="ok"):
            browser.post("/portal/generate", data={"csrf": csrf, "prompt": "Hi"})
        page = self.client.post("/clients/1/rotate", data={"csrf": admin})
        new_token = re.search(rb"gw_[A-Za-z0-9_-]+", page.data).group().decode()
        self.assertEqual(browser.get("/api/v1/usage", headers={"Authorization": f"Bearer {token}"}).status_code, 401)
        self.assertEqual(browser.get("/api/v1/usage", headers={"Authorization": f"Bearer {new_token}"}).json["used"], 1)
        self.assertEqual(browser.post("/portal/generate", data={"csrf": csrf, "prompt": "Hi"}).location, "/portal")
        self.assertNotIn(b"Playground", browser.get("/portal").data)
        browser, csrf = self.customer_login(new_token)
        with browser.session_transaction() as state:
            state["expires"] = 0
        self.assertNotIn(b"Playground", browser.get("/portal").data)
        browser, csrf = self.customer_login(new_token)
        self.client.post("/clients/1/revoke", data={"csrf": admin})
        self.assertNotIn(b"Playground", browser.get("/portal").data)
        with browser.session_transaction() as state:
            failed = browser.post("/portal", data={"csrf": state["csrf"], "client_key": new_token})
        self.assertEqual(failed.status_code, 401)
        self.assertNotIn(new_token.encode(), failed.data)

    def test_live_check_and_usage_are_separate(self):
        admin = self.login()
        token = self.register(admin)
        headers = {"Authorization": f"Bearer {token}"}
        self.assertEqual(self.client.post("/api/v1/generate", headers=headers, json={"prompt": "Hi"}).status_code, 503)
        self.client.post("/providers/openai", data={"csrf": admin, "api_key": "hidden-key"})
        with patch("app.call_provider", side_effect=requests.HTTPError("secret", response=Mock(status_code=404))):
            page = self.client.post("/providers/test", data={"csrf": admin}, follow_redirects=True)
            self.assertIn(b"HTTP 404", page.data)
            self.assertNotIn(b"secret", page.data)
        self.assertEqual(self.client.get("/api/v1/usage", headers=headers).json["used"], 0)
        with patch("app.call_provider", side_effect=requests.Timeout()):
            response = self.client.post("/api/v1/generate", headers=headers, json={"prompt": "Hi"})
        self.assertEqual(response.status_code, 504)
        self.assertEqual(self.client.get("/api/v1/usage", headers=headers).json["used"], 1)
        self.assertIn(b"/api/v1/usage", self.client.get("/docs").data)

    @patch("app.call_provider", return_value="ok")
    def test_concurrent_requests_respect_last_slot(self, provider):
        admin = self.login()
        token = self.register(admin)
        self.client.post("/providers/openai", data={"csrf": admin, "api_key": "hidden-key"})
        self.client.post("/clients/1/limit", data={"csrf": admin, "request_limit": "1"})

        def submit(_):
            return self.app.test_client().post(
                "/api/v1/generate", json={"prompt": "Hi"}, headers={"Authorization": f"Bearer {token}"}
            ).status_code

        with ThreadPoolExecutor(max_workers=4) as pool:
            self.assertEqual(sorted(pool.map(submit, range(4))), [200, 429, 429, 429])
        provider.assert_called_once()

    def test_login_and_admin_protection(self):
        self.assertEqual(self.client.get("/dashboard").status_code, 302)
        self.assertEqual(self.client.post("/clients", data={"name": "X"}).status_code, 400)
        self.login()
        dashboard = self.client.get("/dashboard")
        self.assertEqual(dashboard.status_code, 200)
        for action in (b"/settings", b"/providers/openai", b"/providers/gemini", b"/clients"):
            self.assertIn(action, dashboard.data)
        self.assertIn(b"/static/style.css", dashboard.data)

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

    def test_per_client_daily_limit_update_and_reset(self):
        csrf = self.login()
        token = self.register(csrf)
        other_token = self.register(csrf)
        self.client.post("/clients/1/limit", data={"csrf": csrf, "request_limit": "2"})
        self.client.post("/clients/2/limit", data={"csrf": csrf, "request_limit": "1"})
        self.client.post("/providers/openai", data={"csrf": csrf, "api_key": "provider-secret"})

        def generate(token):
            return self.client.post("/api/v1/generate", json={"prompt": "Hi"}, headers={"Authorization": f"Bearer {token}"})

        with patch("app.time.time", return_value=125), patch("app.call_provider", return_value="Hello") as provider:
            self.assertEqual(generate(token).status_code, 200)
            self.assertEqual(generate(token).status_code, 200)
            limited = generate(token)
            self.assertEqual(limited.status_code, 429)
            self.assertEqual(limited.json["error"]["code"], "rate_limit_exceeded")
            self.assertEqual(limited.headers["Retry-After"], str(86400 - 125))
            self.assertEqual(generate(other_token).status_code, 200)
            self.assertEqual(generate(other_token).status_code, 429)
            self.assertEqual(provider.call_count, 3)
        with patch("app.time.time", return_value=180), patch("app.call_provider", return_value="Hello"):
            self.assertEqual(generate(token).status_code, 429)
        with patch("app.time.time", return_value=86400), patch("app.call_provider", return_value="Hello"):
            self.assertEqual(generate(token).status_code, 200)
        self.client.post("/clients/1/limit", data={"csrf": csrf, "request_limit": "0"})
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT request_limit FROM clients WHERE id=1").fetchone()[0], 2)

    def test_existing_client_database_migrates(self):
        old_db = os.path.join(self.temp.name, "old.sqlite3")
        with sqlite3.connect(old_db) as db:
            db.execute("CREATE TABLE clients (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, revoked_at TEXT)")
            db.execute("INSERT INTO clients(name, key_hash) VALUES('Old client', 'hash')")
            db.execute("CREATE TABLE client_usage (client_id INTEGER PRIMARY KEY, window_start INTEGER NOT NULL, request_count INTEGER NOT NULL)")
            db.execute("INSERT INTO client_usage VALUES(1, 0, 8)")
        create_app({"TESTING": True, "SECRET_KEY": "test-session-secret", "ENCRYPTION_KEY": Fernet.generate_key().decode(), "DATABASE": old_db})
        with sqlite3.connect(old_db) as db:
            self.assertEqual(db.execute("SELECT request_limit FROM clients").fetchone()[0], 20)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM client_usage").fetchone()[0], 0)

    def test_new_client_default_is_twenty_per_day(self):
        csrf = self.login()
        self.register(csrf)
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT request_limit FROM clients").fetchone()[0], 20)

    @patch("app.requests.post")
    def test_provider_adapters(self, post):
        post.return_value = Mock()
        post.return_value.json.return_value = {"choices": [{"message": {"content": "OpenAI output"}}]}
        self.assertEqual(call_provider("openai", "gpt-4o-mini", "key", "Hi", 30), "OpenAI output")
        post.return_value.json.return_value = {"candidates": [{"content": {"parts": [{"text": "Gemini output"}]}}]}
        self.assertEqual(call_provider("gemini", "gemini-3.5-flash-lite", "key", "Hi", 30), "Gemini output")
        self.assertIn("x-goog-api-key", post.call_args.kwargs["headers"])
        call_provider("gemini", "models/gemini-3.5-flash-lite", "key", "Hi", 30)
        self.assertTrue(post.call_args.args[0].endswith("/v1beta/models/gemini-3.5-flash-lite:generateContent"))


if __name__ == "__main__":
    unittest.main()
