"""Administrator configuration and live publication checks."""

import io
import re
import sqlite3
import time

from flask import abort, flash, redirect, render_template, request, url_for
from PIL import Image

import providers
from commerce import image_response, review
from storage import db, write
from usage import GatewayError

MENU = {
    "providers": "AI Providers",
    "keys": "API Keys",
    "models": "AI Models",
    "customers": "Customers",
    "plans": "Pricing Plans",
    "payment-methods": "Payment Methods",
    "payments": "Payment Orders",
    "analytics": "Usage Analytics",
    "settings": "Settings",
}
TABLES = {
    "providers": "providers",
    "keys": "provider_credentials",
    "models": "ai_models",
    "plans": "pricing_plans",
    "payment-methods": "payment_methods",
}


def field(name, limit=100, required=True):
    value = request.form.get(name, "").strip()
    if len(value) > limit or (required and not value):
        raise ValueError(f"Check {name.replace('_',' ')} (maximum {limit} characters).")
    return value


def number(name, low=1, high=10**9):
    value = request.form.get(name, "")
    if not re.fullmatch(r"[0-9]{1,12}", value) or not low <= int(value) <= high:
        raise ValueError(f"Choose {name.replace('_',' ')} between {low} and {high}.")
    return int(value)


def checked(name):
    return int(request.form.get(name) == "1")


def upload(con, previous):
    file = request.files.get("image")
    if not file or not file.filename:
        return None if checked("remove_image") else previous
    try:
        with Image.open(file.stream, formats=["PNG", "JPEG"]) as img:
            if img.width * img.height > 4_000_000:
                raise ValueError("Image must be at most four megapixels.")
            img.thumbnail((1024, 1024))
            png = io.BytesIO()
            clean = img.convert("RGBA")
            clean.info.clear()
            clean.save(png, "PNG")
    except (OSError, Image.DecompressionBombError, SyntaxError) as exc:
        raise ValueError("Upload a valid PNG or JPEG image.") from exc
    return con.execute("INSERT INTO images(png) VALUES(?)", (png.getvalue(),)).lastrowid


def ensure_default(con):
    if not con.execute("SELECT 1 FROM ai_models WHERE is_default=1").fetchone():
        con.execute("""UPDATE ai_models SET is_default=1 WHERE id=(
            SELECT id FROM ai_models WHERE published=1 AND category='standard' ORDER BY id LIMIT 1)""")


def invalidate(con, where, params):
    con.execute(
        """UPDATE ai_models SET published=0,is_default=0,tested_at=NULL,
                   revision=revision+1 WHERE """ + where,
        params,
    )


def provider_fields(con, old):
    kind = field("kind")
    if kind not in (*providers.PRESETS, "custom"):
        raise ValueError("Invalid connection format.")
    url, header, scheme = field("endpoint", 500), field("header"), field("scheme", 32, False)
    if (
        old
        and (old["kind"], old["endpoint"]) != (kind, url)
        and con.execute("SELECT 1 FROM provider_credentials WHERE provider_id=?", (old["id"],)).fetchone()
    ):
        raise ValueError(
            "Create a separate provider for the new endpoint. Existing keys are bound to this service."
        )
    providers.check_header(header, scheme)
    providers.validate_endpoint(url, kind)
    template = path = None
    if kind == "custom":
        template, path = field("template", 16000), field("response_path", 300)
        providers.validate_template(template, path)
    values = dict(
        name=field("name"),
        kind=kind,
        endpoint=url,
        header=header,
        scheme=scheme,
        timeout=number("timeout", 1, 120),
        enabled=checked("enabled"),
        template=template,
        response_path=path,
        logo_id=upload(con, old and old["logo_id"]),
    )
    if old and any(old[k] != v for k, v in values.items() if k not in ("name", "logo_id")):
        invalidate(
            con, "credential_id IN (SELECT id FROM provider_credentials WHERE provider_id=?)", (old["id"],)
        )
    return values


def credential_fields(con, old, cipher):
    pid = number("provider_id")
    if old and old["provider_id"] != pid:
        raise ValueError("Credentials cannot move between providers.")
    secret = field("api_key", 4096, not old)
    if secret and (not secret.isascii() or not secret.isprintable() or " " in secret):
        raise ValueError("Invalid API key format.")
    enabled = checked("enabled")
    if old and (secret or old["enabled"] != enabled):
        invalidate(con, "credential_id=?", (old["id"],))
    return dict(
        name=field("name"),
        provider_id=pid,
        enabled=enabled,
        encrypted_key=cipher.encrypt(secret.encode()) if secret else old["encrypted_key"],
    )


def model_fields(con, old):
    slug, category = field("slug", 80), field("category")
    if not re.fullmatch(r"[a-z0-9][a-z0-9._-]*", slug) or category not in ("standard", "premium"):
        raise ValueError("Check the category and lowercase public model ID.")
    credential, upstream = number("credential_id"), field("upstream", 200)
    service = con.execute(
        """SELECT p.* FROM providers p JOIN provider_credentials c ON p.id=c.provider_id
                             WHERE c.id=?""",
        (credential,),
    ).fetchone()
    if not service:
        raise ValueError("Select a saved credential.")
    providers.validate_model(upstream, service["kind"], service["endpoint"])
    data = dict(
        slug=slug,
        name=field("name"),
        category=category,
        cost=1 if category == "standard" else number("cost"),
        upstream=upstream,
        credential_id=credential,
        description=field("description", 500, False),
        input_limit=number("input_limit", 1, 16000),
        output_limit=number("output_limit", 1, 131072),
    )
    if old:
        invalidate(con, "id=?", (old["id"],))
    return data


def save(con, section, cipher):
    table = TABLES[section]
    oid = request.form.get("id")
    old = con.execute(f"SELECT * FROM {table} WHERE id=?", (oid,)).fetchone() if oid else None
    if (oid or section == "payment-methods") and not old:
        abort(404)
    if section == "providers":
        data = provider_fields(con, old)
    elif section == "keys":
        data = credential_fields(con, old, cipher)
    elif section == "models":
        data = model_fields(con, old)
    elif section == "plans":
        published = checked("published")
        data = dict(
            name=field("name"),
            credits=number("credits"),
            published=published,
            price=number("price", published),
        )
    else:
        enabled = checked("enabled")
        data = dict(
            recipient=field("recipient", 100, enabled),
            number=field("number", 32, enabled),
            instructions=field("instructions", 1000, False),
            enabled=enabled,
            qr_id=upload(con, old["qr_id"]),
        )
        if enabled and not re.fullmatch(r"\+?[0-9][0-9 -]{5,30}[0-9]", data["number"]):
            raise ValueError("Check the wallet phone number.")
    # Column names come exclusively from the dictionaries above.
    if old:
        updates = ",".join(f"{k}=?" for k in data)
        con.execute(f"UPDATE {table} SET {updates} WHERE id=?", (*data.values(), oid))
    else:
        con.execute(
            f"INSERT INTO {table}({','.join(data)}) VALUES({','.join('?' for k in data)})",
            tuple(data.values()),
        )
    return "Draft saved. Run a live test before publishing." if section == "models" else "Changes saved."


def test_route(section, test_provider):
    column = {"keys": "c.id", "providers": "p.id", "models": "m.id"}[section]
    route = (
        db()
        .execute(
            providers.ROUTES + f" WHERE {column}=? AND c.enabled=1 AND p.enabled=1 ORDER BY m.id LIMIT 1",
            (number("id"),),
        )
        .fetchone()
    )
    if not route:
        raise ValueError("Assign an enabled key to a model draft and enable the provider before testing.")
    test_provider(route)
    with write() as con:
        if not con.execute(
            """UPDATE ai_models SET tested_at=CURRENT_TIMESTAMP
                              WHERE id=? AND revision=?""",
            (route["id"], route["revision"]),
        ).rowcount:
            raise ValueError("Configuration changed during the test. Run it again.")
    return f"Live test succeeded for {route['provider']} / {route['slug']}."


def update(section, cipher, test_provider):
    action = request.form.get("action", "save")
    if action == "test" and section in ("providers", "keys", "models"):
        return test_route(section, test_provider)
    with write() as con:
        if section == "payments":
            return review(con, action)
        if section == "settings":
            con.execute("UPDATE platform SET daily_default=?", (number("daily_default", 1, 10000),))
            if request.form.get("default"):
                con.execute("UPDATE ai_models SET is_default=0 WHERE is_default=1")
                if not con.execute(
                    """UPDATE ai_models SET is_default=1 WHERE id=? AND published=1
                                   AND category='standard'""",
                    (number("default"),),
                ).rowcount:
                    raise ValueError("Select a published standard model.")
            return "Settings saved."
        if section == "models" and action in ("publish", "disable"):
            if action == "publish":
                if not con.execute(
                    """UPDATE ai_models SET published=1 WHERE id=? AND tested_at IS NOT NULL
                        AND credential_id IN (SELECT c.id FROM provider_credentials c JOIN providers p
                        ON c.provider_id=p.id WHERE c.enabled=1 AND p.enabled=1)""",
                    (number("id"),),
                ).rowcount:
                    raise ValueError("Enable the provider and key, then run a successful live model test.")
            else:
                con.execute("UPDATE ai_models SET published=0,is_default=0 WHERE id=?", (number("id"),))
            message = "Model published." if action == "publish" else "Model disabled."
        elif section in TABLES and action == "save":
            message = save(con, section, cipher)
        else:
            abort(400)
        ensure_default(con)
        return message


def admin_data(section):
    con = db()
    data = dict(
        section=section,
        title=MENU.get(section, "Overview"),
        default_limit=con.execute("SELECT daily_default FROM platform").fetchone()[0],
    )
    if section in ("overview", "providers", "keys", "models", "settings"):
        data["services"] = con.execute(
            """SELECT p.*,COUNT(m.id) AS total,COALESCE(SUM(m.published),0) AS live
            FROM providers p LEFT JOIN provider_credentials c ON p.id=c.provider_id
            LEFT JOIN ai_models m ON m.credential_id=c.id GROUP BY p.id"""
        ).fetchall()
        data["credentials"] = con.execute("""SELECT c.id,c.provider_id,c.name,c.enabled,p.name AS provider,
            GROUP_CONCAT(m.slug,', ') AS assigned FROM provider_credentials c JOIN providers p ON p.id=c.provider_id
            LEFT JOIN ai_models m ON m.credential_id=c.id GROUP BY c.id""").fetchall()
        data["items"] = con.execute("""SELECT m.*,p.name AS provider,c.name AS credential FROM ai_models m
            JOIN provider_credentials c ON m.credential_id=c.id JOIN providers p ON c.provider_id=p.id
            ORDER BY m.is_default DESC,m.id""").fetchall()
    if section == "customers":
        today = int(time.time()) // 86400 * 86400
        data["clients"] = con.execute(
            """SELECT c.*,a.balance,COALESCE(u.request_count,0) AS used
            FROM clients c JOIN credit_accounts a ON a.client_id=c.id
            LEFT JOIN client_usage u ON u.client_id=c.id AND u.window_start=? ORDER BY c.id DESC""",
            (today,),
        ).fetchall()
    if section == "overview":
        data["stats"] = con.execute("""SELECT
            (SELECT COALESCE(SUM(price),0) FROM payment_orders WHERE status='approved') AS revenue,
            (SELECT COUNT(*) FROM clients WHERE revoked_at IS NULL) AS customers,
            (SELECT COUNT(*) FROM request_logs) AS requests,
            (SELECT COUNT(*) FROM payment_orders WHERE status='pending') AS pending""").fetchone()
    if section == "analytics":
        data["summary"] = con.execute("""SELECT model_id,provider,COUNT(*) AS total,
            SUM(status='success') AS success,SUM(status NOT IN ('pending','success')) AS failures,
            COALESCE(ROUND(AVG(duration_ms)),0) AS average,
            SUM(CASE WHEN status='success' THEN cost ELSE 0 END) AS spent FROM request_logs
            GROUP BY model_id,provider ORDER BY total DESC""")
        data["logs"] = con.execute(
            """SELECT l.*,c.name,datetime(started,'unixepoch') AS at FROM request_logs l
            JOIN clients c ON c.id=l.client_id ORDER BY l.id DESC LIMIT 100"""
        )
    if section == "payments":
        data["orders"] = con.execute(
            """SELECT o.*,c.name FROM payment_orders o JOIN clients c ON c.id=o.client_id
                                        ORDER BY (o.status='pending') DESC,o.rowid DESC"""
        )
    if section in ("plans", "payment-methods"):
        data["items"] = con.execute("SELECT * FROM " + TABLES[section] + " ORDER BY id").fetchall()
    return data


def install_admin(app, admin_required, cipher, test_provider):
    app.jinja_env.globals["menu"] = MENU

    @app.get("/dashboard")
    @admin_required
    def dashboard():
        return render_template("dashboard.html", **admin_data("overview"))

    @app.route("/admin/<section>", methods=["GET", "POST"])
    @admin_required
    def manage(section):
        if section not in MENU:
            abort(404)
        if request.method == "POST":
            try:
                flash(update(section, cipher, test_provider), "success")
            except GatewayError as exc:
                flash(exc.hint or str(exc), "error")
            except ValueError as exc:
                flash(str(exc), "error")
            except sqlite3.IntegrityError:
                flash("Check for a duplicate name, public ID or missing record.", "error")
            return redirect(url_for("manage", section=section), 303)
        return render_template("dashboard.html", **admin_data(section))

    @app.get("/logos/<int:provider_id>")
    def logo(provider_id):
        row = (
            db()
            .execute("SELECT logo_id FROM providers WHERE id=? AND enabled=1", (str(provider_id),))
            .fetchone()
        )
        return image_response(row and row[0])

    @app.get("/admin/wallet/<int:method_id>/qr")
    @admin_required
    def wallet_qr(method_id):
        row = db().execute("SELECT qr_id FROM payment_methods WHERE id=?", (str(method_id),)).fetchone()
        return image_response(row and row[0])
