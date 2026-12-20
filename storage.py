"""Schema upgrades run once, under the SQLite writer lock."""

import sqlite3
from contextlib import contextmanager

from flask import current_app, g


def db():
    if "db" not in g:
        g.db = sqlite3.connect(current_app.config["DATABASE"], timeout=10)
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys=ON")
    return g.db


@contextmanager
def write():
    with db() as con:
        con.execute("BEGIN IMMEDIATE")
        yield con


def migrate():
    con = db()
    if con.execute("PRAGMA user_version").fetchone()[0] >= 3:
        return
    with con:
        con.executescript("""
            BEGIN IMMEDIATE;
            CREATE TABLE IF NOT EXISTS admin(id INTEGER PRIMARY KEY CHECK(id=1), password_hash TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS clients(
                id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, revoked_at TEXT,
                request_limit INTEGER NOT NULL DEFAULT 20
            );
            CREATE TABLE IF NOT EXISTS client_usage(
                client_id INTEGER PRIMARY KEY REFERENCES clients(id),
                window_start INTEGER NOT NULL, request_count INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS platform(
                id INTEGER PRIMARY KEY CHECK(id=1), daily_default INTEGER NOT NULL DEFAULT 20
            );
            CREATE TABLE IF NOT EXISTS images(id INTEGER PRIMARY KEY, png BLOB NOT NULL);
            CREATE TABLE IF NOT EXISTS providers(
                id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL COLLATE NOCASE,
                kind TEXT NOT NULL, endpoint TEXT NOT NULL, header TEXT NOT NULL, scheme TEXT NOT NULL,
                timeout INTEGER NOT NULL DEFAULT 30, enabled INTEGER NOT NULL DEFAULT 1,
                template TEXT, response_path TEXT, logo_id INTEGER REFERENCES images(id)
            );
            CREATE TABLE IF NOT EXISTS provider_credentials(
                id INTEGER PRIMARY KEY, provider_id INTEGER NOT NULL REFERENCES providers(id),
                name TEXT NOT NULL, encrypted_key BLOB NOT NULL, enabled INTEGER NOT NULL DEFAULT 1,
                UNIQUE(provider_id, name)
            );
            CREATE TABLE IF NOT EXISTS ai_models(
                id INTEGER PRIMARY KEY, slug TEXT UNIQUE NOT NULL, name TEXT NOT NULL,
                credential_id INTEGER NOT NULL REFERENCES provider_credentials(id),
                upstream TEXT NOT NULL, description TEXT NOT NULL DEFAULT '',
                category TEXT NOT NULL CHECK(category IN ('standard','premium')),
                cost INTEGER NOT NULL CHECK(cost>0 AND (category='premium' OR cost=1)),
                input_limit INTEGER NOT NULL DEFAULT 16000, output_limit INTEGER NOT NULL DEFAULT 2048,
                revision INTEGER NOT NULL DEFAULT 1, tested_at TEXT, published INTEGER NOT NULL DEFAULT 0,
                is_default INTEGER NOT NULL DEFAULT 0 CHECK(is_default=0 OR (category='standard' AND published=1))
            );
            CREATE UNIQUE INDEX IF NOT EXISTS one_default ON ai_models(is_default) WHERE is_default=1;
            CREATE TABLE IF NOT EXISTS pricing_plans(
                id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL, credits INTEGER NOT NULL CHECK(credits>0),
                price INTEGER NOT NULL DEFAULT 0 CHECK(price>=0), published INTEGER NOT NULL DEFAULT 0,
                CHECK(published=0 OR price>0)
            );
            CREATE TABLE IF NOT EXISTS payment_methods(
                id INTEGER PRIMARY KEY, wallet TEXT UNIQUE NOT NULL, recipient TEXT, number TEXT,
                instructions TEXT, qr_id INTEGER REFERENCES images(id), enabled INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS payment_orders(
                id TEXT PRIMARY KEY, client_id INTEGER NOT NULL REFERENCES clients(id),
                plan_id INTEGER NOT NULL REFERENCES pricing_plans(id), plan_name TEXT NOT NULL,
                price INTEGER NOT NULL CHECK(price>0), credits INTEGER NOT NULL CHECK(credits>0),
                wallet TEXT NOT NULL, recipient TEXT NOT NULL, number TEXT NOT NULL, instructions TEXT,
                qr_id INTEGER REFERENCES images(id), reference TEXT,
                status TEXT NOT NULL DEFAULT 'unpaid' CHECK(status IN ('unpaid','pending','approved','rejected')),
                reason TEXT, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, submitted_at TEXT, reviewed_at TEXT
            );
            CREATE UNIQUE INDEX IF NOT EXISTS payment_once ON payment_orders(wallet,reference)
                WHERE status IN ('approved','pending');
            CREATE INDEX IF NOT EXISTS orders_by_client ON payment_orders(client_id,created_at);
            CREATE TABLE IF NOT EXISTS credit_accounts(
                client_id INTEGER PRIMARY KEY REFERENCES clients(id), balance INTEGER NOT NULL DEFAULT 0 CHECK(balance>=0)
            );
            CREATE TRIGGER IF NOT EXISTS new_balance AFTER INSERT ON clients BEGIN
              INSERT INTO credit_accounts(client_id) VALUES(NEW.id);
            END;
            CREATE TABLE IF NOT EXISTS request_logs(
                id INTEGER PRIMARY KEY, client_id INTEGER NOT NULL REFERENCES clients(id),
                model_id TEXT NOT NULL, provider TEXT NOT NULL, source TEXT NOT NULL,
                cost INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
                started INTEGER NOT NULL, duration_ms INTEGER, channel TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS requests_by_client ON request_logs(client_id,id);
            CREATE INDEX IF NOT EXISTS pending_calls ON request_logs(started) WHERE status='pending';
            CREATE TABLE IF NOT EXISTS credit_reservations(
                request_id INTEGER PRIMARY KEY REFERENCES request_logs(id),
                client_id INTEGER NOT NULL REFERENCES clients(id), amount INTEGER NOT NULL CHECK(amount>0),
                expires INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS reservation_expiry ON credit_reservations(expires);
            CREATE TABLE IF NOT EXISTS credit_ledger(
                id INTEGER PRIMARY KEY, client_id INTEGER NOT NULL REFERENCES clients(id),
                kind TEXT NOT NULL, delta INTEGER NOT NULL, balance INTEGER NOT NULL,
                order_id TEXT UNIQUE REFERENCES payment_orders(id), request_id INTEGER REFERENCES request_logs(id),
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, UNIQUE(request_id,kind)
            );
            CREATE INDEX IF NOT EXISTS ledger_by_client ON credit_ledger(client_id,id);
        """)
        version = con.execute("PRAGMA user_version").fetchone()[0]
        if version >= 3:  # Another worker finished migration while we waited.
            return
        if "request_limit" not in {r["name"] for r in con.execute("PRAGMA table_info(clients)")}:
            con.execute("ALTER TABLE clients ADD COLUMN request_limit INTEGER NOT NULL DEFAULT 20")
        if version < 2:
            con.execute("DELETE FROM client_usage")  # Pre-v2 counts were per minute.
        con.execute("INSERT INTO platform(id) VALUES(1)")
        con.execute("INSERT INTO credit_accounts(client_id) SELECT id FROM clients")
        con.executemany(
            "INSERT INTO pricing_plans(name,credits) VALUES(?,?)",
            [("Starter", 100), ("Professional", 500), ("Business", 1000)],
        )
        con.execute("INSERT INTO payment_methods(wallet) VALUES('KBZPay'),('WavePay')")
        from providers import PRESETS

        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        active = (
            con.execute("SELECT * FROM settings WHERE id=1").fetchone() if "settings" in tables else None
        )
        for kind, (name, endpoint, header, scheme) in PRESETS.items():
            pid = con.execute(
                """INSERT INTO providers(name,kind,endpoint,header,scheme)
                                 VALUES(?,?,?,?,?)""",
                (name, kind, endpoint, header, scheme),
            ).lastrowid
            if "provider_keys" not in tables:
                continue
            old = con.execute(
                "SELECT encrypted_key FROM provider_keys WHERE provider=?", (kind,)
            ).fetchone()
            if old:
                cid = con.execute(
                    """INSERT INTO provider_credentials(provider_id,name,encrypted_key)
                                     VALUES(?,?,?)""",
                    (pid, name + " Main", old[0]),
                ).lastrowid
                if active and active["provider"] == kind:
                    con.execute(
                        """INSERT INTO ai_models(slug,name,credential_id,upstream,category,cost,published,is_default)
                                   VALUES(?,?,?,?,'standard',1,1,1)""",
                        (kind + "-default", name + " Default", cid, active["model"]),
                    )
        # One source of truth for encrypted keys after the upgrade.
        con.execute("DROP TABLE IF EXISTS provider_keys")
        con.execute("DROP TABLE IF EXISTS settings")
        con.execute("PRAGMA user_version=3")
