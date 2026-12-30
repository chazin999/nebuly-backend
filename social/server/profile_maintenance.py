"""Reversible, operator-requested profile archival for PostgreSQL."""
import os
from psycopg.types.json import Jsonb

# Columns are fixed so an archive can be restored without touching other profiles.
SPECS = {
    "users": ("sub", "username", "display_name", "bio", "accent", "privacy", "show",
              "avatar", "banner", "extras", "created_at"),
    "friendships": ("a", "b", "status", "requester", "created_at"),
    "blocks": ("blocker", "blocked", "created_at"),
    "reports": ("id", "reporter", "target", "reason", "created_at"),
    "notifications": ("id", "owner", "kind", "actor", "created_at", "read"),
}
WHERE = {
    "users": "sub=%s",
    "friendships": "a=%s OR b=%s",
    "blocks": "blocker=%s OR blocked=%s",
    "reports": "reporter=%s OR target=%s",
    "notifications": "owner=%s OR actor=%s",
}


def archive(conn, username):
    with conn.transaction():
        conn.execute("""CREATE TABLE IF NOT EXISTS nebuly104_profile_archive (
            username TEXT PRIMARY KEY, payload JSONB NOT NULL,
            archived_at TIMESTAMPTZ NOT NULL DEFAULT now())""")
        row = conn.execute("SELECT sub FROM nebuly104_users WHERE lower(username)=lower(%s) FOR UPDATE",
                           (username,)).fetchone()
        if not row:
            return "absent"
        sub = row["sub"]
        payload = {}
        for table in SPECS:
            args = (sub,) * WHERE[table].count("%s")
            payload[table] = conn.execute(
                "SELECT * FROM nebuly104_" + table + " WHERE " + WHERE[table], args).fetchall()
        conn.execute("INSERT INTO nebuly104_profile_archive(username,payload) VALUES(lower(%s),%s)",
                     (username, Jsonb(payload)))
        for table in ("notifications", "reports", "blocks", "friendships", "users"):
            args = (sub,) * WHERE[table].count("%s")
            conn.execute("DELETE FROM nebuly104_" + table + " WHERE " + WHERE[table], args)
        return "archived"


def restore(conn, username):
    with conn.transaction():
        row = conn.execute("SELECT payload FROM nebuly104_profile_archive WHERE username=lower(%s) FOR UPDATE",
                           (username,)).fetchone()
        if not row:
            return "absent"
        for table, columns in SPECS.items():
            names = ",".join('"' + c + '"' for c in columns)
            placeholders = ",".join("%s" for _ in columns)
            for item in row["payload"][table]:
                conn.execute("INSERT INTO nebuly104_" + table + "(" + names + ") VALUES(" + placeholders + ")",
                             tuple(item[c] for c in columns))
        conn.execute("DELETE FROM nebuly104_profile_archive WHERE username=lower(%s)", (username,))
        return "restored"


def run(conn):
    target = os.environ.get("NEBULY_ARCHIVE_PROFILE", "").strip()
    restore_target = os.environ.get("NEBULY_RESTORE_PROFILE", "").strip()
    if target:
        print("Profile archive:", archive(conn, target), flush=True)
    if restore_target:
        print("Profile restore:", restore(conn, restore_target), flush=True)
