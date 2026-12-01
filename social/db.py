"""Camada de banco: PostgreSQL (psycopg 3) em produção e SQLite nos testes, com a mesma SQL (parâmetros '?')."""
import contextlib
import os
import re
import sqlite3
import time
import uuid


def new_id() -> str:
    return uuid.uuid4().hex


def now() -> int:
    return int(time.time())


class Conn:
    def __init__(self, raw, is_pg):
        self.raw, self.is_pg = raw, is_pg

    def _sql(self, sql):
        return sql.replace("?", "%s") if self.is_pg else sql

    def one(self, sql, params=()):
        cur = self.raw.execute(self._sql(sql), params)
        row = cur.fetchone()
        return dict(row) if row is not None else None

    def all(self, sql, params=()):
        return [dict(r) for r in self.raw.execute(self._sql(sql), params).fetchall()]

    def run(self, sql, params=()):
        return self.raw.execute(self._sql(sql), params).rowcount

    def commit(self): self.raw.commit()
    def rollback(self): self.raw.rollback()
    def close(self): self.raw.close()


class Database:
    def __init__(self, url):
        self.url = url
        self.is_pg = url.startswith(("postgres://", "postgresql://"))
        if not self.is_pg and not url.startswith("sqlite:///"):
            raise ValueError("DATABASE_URL deve começar com postgresql:// ou sqlite:///")

    def connect(self) -> Conn:
        if self.is_pg:
            import psycopg
            from psycopg.rows import dict_row
            url = re.sub(r"^postgres://", "postgresql://", self.url)
            return Conn(psycopg.connect(url, row_factory=dict_row, connect_timeout=10), True)
        path = self.url[len("sqlite:///"):]
        raw = sqlite3.connect(path, timeout=15, check_same_thread=False)
        raw.row_factory = sqlite3.Row
        raw.execute("PRAGMA foreign_keys=ON")
        if path not in (":memory:", ""):
            raw.execute("PRAGMA journal_mode=WAL")
        return Conn(raw, False)

    @contextlib.contextmanager
    def session(self):
        """Uma transação por uso: confirma ao sair sem erro, desfaz se houver exceção."""
        c = self.connect()
        try:
            yield c
            c.commit()
        except BaseException:
            c.rollback()
            raise
        finally:
            c.close()


def migrate(db: Database, directory: str, log=print) -> list:
    """Aplica migrations/NNN_*.sql em ordem, uma única vez cada (tabela schema_migrations). Idempotente."""
    applied = []
    with db.session() as c:
        c.run("CREATE TABLE IF NOT EXISTS schema_migrations (version TEXT PRIMARY KEY, applied_at BIGINT NOT NULL)")
        done = {r["version"] for r in c.all("SELECT version FROM schema_migrations")}
        for name in sorted(f for f in os.listdir(directory) if re.fullmatch(r"\d{3}_.*\.sql", f)):
            if name in done:
                continue
            body = "\n".join(l for l in open(os.path.join(directory, name), encoding="utf-8").read().splitlines() if not l.strip().startswith("--"))
            for stmt in [s.strip() for s in body.split(";") if s.strip()]:
                c.run(stmt)
            c.run("INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)", (name, now()))
            applied.append(name)
            log("migration aplicada: %s" % name)
    return applied
