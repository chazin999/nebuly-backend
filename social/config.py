import os


def _flag(name, default=False):
    return os.environ.get(name, "1" if default else "0").strip().lower() in ("1", "true", "yes", "on")


class Settings:
    """Toda a configuração vem de variáveis de ambiente (nenhum segredo no código)."""

    def __init__(self, env=None):
        e = env if env is not None else os.environ
        g = lambda k, d="": (e.get(k, d) or d).strip()
        self.database_url = g("DATABASE_URL", "sqlite:///nebuly_social.db")
        self.google_client_ids = {x.strip() for x in g("NEBULY_GOOGLE_CLIENT_IDS").split(",") if x.strip()}
        self.dev_auth = g("NEBULY_DEV_AUTH", "0").lower() in ("1", "true")
        self.cors_origins = {x.strip() for x in g("CORS_ORIGINS").split(",") if x.strip()}
        self.rate_limit_per_min = int(g("RATE_LIMIT_PER_MIN", "120"))
        self.anon_rate_limit_per_min = int(g("ANON_RATE_LIMIT_PER_MIN", "60"))
        self.sse_keepalive_s = float(g("SSE_KEEPALIVE_S", "25"))
        self.log_level = g("LOG_LEVEL", "INFO").upper()
