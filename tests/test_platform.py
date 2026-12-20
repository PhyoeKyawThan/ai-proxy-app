import hashlib
import io
import json
import os
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import requests
from cryptography.fernet import Fernet
from PIL import Image

import providers
import usage
from app import create_app
from backup import backup
from storage import db, write
from test_app import GatewayCase


class PlatformTests(GatewayCase):
    def setUp(self):
        super().setUp()
        self.admin = self.login()
        self.key = self.register(self.admin)
        self.auth = {"Authorization": "Bearer " + self.key}
        self.configure(self.admin)
        self.add_model(self.admin, "pro", "premium", 3, 2)

    def credit(self, amount):
        with self.app.app_context(), write() as con:
            usage.ledger(con, 1, amount, "fixture")

    def call(self, **fields):
        return self.app.test_client().post(
            "/api/v1/generate", headers=self.auth, json={"prompt": "private input", **fields}
        )

    def account(self):
        return self.client.get("/api/v1/usage", headers=self.auth).json

    def sql(self, query, *args):
        with sqlite3.connect(self.path) as con:
            return con.execute(query, args).fetchall()

    def test_backup_is_private_readable_and_preserves_prior_state(self):
        destination = backup(self.path, self.temp.name)
        self.assertEqual(destination.stat().st_mode & 0o777, 0o600)
        self.credit(3)
        with sqlite3.connect(destination) as con:
            self.assertEqual(con.execute("SELECT balance FROM credit_accounts").fetchone()[0], 0)
            self.assertEqual(con.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        with self.assertRaises(FileNotFoundError):
            backup(os.path.join(self.temp.name, "missing.sqlite"), self.temp.name)

    def test_public_api_and_errors(self):
        for path in ("models", "plans", "usage"):
            self.assertEqual(self.client.get("/api/v1/" + path).status_code, 401)
        r = self.client.get("/api/v1/models", headers=self.auth)
        self.assertNotIn(b"hidden-key", r.data)
        self.assertNotIn(b"api.openai.com", r.data)
        self.assertEqual([m["id"] for m in r.json["models"]], ["fast", "pro"])
        self.assertTrue(r.json["models"][0]["default"])
        self.assertEqual(self.client.get("/api/v1/plans", headers=self.auth).json["plans"], [])
        for values, status in [
            ({"model": None}, 400),
            ({"model": "bogus"}, 404),
            ({"prompt": "a" * 16001}, 400),
            ({"model": []}, 400),
            ({"prompt": "x" * 70000}, 413),
        ]:
            self.assertEqual(self.call(**values).status_code, status)
        r = self.call(model="pro")
        self.assertEqual(r.status_code, 402)
        self.assertEqual(r.json["error"]["required"], 3)
        self.assertEqual(r.json["error"]["available"], 0)
        self.assertEqual(self.sql("SELECT id FROM request_logs"), [])
        self.assertEqual(self.account()["remaining"], 20)

    @patch("app.call_provider", return_value="private output")
    def test_selection_free_first_paid_cost_and_history(self, provider):
        self.credit(5)
        self.client.post("/clients/1/limit", data={"csrf": self.admin, "request_limit": "1"})
        self.assertEqual(
            self.call(model="pro").json["billing"],
            dict(source="paid", credits_used=3, credits_remaining=2, free_remaining=1),
        )
        self.assertEqual(self.call().json["billing"]["source"], "free")
        self.assertEqual(self.call(model="fast").json["billing"]["credits_remaining"], 1)
        browser, csrf = self.customer_login(self.key)
        stale = browser.post(
            "/portal/generate", data=dict(csrf=csrf, model="fast", quote="fast:1:0", prompt="Hi")
        )
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(self.account()["paid_credits"], 1)
        self.assertEqual(self.call().json["billing"]["credits_remaining"], 0)
        self.assertEqual(self.call().status_code, 429)
        self.assertEqual(provider.call_count, 4)
        self.assertIn(b"pro", browser.get("/portal/history").data)
        other, _ = self.customer_login(self.register(self.admin))
        self.assertIn(b"No requests yet", other.get("/portal/history").data)
        self.assertNotIn("private", str(self.sql("SELECT * FROM request_logs")))

    def test_playground_charges_only_the_displayed_price(self):
        self.credit(4)
        browser, csrf = self.customer_login(self.key)
        page = browser.get("/portal/playground?model=pro")
        self.assertIn(b"pro:1:3", page.data)
        with patch("app.call_provider", return_value="text") as provider:
            data = dict(prompt="Hello", model="pro", csrf=csrf, quote="pro:1:3")
            self.assertEqual(browser.post("/portal/generate", data=data).status_code, 200)
            self.assertEqual(self.account()["paid_credits"], 1)
            self.assertEqual(browser.post("/portal/generate", data=data).status_code, 402)
            provider.assert_called_once()
        self.assertEqual(self.account()["remaining"], 20)

    def test_paid_errors_refund_once_and_abandoned_requests_recovered(self):
        self.credit(3)
        for exc, status in [(requests.Timeout(), 504), (ValueError("bad"), 502)]:
            with patch("app.call_provider", side_effect=exc):
                self.assertEqual(self.call(model="pro").status_code, status)
            self.assertEqual(self.account()["paid_credits"], 3)
        with self.app.app_context():
            client = db().execute("SELECT * FROM clients WHERE id=1").fetchone()
            model = db().execute(providers.ROUTES + " WHERE m.id=2").fetchone()
            with write() as con:
                rid = usage.reserve(con, client, model, "api")
                con.execute("UPDATE request_logs SET started=0 WHERE id=?", (rid,))
                con.execute("UPDATE ai_models SET cost=5 WHERE id=2")
            self.assertEqual(usage.recover(), 1)
            self.assertEqual(usage.recover(), 0)
            with self.assertRaises(usage.GatewayError):
                usage.finish(rid, "success", 100)
        self.assertEqual(self.account()["paid_credits"], 3)
        self.assertEqual(self.sql("SELECT delta FROM credit_ledger WHERE kind='release'"), [(3,)] * 3)
        self.assertEqual(self.sql("SELECT * FROM credit_reservations"), [])

    @patch("app.call_provider", return_value="ok")
    def test_no_concurrent_paid_overspend(self, provider):
        self.credit(3)
        with ThreadPoolExecutor(max_workers=6) as pool:
            results = sorted(pool.map(lambda n: self.call(model="pro").status_code, range(6)))
        self.assertEqual(results, [200] + [402] * 5)
        provider.assert_called_once()
        self.assertEqual(self.account()["paid_credits"], 0)

    def test_revision_gate_service_binding_and_fallback(self):
        self.add_model(self.admin, "other", "standard", 1, 3)
        self.admin_post(self.admin, "models", id=1, action="disable")
        self.assertEqual(self.account()["model_id"], "other")
        self.assertEqual(self.call(model="fast").status_code, 404)
        self.admin_post(
            self.admin,
            "providers",
            id=1,
            name="OpenAI",
            kind="openai",
            endpoint="https://example.com/changed",
            header="Authorization",
            timeout=12,
            enabled=1,
        )
        self.assertEqual(
            self.sql("SELECT endpoint FROM providers WHERE id=1")[0][0], providers.PRESETS["openai"][1]
        )
        self.admin_post(self.admin, "keys", id=1, name="Main", api_key="changed", provider_id=1, enabled=1)
        self.assertFalse(self.account()["configured"])
        self.admin_post(self.admin, "models", id=1, action="publish")
        self.assertEqual(self.call(model="fast").status_code, 404)
        with patch("app.call_provider", side_effect=requests.Timeout()):
            self.admin_post(self.admin, "models", id=1, action="test")
        self.assertEqual(self.sql("SELECT tested_at FROM ai_models"), [(None,)] * 3)
        with patch("app.call_provider", return_value="ok") as provider:
            self.admin_post(self.admin, "keys", id=1, action="test")
            self.assertEqual(provider.call_args.args[1], "changed")
        self.admin_post(self.admin, "models", id=1, action="publish")
        self.assertEqual(self.account()["model_id"], "fast")

    def wallet(self):
        self.admin_post(self.admin, "plans", id=1, name="Starter", credits=100, price=2500, published=1)
        qr = io.BytesIO()
        Image.new("RGB", (5, 5), "blue").save(qr, "PNG")
        qr.seek(0)
        self.admin_post(
            self.admin,
            "payment-methods",
            id=2,
            recipient="Merchant",
            number="09123456789",
            image=(qr, "qr.png"),
            enabled=1,
        )
        self.assertEqual(
            self.client.get("/api/v1/plans", headers=self.auth).json["plans"][0]["price"], 2500
        )
        return self.customer_login(self.key)

    def checkout(self, browser, csrf):
        return browser.post("/portal/checkout/1", data=dict(csrf=csrf, wallet=2, offer="2500:100")).location

    def test_order_snapshot_isolation_approval_and_reference_uniqueness(self):
        browser, csrf = self.wallet()
        other, csrf2 = self.customer_login(self.register(self.admin))
        path = self.checkout(browser, csrf)
        other_path = self.checkout(other, csrf2)
        oid = path.split("/")[-1]
        self.admin_post(self.admin, "plans", id=1, name="New", price=900, credits=1, published=1)
        self.admin_post(
            self.admin,
            "payment-methods",
            id=2,
            recipient="Changed",
            number="09234343434",
            remove_image=1,
            enabled=1,
        )
        self.assertEqual(self.checkout(browser, csrf), "/pricing")
        self.assertIn(b"Merchant", browser.get(path).data)
        self.assertEqual(browser.get(path + "/qr").mimetype, "image/png")
        self.assertEqual(other.get(path).status_code, 404)
        self.assertEqual(other.get(path + "/qr").status_code, 404)
        self.assertEqual(other.post(path, data=dict(csrf=csrf2, reference="ABCDEFG")).status_code, 404)
        self.assertNotIn(oid.encode(), other.get("/portal/billing").data)
        self.assertEqual(browser.get("/admin/payments").location, "/login")
        browser.post(path, data=dict(csrf=csrf, reference="!"))
        self.assertEqual(self.sql("SELECT status FROM payment_orders WHERE id=?", oid), [("unpaid",)])
        browser.post(path, data=dict(csrf=csrf, reference="abc123456"))
        other.post(other_path, data=dict(csrf=csrf2, reference="ABC123456"))
        self.assertEqual(self.sql("SELECT COUNT(*) FROM payment_orders WHERE status='pending'"), [(1,)])
        self.assertNotIn(b"ABC123456", browser.get(path).data)
        self.assertIn(b"3456", browser.get("/portal/billing").data)
        self.admin_post(self.admin, "payments", id=oid, action="approve")
        self.assertEqual(self.account()["paid_credits"], 0)

        def approve(_):
            agent = self.app.test_client()
            with agent.session_transaction() as session:
                session.update(admin=True, csrf="token")
            return agent.post(
                "/admin/payments", data=dict(csrf="token", id=oid, action="approve", verified=1)
            ).status_code

        with ThreadPoolExecutor(max_workers=4) as pool:
            self.assertEqual(list(pool.map(approve, range(4))), [303] * 4)
        self.assertEqual(self.account()["paid_credits"], 100)
        self.assertEqual(self.sql("SELECT delta FROM credit_ledger WHERE order_id=?", oid), [(100,)])
        self.assertEqual(self.sql("SELECT price FROM payment_orders WHERE id=?", oid), [(2500,)])
        self.assertIn(b"2,500", self.client.get("/dashboard").data)

    def test_rejection_and_rollback(self):
        browser, csrf = self.wallet()
        path = self.checkout(browser, csrf)
        oid = path.split("/")[-1]
        browser.post(path, data=dict(csrf=csrf, reference="REF2026"))
        with patch("commerce.usage.ledger", side_effect=sqlite3.IntegrityError()):
            self.admin_post(self.admin, "payments", id=oid, action="approve", verified=1)
        self.admin_post(self.admin, "payments", id=oid, action="reject")
        self.assertEqual(self.sql("SELECT status FROM payment_orders"), [("pending",)])
        self.admin_post(self.admin, "payments", id=oid, action="reject", reason="No transfer found")
        self.assertIn(b"No transfer found", browser.get(path).data)
        self.assertEqual(self.account()["paid_credits"], 0)

    @patch("providers.socket.getaddrinfo", return_value=[(None, None, None, None, ("93.184.216.34", 443))])
    @patch("providers.post_json", return_value={"items": [{"text": "custom result"}]})
    def test_custom_service_end_to_end(self, post, lookup):
        self.admin_post(
            self.admin,
            "providers",
            name="My service",
            kind="custom",
            endpoint="https://example.com/text",
            header="X-Key",
            scheme="",
            enabled=1,
            timeout=20,
            response_path="items.0.text",
            template=json.dumps(dict(engine="{model}", limit="{max_tokens}", data=["{prompt}"])),
        )
        self.admin_post(
            self.admin, "keys", provider_id=4, name="Service key", api_key="custom-token", enabled=1
        )
        self.admin_post(
            self.admin,
            "models",
            slug="mine",
            name="Custom",
            upstream="text",
            credential_id=2,
            input_limit=200,
            output_limit=42,
            category="standard",
            cost=1,
        )
        self.admin_post(self.admin, "models", id=3, action="test")
        self.admin_post(self.admin, "models", id=3, action="publish")
        prompt = 'Hello "}, {model}'
        self.assertEqual(self.call(model="mine", prompt=prompt).json["output"], "custom result")
        self.assertEqual(
            post.call_args.args[1:],
            (
                {"X-Key": "custom-token"},
                {"engine": "text", "limit": 42, "data": [prompt]},
                20,
                "93.184.216.34",
            ),
        )
        lookup.return_value = [(None, None, None, None, ("127.0.0.1", 443))]
        self.assertEqual(self.call(model="mine").status_code, 502)
        self.assertEqual(post.call_count, 2)

    def test_block_unsafe_service_configs(self):
        for url in (
            "http://example.com",
            "https://user@example.com",
            "https://127.0.0.1",
            "https://169.254.169.254",
            "https://localhost",
            "https://example.com:22",
        ):
            with self.assertRaises(ValueError):
                providers.validate_endpoint(url, "custom")
        with self.assertRaises(ValueError):
            providers.validate_template('{"input":"{{ code() }}","limit":"{max_tokens}"}', "text")
        with self.assertRaises(ValueError):
            providers.check_header("Host", "Bearer")
        with patch("providers.urllib3.HTTPSConnectionPool") as pool:
            pool.return_value.urlopen.return_value.__enter__.return_value.status = 302
            with self.assertRaises(requests.HTTPError):
                providers.post_json("https://example.com/ai", {}, {}, 5, "93.184.216.34")
            self.assertFalse(pool.return_value.urlopen.call_args.kwargs["redirect"])
            self.assertEqual(pool.return_value.urlopen.call_count, 1)

    def test_v2_upgrade_keeps_key_daily_usage_and_default(self):
        path = os.path.join(self.temp.name, "migration.sqlite3")
        cipher = Fernet(self.app.config["ENCRYPTION_KEY"].encode())
        encrypted = cipher.encrypt(b"old-key")
        with sqlite3.connect(path) as con:
            con.executescript("""PRAGMA user_version=2;
                CREATE TABLE provider_keys(provider TEXT PRIMARY KEY,encrypted_key BLOB);
                CREATE TABLE settings(id INTEGER PRIMARY KEY,provider TEXT,model TEXT);
                INSERT INTO settings VALUES(1,'gemini','models/gemini-old');
                CREATE TABLE clients(id INTEGER PRIMARY KEY,name TEXT,key_hash TEXT,created_at TEXT,
                                     revoked_at TEXT,request_limit INTEGER);
                CREATE TABLE client_usage(client_id INTEGER PRIMARY KEY,window_start INTEGER,request_count INTEGER);
            """)
            con.execute("INSERT INTO provider_keys VALUES('gemini',?)", (encrypted,))
            con.execute(
                "INSERT INTO clients VALUES(1,'Existing',?,NULL,NULL,42)",
                (hashlib.sha256(self.key.encode()).hexdigest(),),
            )
            con.execute("INSERT INTO client_usage VALUES(1,?,10)", (int(time.time()) // 86400 * 86400,))
        config = dict(self.app.config, DATABASE=path)
        create_app(config)
        old = create_app(config).test_client()
        self.assertEqual(old.get("/api/v1/usage", headers=self.auth).json["remaining"], 32)
        with patch("app.call_provider", return_value="ok") as provider:
            r = old.post("/api/v1/generate", headers=self.auth, json={"prompt": "Hi"})
            self.assertEqual(provider.call_args.args[1], "old-key")
            self.assertEqual(r.json["model"], "models/gemini-old")
            self.assertEqual(r.json["billing"]["free_remaining"], 31)
        with sqlite3.connect(path) as con:
            self.assertEqual(
                con.execute("SELECT encrypted_key FROM provider_credentials").fetchone()[0], encrypted
            )
            self.assertEqual(con.execute("SELECT count(*) FROM pricing_plans").fetchone()[0], 3)
