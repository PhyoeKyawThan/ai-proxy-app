"""Atomic daily allowance, prepaid ledger and provider reservations."""

import time
from datetime import datetime, timezone

from providers import ROUTES, VISIBLE
from storage import db, write

DAY = 86400
LEASE = 300  # Greater than the longest configured provider timeout.


class GatewayError(Exception):
    def __init__(self, code, message, status, *, retry_after=None, hint=None, **details):
        super().__init__(message)
        self.code, self.status, self.details = code, status, details
        self.retry_after, self.hint = retry_after, hint


def snapshot(client_id, now):
    start = now - now % DAY
    row = (
        db()
        .execute(
            """
        SELECT c.name, c.request_limit, COALESCE(u.request_count,0) AS used,a.balance
        FROM clients c JOIN credit_accounts a ON a.client_id=c.id
        LEFT JOIN client_usage u ON u.client_id=c.id AND u.window_start=?
        WHERE c.id=? AND c.revoked_at IS NULL
    """,
            (start, client_id),
        )
        .fetchone()
    )
    if not row:
        return None
    default = db().execute(ROUTES + VISIBLE + " AND m.is_default=1").fetchone()
    remaining = max(0, row["request_limit"] - row["used"])
    return {
        "name": row["name"],
        "provider": default["provider"].lower() if default else None,
        "model": default["upstream"] if default else None,
        "model_id": default["slug"] if default else None,
        "configured": bool(default),
        "daily_limit": row["request_limit"],
        "used": row["used"],
        "remaining": remaining,
        "paid_credits": row["balance"],
        "total_available": remaining + row["balance"],
        "resets_at": datetime.fromtimestamp(start + DAY, timezone.utc).isoformat().replace("+00:00", "Z"),
    }


def ledger(con, client_id, delta, kind, *, order=None, call=None):
    con.execute("UPDATE credit_accounts SET balance=balance+? WHERE client_id=?", (delta, client_id))
    con.execute(
        """INSERT INTO credit_ledger(client_id,kind,delta,balance,order_id,request_id)
                   SELECT client_id,?,?,balance,?,? FROM credit_accounts WHERE client_id=?""",
        (kind, delta, order, call, client_id),
    )


def reserve(con, client, route, channel, quote=None):
    # Caller holds a short write lock from model lookup through this reservation.
    if not con.execute(
        "SELECT 1 FROM clients WHERE id=? AND key_hash=? AND revoked_at IS NULL",
        (client["id"], client["key_hash"]),
    ).fetchone():
        raise GatewayError("unauthorized", "A valid client API key is required", 401)
    now = int(time.time())
    cid = client["id"]
    account = snapshot(cid, now)
    standard = route["category"] == "standard"
    free = standard and account["remaining"] > 0
    amount = 0 if free else route["cost"]
    if amount > account["paid_credits"]:
        if standard:
            raise GatewayError(
                "rate_limit_exceeded",
                "Daily limit reached. Buy credits or wait until midnight UTC.",
                429,
                retry_after=DAY - now % DAY,
                purchase_url="/pricing",
            )
        raise GatewayError(
            "insufficient_credits",
            f"This model requires {amount} credits.",
            402,
            required=amount,
            available=account["paid_credits"],
            purchase_url="/pricing",
        )
    if (
        quote is not None or (channel == "playground" and amount)
    ) and quote != f"{route['slug']}:{route['revision']}:{amount}":
        raise GatewayError(
            "quote_changed", "The model or charge changed. Review the cost and run again.", 409
        )
    rid = con.execute(
        """INSERT INTO request_logs(client_id,model_id,provider,source,cost,started,channel)
                         VALUES(?,?,?,?,?,?,?)""",
        (cid, route["slug"], route["provider"], "free" if free else "paid", amount, now, channel),
    ).lastrowid
    if free:
        con.execute(
            """INSERT INTO client_usage(client_id,window_start,request_count) VALUES(?,?,?)
                       ON CONFLICT(client_id) DO UPDATE SET
                       window_start=excluded.window_start, request_count=excluded.request_count""",
            (cid, now - now % DAY, account["used"] + 1),
        )
    else:
        ledger(con, cid, -amount, "reserve", call=rid)
        con.execute("INSERT INTO credit_reservations VALUES(?,?,?,?)", (rid, cid, amount, now + LEASE))
    return rid


def settle(con, rid, status, elapsed):
    row = con.execute("SELECT * FROM request_logs WHERE id=? AND status='pending'", (rid,)).fetchone()
    if not row:
        return None  # Already recovered. Never deliver the late result or debit again.
    con.execute("UPDATE request_logs SET status=?,duration_ms=? WHERE id=?", (status, elapsed, rid))
    cid = row["client_id"]
    if row["source"] == "paid":
        if status == "success":
            ledger(con, cid, 0, "capture", call=rid)
        else:
            ledger(con, cid, row["cost"], "release", call=rid)
        con.execute("DELETE FROM credit_reservations WHERE request_id=?", (rid,))
    return row


def finish(rid, status, elapsed):
    with write() as con:
        row = settle(con, rid, status, elapsed)
        if not row:
            raise GatewayError(
                "provider_timeout", "The request expired. Any held credits were restored.", 504
            )
        account = snapshot(row["client_id"], int(time.time()))
        if not account:
            return None
        return dict(
            source=row["source"],
            credits_used=row["cost"] if status == "success" else 0,
            credits_remaining=account["paid_credits"],
            free_remaining=account["remaining"],
        )


def recover():
    cutoff = int(time.time()) - LEASE
    stale = "SELECT id FROM request_logs WHERE status='pending' AND started<=?"
    if not db().execute(stale + " LIMIT 1", (cutoff,)).fetchone():
        return 0
    with write() as con:
        rows = con.execute(stale, (cutoff,)).fetchall()
        for row in rows:
            settle(con, row["id"], "expired", None)
        return len(rows)
