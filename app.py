import hashlib
import hmac
import os
import secrets
import sqlite3
import time
from functools import wraps
from pathlib import Path

import requests
from cryptography.fernet import Fernet, InvalidToken
from flask import Flask, flash, g, jsonify, redirect, render_template, request, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash

import usage


DEFAULT_MODELS = {"openai": "gpt-4o-mini", "gemini": "gemini-3.5-flash-lite"}
MAX_PROMPT = 16000
DEFAULT_REQUEST_LIMIT = 20
MAX_REQUEST_LIMIT = 10000
CUSTOMER_SESSION_SECONDS = 8 * 3600


def parse_request_limit(value):
    try:
        limit = int(value)
    except (TypeError, ValueError):
        return None
    return limit if 1 <= limit <= MAX_REQUEST_LIMIT else None


class GatewayError(Exception):
    def __init__(self, code, message, status, *, retry_after=None, hint=None):
        super().__init__(message)
        self.code, self.status = code, status
        self.retry_after, self.hint = retry_after, hint


def create_app(test_config=None):
    app = Flask(__name__, instance_relative_config=True)
    app.config.update(
        SECRET_KEY=os.environ.get("FLASK_SECRET_KEY"),
        ENCRYPTION_KEY=os.environ.get("ENCRYPTION_KEY"),
        DATABASE=os.environ.get("DATABASE_PATH", str(Path(app.instance_path) / "gateway.sqlite3")),
        PROVIDER_TIMEOUT=30,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=os.environ.get("COOKIE_SECURE", "1") == "1",
        MAX_CONTENT_LENGTH=64 * 1024,
    )
    if test_config:
        app.config.update(test_config)
    if not app.config["SECRET_KEY"] or not app.config["ENCRYPTION_KEY"]:
        raise RuntimeError("Set FLASK_SECRET_KEY and ENCRYPTION_KEY before starting the app")
    try:
        cipher = Fernet(app.config["ENCRYPTION_KEY"].encode())
    except (ValueError, TypeError) as exc:
        raise RuntimeError("ENCRYPTION_KEY must be a Fernet key") from exc
    Path(app.config["DATABASE"]).parent.mkdir(parents=True, exist_ok=True)

    def db():
        if "db" not in g:
            g.db = sqlite3.connect(app.config["DATABASE"], timeout=10)
            g.db.row_factory = sqlite3.Row
            g.db.execute("PRAGMA foreign_keys=ON")
        return g.db

    @app.teardown_appcontext
    def close_db(_error):
        connection = g.pop("db", None)
        if connection is not None:
            connection.close()

    with app.app_context():
        db().executescript("""
            CREATE TABLE IF NOT EXISTS admin (id INTEGER PRIMARY KEY CHECK(id = 1), password_hash TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS provider_keys (provider TEXT PRIMARY KEY, encrypted_key BLOB NOT NULL);
            CREATE TABLE IF NOT EXISTS settings (id INTEGER PRIMARY KEY CHECK(id = 1), provider TEXT NOT NULL, model TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS clients (
                id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL,
                key_hash TEXT NOT NULL UNIQUE, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                revoked_at TEXT, request_limit INTEGER NOT NULL DEFAULT 20
            );
            CREATE TABLE IF NOT EXISTS client_usage (
                client_id INTEGER PRIMARY KEY REFERENCES clients(id) ON DELETE CASCADE,
                window_start INTEGER NOT NULL, request_count INTEGER NOT NULL
            );
            INSERT OR IGNORE INTO settings(id, provider, model) VALUES (1, 'openai', 'gpt-4o-mini');
        """)
        if "request_limit" not in {row["name"] for row in db().execute("PRAGMA table_info(clients)")}:
            db().execute("ALTER TABLE clients ADD COLUMN request_limit INTEGER NOT NULL DEFAULT 20")
        if db().execute("PRAGMA user_version").fetchone()[0] < 2:
            db().execute("DELETE FROM client_usage")
            db().execute("PRAGMA user_version=2")
        db().commit()

    @app.cli.command("set-admin-password")
    def set_admin_password():
        import getpass
        password = getpass.getpass("New admin password: ")
        confirm = getpass.getpass("Confirm password: ")
        if len(password) < 12 or password != confirm:
            raise SystemExit("Passwords must match and contain at least 12 characters")
        db().execute("INSERT INTO admin(id, password_hash) VALUES(1, ?) ON CONFLICT(id) DO UPDATE SET password_hash=excluded.password_hash", (generate_password_hash(password),))
        db().commit()
        print("Admin password saved")

    def admin_required(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            if not session.get("admin"):
                return redirect(url_for("login"))
            return view(*args, **kwargs)
        return wrapped

    def csrf_valid():
        return bool(session.get("csrf")) and secrets.compare_digest(session["csrf"].encode(), request.form.get("csrf", "").encode())

    @app.before_request
    def csrf_guard():
        if request.method == "POST" and request.endpoint != "generate" and not csrf_valid():
            return "Invalid form token", 400

    @app.after_request
    def protect_pages(response):
        if request.endpoint != "static":
            response.headers["Cache-Control"] = "no-store"
            response.headers["X-Frame-Options"] = "DENY"
            response.headers["Referrer-Policy"] = "no-referrer"
            response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @app.route("/")
    def index():
        return redirect(url_for("dashboard" if session.get("admin") else "portal"))

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if "csrf" not in session:
            session["csrf"] = secrets.token_urlsafe(32)
        if request.method == "POST":
            row = db().execute("SELECT password_hash FROM admin WHERE id=1").fetchone()
            if row and check_password_hash(row["password_hash"], request.form.get("password", "")):
                session.clear()
                session["admin"] = True
                session["csrf"] = secrets.token_urlsafe(32)
                return redirect(url_for("dashboard"))
            flash("Invalid password or admin account not initialized.", "error")
        return render_template("login.html")

    @app.post("/logout")
    @admin_required
    def logout():
        session.clear()
        return redirect(url_for("login"))

    @app.get("/dashboard")
    @admin_required
    def dashboard():
        settings = db().execute("SELECT provider, model FROM settings WHERE id=1").fetchone()
        configured = {r["provider"] for r in db().execute("SELECT provider FROM provider_keys")}
        now = int(time.time())
        clients = db().execute("""
            SELECT c.id, c.name, c.created_at, c.revoked_at, c.request_limit,
                   COALESCE(u.request_count, 0) AS used
            FROM clients c LEFT JOIN client_usage u
              ON u.client_id = c.id AND u.window_start = ?
            ORDER BY c.id DESC
        """, (now - now % usage.DAY,)).fetchall()
        active_client_count = sum(client["revoked_at"] is None for client in clients)
        return render_template("dashboard.html", settings=settings, configured=configured, clients=clients, active_client_count=active_client_count)

    @app.post("/providers/<provider>")
    @admin_required
    def save_provider(provider):
        if provider not in DEFAULT_MODELS:
            return "Unknown provider", 404
        key = request.form.get("api_key", "").strip()
        if not key or len(key) > 4096:
            flash("Enter a valid provider API key.", "error")
        else:
            db().execute("INSERT INTO provider_keys(provider, encrypted_key) VALUES(?, ?) ON CONFLICT(provider) DO UPDATE SET encrypted_key=excluded.encrypted_key", (provider, cipher.encrypt(key.encode())))
            db().commit()
            flash(f"{provider.title()} key saved.", "success")
        return redirect(url_for("dashboard"))

    @app.post("/settings")
    @admin_required
    def save_settings():
        provider = request.form.get("provider", "")
        model = request.form.get("model", "").strip()
        if provider == "gemini":
            model = model.removeprefix("models/")
        if provider not in DEFAULT_MODELS or not model or len(model) > 100 or any(c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-/" for c in model):
            flash("Choose a provider and enter a valid model ID.", "error")
        else:
            db().execute("UPDATE settings SET provider=?, model=? WHERE id=1", (provider, model))
            db().commit()
            flash("Active provider and model updated.", "success")
        return redirect(url_for("dashboard"))

    @app.post("/clients")
    @admin_required
    def register_client():
        name = request.form.get("name", "").strip()
        limit = parse_request_limit(request.form.get("request_limit", str(DEFAULT_REQUEST_LIMIT)))
        if not name or len(name) > 100:
            flash("Client name must be 1 to 100 characters.", "error")
            return redirect(url_for("dashboard"))
        if limit is None:
            flash("Daily limit must be 1 to 10,000 requests.", "error")
            return redirect(url_for("dashboard"))
        token = "gw_" + secrets.token_urlsafe(32)
        db().execute("INSERT INTO clients(name, key_hash, request_limit) VALUES(?, ?, ?)", (name, hashlib.sha256(token.encode()).hexdigest(), limit))
        db().commit()
        return render_template("issued_key.html", name=name, token=token)

    @app.post("/clients/<int:client_id>/rotate")
    @admin_required
    def rotate_client(client_id):
        token = "gw_" + secrets.token_urlsafe(32)
        with db() as connection:
            result = connection.execute(
                "UPDATE clients SET key_hash=? WHERE id=? AND revoked_at IS NULL",
                (hashlib.sha256(token.encode()).hexdigest(), client_id),
            )
            if not result.rowcount:
                flash("Active client not found.", "error")
                return redirect(url_for("dashboard"))
            name = connection.execute("SELECT name FROM clients WHERE id=?", (client_id,)).fetchone()["name"]
        return render_template("issued_key.html", name=name, token=token, rotated=True)

    @app.post("/clients/<int:client_id>/revoke")
    @admin_required
    def revoke_client(client_id):
        db().execute("UPDATE clients SET revoked_at=CURRENT_TIMESTAMP WHERE id=? AND revoked_at IS NULL", (client_id,))
        db().commit()
        flash("Client key revoked.", "success")
        return redirect(url_for("dashboard"))

    @app.post("/clients/<int:client_id>/limit")
    @admin_required
    def update_client_limit(client_id):
        limit = parse_request_limit(request.form.get("request_limit", ""))
        if limit is None:
            flash("Daily limit must be 1 to 10,000 requests.", "error")
        else:
            result = db().execute("UPDATE clients SET request_limit=? WHERE id=? AND revoked_at IS NULL", (limit, client_id))
            db().commit()
            flash("Request limit updated." if result.rowcount else "Active client not found.", "success" if result.rowcount else "error")
        return redirect(url_for("dashboard"))

    def lookup_key(token):
        if not token:
            return None
        return db().execute(
            "SELECT id, key_hash FROM clients WHERE key_hash=? AND revoked_at IS NULL",
            (hashlib.sha256(token.encode()).hexdigest(),),
        ).fetchone()

    def session_tag(client):
        # A signed Flask cookie is readable. Bind it to this key without
        # putting either the bearer key or its database hash in the cookie.
        secret = app.secret_key.encode() if isinstance(app.secret_key, str) else app.secret_key
        return hmac.digest(secret, client["key_hash"].encode(), "sha256").hex()

    def signed_in_client():
        if "customer_id" not in session:
            return None
        client = db().execute(
            "SELECT id, key_hash FROM clients WHERE id=? AND revoked_at IS NULL",
            (session["customer_id"],),
        ).fetchone()
        if (client and session.get("expires", 0) > time.time()
                and secrets.compare_digest(session_tag(client), session.get("tag", ""))):
            return client
        session.clear()
        return None

    def api_client():
        scheme, _, token = request.headers.get("Authorization", "").partition(" ")
        client = lookup_key(token.strip()) if scheme.lower() == "bearer" else None
        if not client:
            raise GatewayError("unauthorized", "A valid client API key is required", 401)
        return client

    def run_prompt(prompt, *, client):
        if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > MAX_PROMPT:
            raise GatewayError("invalid_request", f"prompt must be a non-empty string of at most {MAX_PROMPT} characters", 400)
        row = db().execute("""
            SELECT s.provider, s.model, k.encrypted_key FROM settings s
            LEFT JOIN provider_keys k ON k.provider = s.provider WHERE s.id=1
        """).fetchone()
        provider, model = row["provider"], row["model"]
        if not row["encrypted_key"]:
            raise GatewayError("provider_unavailable", "Active provider is not configured", 503)
        try:
            key = cipher.decrypt(row["encrypted_key"]).decode()
        except (InvalidToken, UnicodeDecodeError):
            raise GatewayError("provider_unavailable", "Provider key cannot be decrypted", 503) from None

        # Only the admin's fixed test prompt runs without a customer.
        if client is not None:
            delay = usage.reserve(db(), client, time.time)
            if delay is None:
                raise GatewayError("unauthorized", "A valid client API key is required", 401)
            if delay:
                raise GatewayError("rate_limit_exceeded", "Daily limit reached. Try again at midnight UTC.", 429, retry_after=delay)
        try:
            output = call_provider(provider, model, key, prompt, app.config["PROVIDER_TIMEOUT"])
        except requests.Timeout:
            app.logger.warning("Provider timeout: provider=%s", provider)
            raise GatewayError("provider_timeout", "AI provider timed out", 504) from None
        except requests.HTTPError as exc:
            status = exc.response.status_code if exc.response is not None else "unknown"
            app.logger.warning("Provider HTTP error: provider=%s status=%s", provider, status)
            hint = {
                400: "Check the model ID and request format.",
                401: "Check the provider key.", 403: "Check provider permissions and network access.",
                404: "Check the model ID and whether the account has access.",
                429: "Check provider rate limits and available quota.",
            }.get(status, "Check the provider status and account settings.")
            raise GatewayError("provider_error", "AI provider request failed", 502,
                               hint=f"{provider} returned HTTP {status}. {hint}") from None
        except (requests.RequestException, ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
            app.logger.warning("Provider error: provider=%s type=%s", provider, type(exc).__name__)
            raise GatewayError("provider_error", "AI provider request failed", 502) from None
        return {"output": output, "provider": provider, "model": model}

    @app.post("/providers/test")
    @admin_required
    def test_route():
        try:
            result = run_prompt("Reply with only the word OK.", client=None)
        except GatewayError as exc:
            flash(exc.hint or str(exc), "error")
        else:
            flash(f"Received a response from {result['provider']} using {result['model']}.", "success")
        return redirect(url_for("dashboard"))

    @app.route("/portal", methods=["GET", "POST"])
    def portal():
        if request.method == "POST":
            client = lookup_key(request.form.get("client_key", "").strip())
            if not client:
                return render_template("access.html", invalid=True), 401
            session.clear()
            session.update(customer_id=client["id"], tag=session_tag(client),
                           expires=int(time.time()) + CUSTOMER_SESSION_SECONDS,
                           csrf=secrets.token_urlsafe(32))
            return redirect(url_for("portal"), code=303)
        client = signed_in_client()
        if not client:
            session.setdefault("csrf", secrets.token_urlsafe(32))
            return render_template("access.html")
        return show_portal(client)

    def show_portal(client, **context):
        account = usage.snapshot(db(), client["id"], int(time.time()))
        if account is None:
            session.clear()
            return redirect(url_for("portal"), code=303)
        return render_template("portal.html", account=account, max_prompt=MAX_PROMPT, **context)

    @app.post("/portal/logout")
    def leave_portal():
        session.clear()
        return redirect(url_for("portal"), code=303)

    @app.post("/portal/generate")
    def playground():
        client = signed_in_client()
        if not client:
            return redirect(url_for("portal"), code=303)
        prompt = request.form.get("prompt", "")
        try:
            result = run_prompt(prompt, client=client)
        except GatewayError as exc:
            if exc.status == 401:
                session.clear()
                return redirect(url_for("portal"), code=303)
            headers = {"Retry-After": str(exc.retry_after)} if exc.retry_after else {}
            return show_portal(client, prompt=prompt, problem=str(exc)), exc.status, headers
        return show_portal(client, prompt=prompt, result=result)

    @app.get("/docs")
    def api_docs():
        return render_template("docs.html", customer=signed_in_client())

    @app.errorhandler(GatewayError)
    def api_error(exc):
        response = jsonify(error={"code": exc.code, "message": str(exc)})
        response.status_code = exc.status
        if exc.retry_after:
            response.headers["Retry-After"] = str(exc.retry_after)
        if exc.status == 401:
            response.headers["WWW-Authenticate"] = "Bearer"
        return response

    @app.errorhandler(413)
    def too_large(_exc):
        if request.path.startswith("/api/"):
            return api_error(GatewayError("payload_too_large", "Request body is too large", 413))
        return "Request body is too large", 413

    @app.get("/api/v1/usage")
    def customer_usage():
        client = api_client()
        account = usage.snapshot(db(), client["id"], int(time.time()))
        if account is None:
            raise GatewayError("unauthorized", "A valid client API key is required", 401)
        return jsonify(account)

    @app.post("/api/v1/generate")
    def generate():
        client = api_client()
        body = request.get_json(silent=True)
        return jsonify(run_prompt(body.get("prompt") if isinstance(body, dict) else None, client=client))

    return app


def call_provider(provider, model, key, prompt, timeout):
    if provider == "openai":
        response = requests.post(
            "https://api.openai.com/v1/chat/completions",
            headers={"Authorization": f"Bearer {key}"},
            json={"model": model, "messages": [{"role": "user", "content": prompt}]}, timeout=timeout, allow_redirects=False,
        )
        response.raise_for_status()
        output = response.json()["choices"][0]["message"]["content"]
    elif provider == "gemini":
        model = model.removeprefix("models/")
        response = requests.post(
            f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
            headers={"x-goog-api-key": key},
            json={"contents": [{"parts": [{"text": prompt}]}]}, timeout=timeout, allow_redirects=False,
        )
        response.raise_for_status()
        output = "".join(part.get("text", "") for part in response.json()["candidates"][0]["content"]["parts"] if not part.get("thought"))
    else:
        raise ValueError("Unsupported provider")
    if not isinstance(output, str) or not output:
        raise ValueError("Provider returned no text")
    return output


if __name__ == "__main__":
    create_app().run(debug=False)
