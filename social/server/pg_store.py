"""PostgreSQL persistence for the Nebuly social service."""
import json
import re
import psycopg
from psycopg.rows import dict_row

TABLES = ("users", "friendships", "blocks", "reports", "notifications")


class PgStore:
    def __init__(self, url):
        self.conn = psycopg.connect(url, row_factory=dict_row)
        self.initialize()
        try:
            from .profile_maintenance import run
        except ImportError:
            from profile_maintenance import run
        run(self.conn)

    def execute(self, sql, args=()):
        sql = re.sub(r"\b(" + "|".join(TABLES) + r")\b", lambda m: "nebuly104_" + m[0], sql)
        sql = re.sub(r'(?<!")\b(show|read)\b(?!")', lambda m: '"' + m[0] + '"', sql)
        ignore = "INSERT OR IGNORE" in sql
        sql = sql.replace("INSERT OR IGNORE", "INSERT").replace("?", "%s")
        if ignore:
            sql += " ON CONFLICT DO NOTHING"
        return self.conn.execute(sql, args)

    def commit(self):
        self.conn.commit()

    def rollback(self):
        self.conn.rollback()

    def initialize(self):
        statements = [
            """CREATE TABLE IF NOT EXISTS nebuly104_users (
              sub TEXT PRIMARY KEY, username TEXT, display_name TEXT NOT NULL DEFAULT '',
              bio TEXT NOT NULL DEFAULT '', accent BIGINT NOT NULL DEFAULT 4286242047,
              privacy TEXT NOT NULL DEFAULT '{}', "show" TEXT NOT NULL DEFAULT '{}',
              avatar TEXT NOT NULL DEFAULT '', banner TEXT NOT NULL DEFAULT '',
              extras TEXT NOT NULL DEFAULT '{}', created_at DOUBLE PRECISION NOT NULL)""",
            "CREATE UNIQUE INDEX IF NOT EXISTS nebuly104_username ON nebuly104_users (lower(username))",
            """CREATE TABLE IF NOT EXISTS nebuly104_friendships (
              a TEXT NOT NULL, b TEXT NOT NULL, status TEXT NOT NULL, requester TEXT NOT NULL,
              created_at DOUBLE PRECISION NOT NULL, PRIMARY KEY(a,b))""",
            """CREATE TABLE IF NOT EXISTS nebuly104_blocks (
              blocker TEXT NOT NULL, blocked TEXT NOT NULL, created_at DOUBLE PRECISION NOT NULL,
              PRIMARY KEY(blocker,blocked))""",
            """CREATE TABLE IF NOT EXISTS nebuly104_reports (
              id BIGSERIAL PRIMARY KEY, reporter TEXT NOT NULL, target TEXT NOT NULL,
              reason TEXT NOT NULL, created_at DOUBLE PRECISION NOT NULL)""",
            """CREATE TABLE IF NOT EXISTS nebuly104_notifications (
              id BIGSERIAL PRIMARY KEY, owner TEXT NOT NULL, kind TEXT NOT NULL,
              actor TEXT NOT NULL, created_at DOUBLE PRECISION NOT NULL, "read" INTEGER NOT NULL DEFAULT 0)""",
            "CREATE TABLE IF NOT EXISTS nebuly104_migrations (name TEXT PRIMARY KEY)",
        ]
        with self.conn.transaction():
            self.conn.execute("SELECT pg_advisory_xact_lock(104104)")
            for sql in statements:
                self.conn.execute(sql)
            if self.conn.execute("SELECT 1 FROM nebuly104_migrations WHERE name='legacy'").fetchone():
                return
            existing = {t for t in TABLES if self.conn.execute(
                "SELECT to_regclass(%s) AS name", ("public." + t,)).fetchone()["name"]}
            users = self.conn.execute("SELECT * FROM public.users").fetchall() if "users" in existing else []
            by_name = {}
            for u in users:
                if u.get("username"):
                    by_name[u["username"].lower()] = u["sub"]
                self.execute("""INSERT INTO users(sub,username,display_name,bio,accent,privacy,"show",avatar,banner,extras,created_at)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT DO NOTHING""",
                    (u["sub"], u.get("username"), u.get("display_name", ""), u.get("bio", ""),
                     u.get("accent", 4286242047), u.get("privacy") or "{}",
                     u.get("show_flags") or "{}", u.get("avatar") or "", u.get("banner") or "",
                     u.get("extras") or "{}", u.get("created_at") or 0))
            for table, cols in (("friendships", ("a","b","status","requester","created_at")),
                                ("blocks", ("blocker","blocked","created_at")),
                                ("reports", ("reporter","target","reason","created_at"))):
                if table not in existing:
                    continue
                for r in self.conn.execute("SELECT * FROM public." + table).fetchall():
                    self.execute("INSERT INTO " + table + "(" + ",".join(cols) + ") VALUES(" +
                                 ",".join("?" for _ in cols) + ")", tuple(r[c] for c in cols))
            if "notifications" in existing:
                for r in self.conn.execute("SELECT * FROM public.notifications").fetchall():
                    try:
                        payload = json.loads(r.get("payload") or "{}")
                        actor = by_name.get(str(payload.get("username", "")).lower())
                        if actor:
                            self.execute('INSERT INTO notifications(owner,kind,actor,created_at,"read") VALUES(?,?,?,?,?)',
                                         (r["user_sub"], r["type"], actor, r["created_at"], int(r.get("read_at") is not None)))
                    except (TypeError, ValueError):
                        continue
            self.conn.execute("INSERT INTO nebuly104_migrations(name) VALUES('legacy')")
