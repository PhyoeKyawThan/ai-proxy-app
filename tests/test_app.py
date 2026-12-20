import os
import re
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from unittest.mock import Mock, patch

import requests

from cryptography.fernet import Fernet

from app import call_provider, create_app
from providers import PRESETS


class GatewayCase(unittest.TestCase):
    @staticmethod
    @contextmanager
    def database(path):
        # The sqlite context manager commits/rolls back but leaves the file open.
        # Close it before TemporaryDirectory removes the database on shared filesystems.
        with closing(sqlite3.connect(path)) as connection, connection:
            yield connection

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.temp.name, "test.sqlite3")
        self.app = create_app(
            {
                "TESTING": True,
                "SECRET_KEY": "test-session-secret",
                "ENCRYPTION_KEY": Fernet.generate_key().decode(),
                "DATABASE": self.path,
                "SESSION_COOKIE_SECURE": False,
            }
        )
        self.client = self.app.test_client()
        with self.database(self.path) as db:
            from werkzeug.security import generate_password_hash

            db.execute(
                "INSERT INTO admin(id, password_hash) VALUES(1, ?)",
                (generate_password_hash("test-password-123"),),
            )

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

    def admin_post(self, csrf, section, **data):
        return self.client.post("/admin/" + section, data=dict(csrf=csrf, **data), follow_redirects=True)

    def configure(self, csrf, provider=1, secret="hidden-key"):
        self.admin_post(csrf, "keys", name="Main", provider_id=provider, api_key=secret, enabled=1)
        self.add_model(csrf, "fast", "standard", 1, 1)

    def add_model(self, csrf, slug, category, cost, mid, key=1):
        self.admin_post(
            csrf,
            "models",
            name=slug,
            slug=slug,
            category=category,
            cost=cost,
            credential_id=key,
            upstream="gpt-4o-mini",
            input_limit=16000,
            output_limit=2048,
        )
        with patch("app.call_provider", return_value="OK"):
            self.assertIn(
                b"Live test succeeded", self.admin_post(csrf, "models", id=mid, action="test").data
            )
        self.assertIn(b"Model published", self.admin_post(csrf, "models", id=mid, action="publish").data)


class GatewayTests(GatewayCase):
    @patch("app.call_provider", return_value="<script>alert(1)</script>")
    def test_customer_isolation_and_shared_quota(self, provider):
        admin = self.login()
        token = self.register(admin)
        other = self.register(admin)
        self.client.post("/clients/1/limit", data={"csrf": admin, "request_limit": "2"})
        self.configure(admin)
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
        self.assertEqual(
            browser.post("/api/v1/generate", headers=auth, json={"prompt": "Hi"}).status_code, 200
        )
        blocked = browser.post("/portal/generate", data={"csrf": csrf, "prompt": "Hi"})
        self.assertEqual(blocked.status_code, 429)
        self.assertGreater(int(blocked.headers["Retry-After"]), 0)
        self.assertEqual(browser.get("/api/v1/usage", headers=auth).json["used"], 2)
        self.assertEqual(
            browser.get("/api/v1/usage", headers={"Authorization": f"Bearer {other}"}).json["used"], 0
        )
        self.client.post("/clients/1/limit", data={"csrf": admin, "request_limit": "3"})
        self.assertEqual(
            browser.post("/portal/generate", data={"csrf": csrf, "prompt": "Hi"}).status_code, 200
        )
        self.assertEqual(provider.call_count, 3)
        self.assertIn(b"3 / 3", self.client.get("/admin/customers").data)

    def test_key_replacement_revocation_and_session_expiry(self):
        admin = self.login()
        token = self.register(admin)
        self.configure(admin)
        browser, csrf = self.customer_login(token)
        with patch("app.call_provider", return_value="ok"):
            browser.post("/portal/generate", data={"csrf": csrf, "prompt": "Hi"})
        page = self.client.post("/clients/1/rotate", data={"csrf": admin})
        new_token = re.search(rb"gw_[A-Za-z0-9_-]+", page.data).group().decode()
        self.assertEqual(
            browser.get("/api/v1/usage", headers={"Authorization": f"Bearer {token}"}).status_code, 401
        )
        self.assertEqual(
            browser.get("/api/v1/usage", headers={"Authorization": f"Bearer {new_token}"}).json["used"], 1
        )
        self.assertEqual(
            browser.post("/portal/generate", data={"csrf": csrf, "prompt": "Hi"}).location, "/portal"
        )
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
        self.assertEqual(
            self.client.post("/api/v1/generate", headers=headers, json={"prompt": "Hi"}).status_code, 503
        )
        self.configure(admin)
        with patch(
            "app.call_provider", side_effect=requests.HTTPError("secret", response=Mock(status_code=404))
        ):
            page = self.admin_post(admin, "providers", id=1, action="test")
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
        self.configure(admin)
        self.client.post("/clients/1/limit", data={"csrf": admin, "request_limit": "1"})

        def submit(_):
            return (
                self.app.test_client()
                .post(
                    "/api/v1/generate", json={"prompt": "Hi"}, headers={"Authorization": f"Bearer {token}"}
                )
                .status_code
            )

        with ThreadPoolExecutor(max_workers=4) as pool:
            self.assertEqual(sorted(pool.map(submit, range(4))), [200, 429, 429, 429])
        provider.assert_called_once()

    def test_login_and_admin_protection(self):
        self.assertEqual(self.client.get("/dashboard").status_code, 302)
        self.assertEqual(self.client.post("/clients", data={"name": "X"}).status_code, 400)
        self.login()
        dashboard = self.client.get("/dashboard")
        self.assertEqual(dashboard.status_code, 200)
        for action in (b"/admin/settings", b"/admin/providers", b"/admin/keys", b"/admin/customers"):
            self.assertIn(action, dashboard.data)
        self.assertIn(b"/static/style.css", dashboard.data)

    def test_register_revoke_and_authentication(self):
        csrf = self.login()
        token = self.register(csrf)
        with self.database(self.path) as db:
            stored = db.execute("SELECT key_hash FROM clients").fetchone()[0]
            self.assertNotEqual(stored, token)
        self.assertEqual(self.client.post("/api/v1/generate", json={"prompt": "Hi"}).status_code, 401)
        self.assertEqual(
            self.client.post(
                "/api/v1/generate", json={"prompt": "Hi"}, headers={"Authorization": "Bearer wrong"}
            ).status_code,
            401,
        )
        response = self.client.post(
            "/api/v1/generate", json={"prompt": "Hi"}, headers={"Authorization": f"Bearer {token}"}
        )
        self.assertEqual(response.status_code, 503)
        self.client.post("/clients/1/revoke", data={"csrf": csrf})
        response = self.client.post(
            "/api/v1/generate", json={"prompt": "Hi"}, headers={"Authorization": f"Bearer {token}"}
        )
        self.assertEqual(response.status_code, 401)

    def test_encryption_validation_and_success(self):
        csrf = self.login()
        token = self.register(csrf)
        self.configure(csrf, secret="provider-secret")
        with self.database(self.path) as db:
            encrypted = db.execute(
                "SELECT encrypted_key FROM provider_credentials WHERE provider_id=1"
            ).fetchone()[0]
            self.assertNotIn(b"provider-secret", encrypted)
        headers = {"Authorization": f"Bearer {token}"}
        response = self.client.post("/api/v1/generate", json={"prompt": " "}, headers=headers)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json["error"]["code"], "invalid_request")
        with patch("app.call_provider", return_value="Hello!") as provider:
            response = self.client.post("/api/v1/generate", json={"prompt": "Hi"}, headers=headers)
        self.assertEqual(
            {k: response.json[k] for k in ("output", "provider", "model")},
            {"output": "Hello!", "provider": "openai", "model": "gpt-4o-mini"},
        )
        self.assertEqual(provider.call_args.args[1:], ("provider-secret", "Hi"))

    def test_gemini_selection_and_provider_errors(self):
        csrf = self.login()
        token = self.register(csrf)
        self.configure(csrf, 2, "gemini-secret")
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
        self.configure(csrf, secret="provider-secret")

        def generate(token):
            return self.client.post(
                "/api/v1/generate", json={"prompt": "Hi"}, headers={"Authorization": f"Bearer {token}"}
            )

        with patch("app.time.time", return_value=125), patch(
            "app.call_provider", return_value="Hello"
        ) as provider:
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
        with self.database(self.path) as db:
            self.assertEqual(db.execute("SELECT request_limit FROM clients WHERE id=1").fetchone()[0], 2)

    def test_existing_client_database_migrates(self):
        old_db = os.path.join(self.temp.name, "old.sqlite3")
        with self.database(old_db) as db:
            db.execute(
                "CREATE TABLE clients (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, revoked_at TEXT)"
            )
            db.execute("INSERT INTO clients(name, key_hash) VALUES('Old client', 'hash')")
            db.execute(
                "CREATE TABLE client_usage (client_id INTEGER PRIMARY KEY, window_start INTEGER NOT NULL, request_count INTEGER NOT NULL)"
            )
            db.execute("INSERT INTO client_usage VALUES(1, 0, 8)")
        create_app(
            {
                "TESTING": True,
                "SECRET_KEY": "test-session-secret",
                "ENCRYPTION_KEY": Fernet.generate_key().decode(),
                "DATABASE": old_db,
            }
        )
        with self.database(old_db) as db:
            self.assertEqual(db.execute("SELECT request_limit FROM clients").fetchone()[0], 20)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM client_usage").fetchone()[0], 0)

    def test_new_client_default_is_twenty_per_day(self):
        csrf = self.login()
        self.register(csrf)
        with self.database(self.path) as db:
            self.assertEqual(db.execute("SELECT request_limit FROM clients").fetchone()[0], 20)

    @patch("providers.post_json")
    def test_provider_adapters(self, post):
        examples = {
            "openai": {"choices": [{"message": {"content": "ok"}}]},
            "gemini": {"candidates": [{"content": {"parts": [{"text": "ok"}]}}]},
            "anthropic": {"content": [{"type": "text", "text": "ok"}]},
        }
        for kind, data in examples.items():
            _, endpoint, header, scheme = PRESETS[kind]
            route = dict(
                kind=kind,
                endpoint=endpoint,
                header=header,
                scheme=scheme,
                upstream="models/fast" if kind == "gemini" else "fast",
                output_limit=512,
                timeout=8,
            )
            post.return_value = data
            self.assertEqual(call_provider(route, "key", "Hi"), "ok")
            url, headers, payload, timeout, address = post.call_args.args
            self.assertEqual(headers[header], (scheme + " key").strip())
            self.assertEqual(url, endpoint.replace("{model}", "fast"))
            self.assertIn("512", str(payload))
            self.assertIsNone(address)


if __name__ == "__main__":
    unittest.main()
