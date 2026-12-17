import hashlib
import os
import secrets
import sqlite3
from functools import wraps
from pathlib import Path

import requests
from cryptography.fernet import Fernet, InvalidToken
from flask import Flask, flash, g, jsonify, redirect, render_template, request, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash


DEFAULT_MODELS = {"openai": "gpt-4o-mini", "gemini": "gemini-3.5-flash-lite"}
MAX_PROMPT = 16000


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
                revoked_at TEXT
            );
            INSERT OR IGNORE INTO settings(id, provider, model) VALUES (1, 'openai', 'gpt-4o-mini');
        """)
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
        return secrets.compare_digest(session.get("csrf", ""), request.form.get("csrf", "")) and bool(session.get("csrf"))

    @app.before_request
    def csrf_guard():
        if request.method == "POST" and request.path != "/api/v1/generate" and not csrf_valid():
            return "Invalid form token", 400

    @app.route("/")
    def index():
        return redirect(url_for("dashboard" if session.get("admin") else "login"))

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
        clients = db().execute("SELECT id, name, created_at, revoked_at FROM clients ORDER BY id DESC").fetchall()
        return render_template("dashboard.html", settings=settings, configured=configured, clients=clients)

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
        if not name or len(name) > 100:
            flash("Client name must be 1 to 100 characters.", "error")
            return redirect(url_for("dashboard"))
        token = "gw_" + secrets.token_urlsafe(32)
        db().execute("INSERT INTO clients(name, key_hash) VALUES(?, ?)", (name, hashlib.sha256(token.encode()).hexdigest()))
        db().commit()
        response = app.make_response(render_template("issued_key.html", name=name, token=token))
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.post("/clients/<int:client_id>/revoke")
    @admin_required
    def revoke_client(client_id):
        db().execute("UPDATE clients SET revoked_at=CURRENT_TIMESTAMP WHERE id=? AND revoked_at IS NULL", (client_id,))
        db().commit()
        flash("Client key revoked.", "success")
        return redirect(url_for("dashboard"))

    @app.get("/docs")
    def api_docs():
        return render_template("docs.html")

    def error(code, message, status):
        return jsonify(error={"code": code, "message": message}), status

    @app.errorhandler(413)
    def too_large(_exc):
        if request.path.startswith("/api/"):
            return error("payload_too_large", "Request body is too large", 413)
        return "Request body is too large", 413

    @app.post("/api/v1/generate")
    def generate():
        auth = request.headers.get("Authorization", "")
        if not auth.startswith("Bearer ") or not auth[7:].strip():
            return error("unauthorized", "A valid client API key is required", 401)
        key_hash = hashlib.sha256(auth[7:].strip().encode()).hexdigest()
        client = db().execute("SELECT id FROM clients WHERE key_hash=? AND revoked_at IS NULL", (key_hash,)).fetchone()
        if not client:
            return error("unauthorized", "A valid client API key is required", 401)
        body = request.get_json(silent=True)
        if not isinstance(body, dict) or not isinstance(body.get("prompt"), str) or not body["prompt"].strip() or len(body["prompt"]) > MAX_PROMPT:
            return error("invalid_request", f"prompt must be a non-empty string of at most {MAX_PROMPT} characters", 400)
        settings = db().execute("SELECT provider, model FROM settings WHERE id=1").fetchone()
        saved = db().execute("SELECT encrypted_key FROM provider_keys WHERE provider=?", (settings["provider"],)).fetchone()
        if not saved:
            return error("provider_unavailable", "Active provider is not configured", 503)
        try:
            provider_key = cipher.decrypt(saved["encrypted_key"]).decode()
        except (InvalidToken, UnicodeDecodeError):
            return error("provider_unavailable", "Provider key cannot be decrypted", 503)
        try:
            output = call_provider(settings["provider"], settings["model"], provider_key, body["prompt"], app.config["PROVIDER_TIMEOUT"])
        except requests.Timeout:
            app.logger.warning("Provider timeout: provider=%s", settings["provider"])
            return error("provider_timeout", "AI provider timed out", 504)
        except requests.HTTPError as exc:
            status = exc.response.status_code if exc.response is not None else "unknown"
            app.logger.warning("Provider HTTP error: provider=%s status=%s", settings["provider"], status)
            return error("provider_error", "AI provider request failed", 502)
        except (requests.RequestException, ValueError, KeyError, IndexError, TypeError) as exc:
            app.logger.warning("Provider error: provider=%s type=%s", settings["provider"], type(exc).__name__)
            return error("provider_error", "AI provider request failed", 502)
        return jsonify(output=output, provider=settings["provider"], model=settings["model"])

    return app


def call_provider(provider, model, key, prompt, timeout):
    if provider == "openai":
        response = requests.post(
            "https://api.openai.com/v1/chat/completions",
            headers={"Authorization": f"Bearer {key}"},
            json={"model": model, "messages": [{"role": "user", "content": prompt}]}, timeout=timeout,
        )
        response.raise_for_status()
        output = response.json()["choices"][0]["message"]["content"]
    elif provider == "gemini":
        response = requests.post(
            f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
            headers={"x-goog-api-key": key},
            json={"contents": [{"parts": [{"text": prompt}]}]}, timeout=timeout,
        )
        response.raise_for_status()
        output = "".join(part.get("text", "") for part in response.json()["candidates"][0]["content"]["parts"])
    else:
        raise ValueError("Unsupported provider")
    if not isinstance(output, str) or not output:
        raise ValueError("Provider returned no text")
    return output


if __name__ == "__main__":
    create_app().run(debug=False)
