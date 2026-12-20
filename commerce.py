"""Customer-scoped order snapshots and manual wallet verification."""

import re
import secrets
import sqlite3
import time
from functools import wraps

from flask import Response, abort, flash, redirect, render_template, request, url_for

import usage
from providers import models
from storage import db, write


def plans():
    return [
        dict(row, currency="MMK")
        for row in db().execute(
            "SELECT id,name,credits,price FROM pricing_plans WHERE published=1 ORDER BY credits"
        )
    ]


def review(con, action):
    oid = request.form.get("id", "")
    order = con.execute("SELECT * FROM payment_orders WHERE id=? AND status='pending'", (oid,)).fetchone()
    if not order:
        raise ValueError("This order is no longer pending.")
    reason = request.form.get("reason", "").strip()
    if action == "approve":
        if request.form.get("verified") != "1":
            raise ValueError("Check the incoming payment in the merchant account before approving.")
        status, reason = "approved", None
    elif action == "reject" and 0 < len(reason) <= 300:
        status = "rejected"
    else:
        raise ValueError("Enter a rejection reason of up to 300 characters.")
    con.execute(
        """UPDATE payment_orders SET status=?,reason=?,reviewed_at=CURRENT_TIMESTAMP
                   WHERE id=? AND status='pending'""",
        (status, reason, oid),
    )
    if status == "approved":
        usage.ledger(con, order["client_id"], order["credits"], "purchase", order=oid)
    return f"Order {oid} {status}."


def image_response(image_id):
    row = db().execute("SELECT png FROM images WHERE id=?", (image_id,)).fetchone()
    if not row:
        abort(404)
    return Response(row["png"], mimetype="image/png")


def install_commerce(app, signed_in_client):
    def customer_only(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            client = signed_in_client()
            if not client:
                return redirect(url_for("portal"))
            return view(client["id"], *args, **kwargs)

        return wrapped

    def page(cid, section, **data):
        account = usage.snapshot(cid, int(time.time())) if cid else None
        return render_template("store.html", section=section, account=account, **data)

    @app.get("/portal/models")
    @customer_only
    def catalog(cid):
        return page(cid, "models", catalog=models())

    @app.get("/portal/history")
    @customer_only
    def history(cid):
        logs = (
            db()
            .execute(
                """SELECT *,datetime(started,'unixepoch') AS at FROM request_logs
                               WHERE client_id=? ORDER BY id DESC LIMIT 100""",
                (cid,),
            )
            .fetchall()
        )
        entries = (
            db()
            .execute(
                """SELECT * FROM credit_ledger WHERE client_id=?
                                  ORDER BY id DESC LIMIT 100""",
                (cid,),
            )
            .fetchall()
        )
        return page(cid, "history", logs=logs, entries=entries)

    @app.get("/pricing")
    def pricing():
        client = signed_in_client()
        wallets = db().execute("SELECT id,wallet FROM payment_methods WHERE enabled=1").fetchall()
        return page(
            client["id"] if client else None, "pricing", plans=plans(), catalog=models(), wallets=wallets
        )

    @app.post("/portal/checkout/<int:plan_id>")
    @customer_only
    def checkout(cid, plan_id):
        oid = "GW-" + secrets.token_hex(10).upper()
        with write() as con:
            plan = con.execute(
                "SELECT * FROM pricing_plans WHERE id=? AND published=1", (str(plan_id),)
            ).fetchone()
            method = con.execute(
                "SELECT * FROM payment_methods WHERE id=? AND enabled=1", (request.form.get("wallet"),)
            ).fetchone()
            if not plan or not method:
                abort(404)
            if request.form.get("offer") != f"{plan['price']}:{plan['credits']}":
                flash("Package changed. Review the current price and credits before checkout.", "error")
                return redirect(url_for("pricing"), 303)
            con.execute(
                """INSERT INTO payment_orders(id,client_id,plan_id,plan_name,price,credits,
                           wallet,recipient,number,instructions,qr_id) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    oid,
                    cid,
                    plan_id,
                    plan["name"],
                    plan["price"],
                    plan["credits"],
                    method["wallet"],
                    method["recipient"],
                    method["number"],
                    method["instructions"],
                    method["qr_id"],
                ),
            )
        return redirect(url_for("order", oid=oid), 303)

    @app.get("/portal/billing")
    @customer_only
    def billing(cid):
        orders = db().execute("SELECT * FROM payment_orders WHERE client_id=? ORDER BY rowid DESC", (cid,))
        return page(cid, "billing", orders=orders)

    def owned_order(cid, oid):
        row = db().execute("SELECT * FROM payment_orders WHERE client_id=? AND id=?", (cid, oid)).fetchone()
        if not row:
            abort(404)
        return row

    @app.get("/portal/orders/<oid>/qr")
    @customer_only
    def order_qr(cid, oid):
        return image_response(owned_order(cid, oid)["qr_id"])

    @app.route("/portal/orders/<oid>", methods=["GET", "POST"])
    @customer_only
    def order(cid, oid):
        row = owned_order(cid, oid)
        if request.method == "GET":
            return page(cid, "order", order=row)
        ref = request.form.get("reference", "").strip()
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{4,79}", ref):
            flash("Enter 5–80 letters, digits, dots, underscores or hyphens from your receipt.", "error")
        else:
            try:
                with write() as con:
                    changed = con.execute(
                        """UPDATE payment_orders SET reference=?,status='pending',
                        submitted_at=CURRENT_TIMESTAMP WHERE id=? AND client_id=? AND status='unpaid'""",
                        (ref.upper(), oid, cid),
                    ).rowcount
                    if not changed:
                        abort(409)
                flash("Payment submitted for manual verification.", "success")
            except sqlite3.IntegrityError:
                flash("That transaction reference has already been submitted.", "error")
        return redirect(url_for("order", oid=oid), 303)
