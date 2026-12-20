"""Shared UTC quota accounting for customer pages and API requests."""
from datetime import datetime, timezone


DAY = 86_400


def snapshot(connection, client_id, now):
    start = now - now % DAY
    row = connection.execute("""
        SELECT c.name, c.request_limit, COALESCE(u.request_count, 0) AS used,
               s.provider, s.model, k.provider IS NOT NULL AS configured
        FROM clients c
        JOIN settings s ON s.id = 1
        LEFT JOIN provider_keys k ON k.provider = s.provider
        LEFT JOIN client_usage u ON u.client_id = c.id AND u.window_start = ?
        WHERE c.id = ? AND c.revoked_at IS NULL
    """, (start, client_id)).fetchone()
    if row is None:
        return None
    return {
        "name": row["name"], "provider": row["provider"], "model": row["model"],
        "configured": bool(row["configured"]), "daily_limit": row["request_limit"],
        "used": row["used"], "remaining": max(0, row["request_limit"] - row["used"]),
        "resets_at": datetime.fromtimestamp(start + DAY, timezone.utc).isoformat().replace("+00:00", "Z"),
    }


def reserve(connection, client, clock):
    # Serialize the check and increment across WSGI workers. Release the write
    # lock before contacting the provider. Recheck rotation and revocation here.
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        now = int(clock())
        start = now - now % DAY
        row = connection.execute("""
            SELECT c.request_limit, COALESCE(u.request_count, 0) AS used
            FROM clients c LEFT JOIN client_usage u
              ON u.client_id = c.id AND u.window_start = ?
            WHERE c.id = ? AND c.key_hash = ? AND c.revoked_at IS NULL
        """, (start, client["id"], client["key_hash"])).fetchone()
        if row is None:
            return None
        if row["used"] >= row["request_limit"]:
            return start + DAY - now
        connection.execute("""
            INSERT INTO client_usage(client_id, window_start, request_count) VALUES(?, ?, ?)
            ON CONFLICT(client_id) DO UPDATE SET
              window_start = excluded.window_start, request_count = excluded.request_count
        """, (client["id"], start, row["used"] + 1))
        return 0
