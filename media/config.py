import os


class Settings:
    """Configuração 100% por variáveis de ambiente. Nenhum segredo no código ou no APK."""

    def __init__(self, env=None):
        e = env if env is not None else os.environ
        g = lambda k, d="": (e.get(k, d) or d).strip()
        lst = lambda k: {x.strip().lower() for x in g(k).split(",") if x.strip()}
        self.google_client_ids = {x.strip() for x in g("NEBULY_GOOGLE_CLIENT_IDS").split(",") if x.strip()}
        self.dev_auth = g("NEBULY_DEV_AUTH", "0").lower() in ("1", "true")
        self.cors_origins = {x.strip() for x in g("CORS_ORIGINS").split(",") if x.strip()}
        self.rate_limit_per_min = int(g("RATE_LIMIT_PER_MIN", "30"))
        self.anon_rate_limit_per_min = int(g("ANON_RATE_LIMIT_PER_MIN", "30"))
        # Plataformas públicas suportadas e domínios adicionais configurados pelo dono do servidor.
        self.authorized_domains = lst("AUTHORIZED_DOMAINS")
        self.authorized_channels = lst("AUTHORIZED_CHANNELS")   # formato extrator:id, ex.: youtube:UCxxxx
        self.max_duration_min = int(g("MAX_DURATION_MIN", "20"))
        self.max_download_mb = int(g("MAX_DOWNLOAD_MB", "80"))
        self.max_concurrent_downloads = int(g("MAX_CONCURRENT_DOWNLOADS", "1"))
        # Endereços opcionais para APIs mantidas como serviços separados.
        self.cobalt_api_url = g("COBALT_API_URL", "http://127.0.0.1:9001").rstrip("/")
        self.cobalt_public_url = g("COBALT_PUBLIC_URL", "https://nebuly-media.onrender.com/v1/cobalt").rstrip("/")
        self.universal_downloader_api_url = g("UNIVERSAL_DOWNLOADER_API_URL", "http://127.0.0.1:3000").rstrip("/")
        self.job_timeout_s = int(g("JOB_TIMEOUT_S", "600"))
        self.analyze_timeout_s = int(g("ANALYZE_TIMEOUT_S", "60"))
        self.log_level = g("LOG_LEVEL", "INFO").upper()
