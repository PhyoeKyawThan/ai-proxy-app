import hashlib
import hmac
import os
import secrets
import time
from functools import wraps
from pathlib import Path

import requests
from cryptography.fernet import Fernet, InvalidToken
from flask import Flask, flash, g, jsonify, redirect, render_template, request, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash

import usage
from admin import install_admin
from commerce import install_commerce, plans
from providers import call_provider, ROUTES, VISIBLE, models
from storage import db, write, migrate
from usage import GatewayError

OMITTED = object()
MAX_REQUEST_LIMIT = 10000
CUSTOMER_SESSION_SECONDS = 8 * 3600


def parse_request_limit(value):
    try:
        limit = int(value)
    except (TypeError, ValueError):
        return None
    return limit if 1 <= limit <= MAX_REQUEST_LIMIT else None


def create_app(test_config=None):
    app = Flask(__name__, instance_relative_config=True)
    app.config.update(
        SECRET_KEY=os.environ.get("FLASK_SECRET_KEY"),
        CONTACT_EMAIL=os.environ.get("GATEWAY_CONTACT_EMAIL", "").strip(),
        ENCRYPTION_KEY=os.environ.get("ENCRYPTION_KEY"),
        DATABASE=os.environ.get("DATABASE_PATH", str(Path(app.instance_path) / "gateway.sqlite3")),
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

    @app.teardown_appcontext
    def close_db(_error):
        connection = g.pop("db", None)
        if connection is not None:
            connection.close()

    with app.app_context():
        migrate()

    @app.cli.command("recover-credits")
    def recover_credits():
        print(f"Expired {usage.recover()} abandoned requests")

    @app.cli.command("set-admin-password")
    def set_admin_password():
        import getpass

        password = getpass.getpass("New admin password: ")
        confirm = getpass.getpass("Confirm password: ")
        if len(password) < 12 or password != confirm:
            raise SystemExit("Passwords must match and contain at least 12 characters")
        db().execute(
            "INSERT INTO admin(id, password_hash) VALUES(1, ?) ON CONFLICT(id) DO UPDATE SET password_hash=excluded.password_hash",
            (generate_password_hash(password),),
        )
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
        return bool(session.get("csrf")) and secrets.compare_digest(
            session["csrf"].encode(), request.form.get("csrf", "").encode()
        )

    @app.before_request
    def csrf_guard():
        if request.endpoint == "manage" and session.get("admin"):
            request.max_content_length = 2 * 1024 * 1024
        if request.endpoint not in (None, "static"):
            usage.recover()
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
        if session.get("admin"):
            return redirect(url_for("dashboard"))
        if signed_in_client():
            return redirect(url_for("portal"))
        return render_template(
            "landing.html",
            catalog=models(),
            packages=plans(),
            contact_email=app.config["CONTACT_EMAIL"],
            wallets=[r["wallet"] for r in db().execute("SELECT wallet FROM payment_methods WHERE enabled=1")],
        )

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

    @app.post("/clients")
    @admin_required
    def register_client():
        name = request.form.get("name", "").strip()
        limit = parse_request_limit(
            request.form.get(
                "request_limit", db().execute("SELECT daily_default FROM platform").fetchone()[0]
            )
        )
        if not name or len(name) > 100:
            flash("Client name must be 1 to 100 characters.", "error")
            return redirect(url_for("manage", section="customers"))
        if limit is None:
            flash("Daily limit must be 1 to 10,000 requests.", "error")
            return redirect(url_for("manage", section="customers"))
        token = "gw_" + secrets.token_urlsafe(32)
        db().execute(
            "INSERT INTO clients(name, key_hash, request_limit) VALUES(?, ?, ?)",
            (name, hashlib.sha256(token.encode()).hexdigest(), limit),
        )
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
                return redirect(url_for("manage", section="customers"))
            name = connection.execute("SELECT name FROM clients WHERE id=?", (client_id,)).fetchone()[
                "name"
            ]
        return render_template("issued_key.html", name=name, token=token, rotated=True)

    @app.post("/clients/<int:client_id>/revoke")
    @admin_required
    def revoke_client(client_id):
        db().execute(
            "UPDATE clients SET revoked_at=CURRENT_TIMESTAMP WHERE id=? AND revoked_at IS NULL",
            (client_id,),
        )
        db().commit()
        flash("Client key revoked.", "success")
        return redirect(url_for("manage", section="customers"))

    @app.post("/clients/<int:client_id>/limit")
    @admin_required
    def update_client_limit(client_id):
        limit = parse_request_limit(request.form.get("request_limit", ""))
        if limit is None:
            flash("Daily limit must be 1 to 10,000 requests.", "error")
        else:
            result = db().execute(
                "UPDATE clients SET request_limit=? WHERE id=? AND revoked_at IS NULL", (limit, client_id)
            )
            db().commit()
            flash(
                "Request limit updated." if result.rowcount else "Active client not found.",
                "success" if result.rowcount else "error",
            )
        return redirect(url_for("manage", section="customers"))

    def lookup_key(token):
        if not token:
            return None
        return (
            db()
            .execute(
                "SELECT id, key_hash FROM clients WHERE key_hash=? AND revoked_at IS NULL",
                (hashlib.sha256(token.encode()).hexdigest(),),
            )
            .fetchone()
        )

    def session_tag(client):
        # A signed Flask cookie is readable. Bind it to this key without
        # putting either the bearer key or its database hash in the cookie.
        secret = app.secret_key.encode() if isinstance(app.secret_key, str) else app.secret_key
        return hmac.digest(secret, client["key_hash"].encode(), "sha256").hex()

    def signed_in_client():
        if "customer_id" not in session:
            return None
        client = (
            db()
            .execute(
                "SELECT id, key_hash FROM clients WHERE id=? AND revoked_at IS NULL",
                (session["customer_id"],),
            )
            .fetchone()
        )
        if (
            client
            and session.get("expires", 0) > time.time()
            and secrets.compare_digest(session_tag(client), session.get("tag", ""))
        ):
            return client
        session.clear()
        return None

    def api_client():
        scheme, _, token = request.headers.get("Authorization", "").partition(" ")
        client = lookup_key(token.strip()) if scheme.lower() == "bearer" else None
        if not client:
            raise GatewayError("unauthorized", "A valid client API key is required", 401)
        return client

    def unlock(route):
        try:
            return cipher.decrypt(route["encrypted_key"]).decode()
        except (InvalidToken, UnicodeDecodeError):
            raise GatewayError("provider_unavailable", "Provider key cannot be decrypted", 503) from None

    def invoke(route, key, prompt):
        provider = route["provider"]
        try:
            return call_provider(route, key, prompt)
        except requests.Timeout:
            app.logger.warning("Provider timeout: provider=%s", provider)
            raise GatewayError("provider_timeout", "AI provider timed out", 504) from None
        except requests.HTTPError as exc:
            status = exc.response.status_code if exc.response is not None else "unknown"
            app.logger.warning("Provider HTTP error: provider=%s status=%s", provider, status)
            hint = {
                400: "Check the model ID and request format.",
                401: "Check the provider key.",
                403: "Check provider permissions and network access.",
                404: "Check the model ID and whether the account has access.",
                429: "Check provider rate limits and available quota.",
            }.get(status, "Check the provider status and account settings.")
            raise GatewayError(
                "provider_error",
                "AI provider request failed",
                502,
                hint=f"{provider} returned HTTP {status}. {hint}",
            ) from None
        except (
            requests.RequestException,
            ValueError,
            KeyError,
            IndexError,
            TypeError,
            AttributeError,
            RecursionError,
            OSError,
        ) as exc:
            app.logger.warning("Provider error: provider=%s type=%s", provider, type(exc).__name__)
            raise GatewayError("provider_error", "AI provider request failed", 502) from None

    def test_provider(route):
        invoke(route, unlock(route), "Reply with only the word OK.")

    def run_prompt(prompt, client, model=OMITTED, channel="api", quote=None):
        if not isinstance(prompt, str) or not prompt.strip():
            raise GatewayError("invalid_request", "prompt must be a non-empty string", 400)
        try:
            prompt.encode()
        except UnicodeEncodeError:
            raise GatewayError("invalid_request", "Invalid prompt encoding", 400) from None
        if model is not OMITTED and (
            not isinstance(model, str) or not model.isascii() or not 1 <= len(model) <= 80
        ):
            raise GatewayError("invalid_request", "Supply a public model ID", 400)
        with write() as con:
            if model is OMITTED:
                route = con.execute(ROUTES + VISIBLE + " AND m.is_default=1").fetchone()
                if not route:
                    raise GatewayError("provider_unavailable", "No default model is available", 503)
            else:
                route = con.execute(ROUTES + VISIBLE + " AND m.slug=?", (model,)).fetchone()
                if not route:
                    raise GatewayError("model_unavailable", "Unknown or disabled model", 404)
            if len(prompt) > route["input_limit"]:
                raise GatewayError(
                    "invalid_request", f"Maximum input is {route['input_limit']} characters", 400
                )
            key = unlock(route)
            rid = usage.reserve(con, client, route, channel, quote)
        started = time.monotonic()
        status = "failed"
        try:
            output = invoke(route, key, prompt)
            status = "success"
        except GatewayError as exc:
            status = exc.code
            raise
        finally:
            billing = usage.finish(rid, status, round(1000 * (time.monotonic() - started)))
        return dict(
            output=output,
            provider=route["provider"].lower(),
            model=route["upstream"],
            model_id=route["slug"],
            billing=billing,
        )

    install_admin(app, admin_required, cipher, test_provider)
    install_commerce(app, signed_in_client)

    @app.get("/portal/playground")
    def play():
        client = signed_in_client()
        return show_portal(client) if client else redirect(url_for("portal"))

    @app.route("/portal", methods=["GET", "POST"])
    def portal():
        if request.method == "POST":
            client = lookup_key(request.form.get("client_key", "").strip())
            if not client:
                return render_template("access.html", invalid=True), 401
            session.clear()
            session.update(
                customer_id=client["id"],
                tag=session_tag(client),
                expires=int(time.time()) + CUSTOMER_SESSION_SECONDS,
                csrf=secrets.token_urlsafe(32),
            )
            return redirect(url_for("portal"), code=303)
        client = signed_in_client()
        if not client:
            session.setdefault("csrf", secrets.token_urlsafe(32))
            return render_template("access.html")
        account = usage.snapshot(client["id"], int(time.time()))
        latest = (
            db()
            .execute(
                """SELECT model_id,status,source,cost,datetime(started,'unixepoch') AS at
                               FROM request_logs WHERE client_id=? ORDER BY id DESC LIMIT 5""",
                (client["id"],),
            )
            .fetchall()
        )
        pending = (
            db()
            .execute(
                """SELECT COUNT(*) FROM payment_orders
                                WHERE client_id=? AND status='pending'""",
                (client["id"],),
            )
            .fetchone()[0]
        )
        return render_template("overview.html", account=account, latest=latest, pending=pending)

    def show_portal(client, **context):
        account = usage.snapshot(client["id"], int(time.time()))
        if account is None:
            session.clear()
            return redirect(url_for("portal"), code=303)
        catalog = models()
        slug = request.values.get("model", account["model_id"])
        selected = next((m for m in catalog if m["id"] == slug), None)
        if slug is None and catalog:
            selected = catalog[0]
        return render_template(
            "portal.html", account=account, catalog=catalog, selected=selected, **context
        )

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
            result = run_prompt(
                prompt,
                client,
                request.form.get("model", OMITTED),
                "playground",
                request.form.get("quote", "") if "model" in request.form else None,
            )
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
        response = jsonify(error={"code": exc.code, "message": str(exc), **exc.details})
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

    @app.get("/api/v1/models")
    def list_models():
        api_client()
        return jsonify(models=models())

    @app.get("/api/v1/plans")
    def list_plans():
        api_client()
        return jsonify(plans=plans())

    @app.get("/api/v1/usage")
    def customer_usage():
        client = api_client()
        account = usage.snapshot(client["id"], int(time.time()))
        if account is None:
            raise GatewayError("unauthorized", "A valid client API key is required", 401)
        return jsonify(account)

    @app.post("/api/v1/generate")
    def generate():
        client = api_client()
        try:
            body = request.get_json(silent=True)
        except RecursionError:
            body = None
        if not isinstance(body, dict):
            raise GatewayError("invalid_request", "Expected a JSON object", 400)
        return jsonify(run_prompt(body.get("prompt"), client, body.get("model", OMITTED)))

    return app


if __name__ == "__main__":
    create_app().run(debug=False)
