import sqlite3

from test_app import GatewayCase


class LandingTests(GatewayCase):
    def test_home_works_before_configuration(self):
        self.app.config["CONTACT_EMAIL"] = ""
        page = self.client.get("/")
        self.assertEqual(page.status_code, 200)
        self.assertIn(b"No models are live yet", page.data)
        self.assertNotIn(b"Starter", page.data)
        self.assertNotIn(b"mailto:", page.data)
        self.assertNotIn(b"KBZPay", page.data)
        for href in ("/portal", "/docs", "/pricing", "/login", "#access", "#models", "#faq"):
            self.assertIn(f'href="{href}"'.encode(), page.data)
        for path in ("models", "plans", "usage"):
            self.assertEqual(self.client.get("/api/v1/" + path).status_code, 401)

    def test_public_catalog_excludes_private_records_and_reflects_changes(self):
        admin = self.login()
        token = self.register(admin)
        self.configure(admin)
        self.add_model(admin, "pro", "premium", 3, 2)
        self.admin_post(admin, "plans", id=1, name="Launch bundle", price=4580, credits=75, published=1)
        self.admin_post(
            admin, "payment-methods", id=1, recipient="Private recipient", number="09999999222", enabled=1
        )
        self.app.config["CONTACT_EMAIL"] = "support@example.org"
        public = self.app.test_client()
        page = public.get("/").get_data(as_text=True)
        for value in (
            "fast",
            "pro",
            "3 paid credits",
            "Launch bundle",
            "4,580",
            "KBZPay",
            "mailto:support@example.org",
        ):
            self.assertIn(value, page)
        for value in (
            token,
            "hidden-key",
            "gpt-4o-mini",
            "api.openai.com",
            "Private recipient",
            "09999999222",
            "Professional",
            "WavePay",
        ):
            self.assertNotIn(value, page)
        self.admin_post(admin, "models", id=2, action="disable")
        self.admin_post(admin, "plans", id=1, name="Launch bundle", price=4580, credits=75)
        page = public.get("/").get_data(as_text=True)
        self.assertNotIn("3 paid credits", page)
        self.assertNotIn("Launch bundle", page)
        with sqlite3.connect(self.path) as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM request_logs").fetchone()[0], 0)

    def test_signed_in_users_keep_dashboard_redirects(self):
        admin = self.login()
        self.assertEqual(self.client.get("/").location, "/dashboard")
        customer, _ = self.customer_login(self.register(admin))
        self.assertEqual(customer.get("/").location, "/portal")
        self.client.post("/clients/1/revoke", data={"csrf": admin})
        self.assertEqual(customer.get("/").status_code, 200)
        self.assertNotIn(b"Customer dashboard", customer.get("/").data)
