"""Identidade = ID token do Google (verificado aqui). Nenhuma senha é armazenada."""
import hashlib
import json
import threading
import time
import urllib.parse
import urllib.request

ISSUERS = {"accounts.google.com", "https://accounts.google.com"}


class TokenVerifier:
    def __init__(self, settings, fetch=None):
        self.s = settings
        self.cache, self.lock = {}, threading.Lock()
        self._fetch = fetch or self._fetch_tokeninfo

    @staticmethod
    def _fetch_tokeninfo(token):
        url = "https://oauth2.googleapis.com/tokeninfo?id_token=" + urllib.parse.quote(token)
        with urllib.request.urlopen(url, timeout=6) as r:
            return json.loads(r.read().decode())

    def verify(self, token: str):
        """Devolve o 'sub' do Google ou None. Resultados válidos ficam em cache até a expiração do token."""
        if not token or len(token) > 4096:
            return None
        if self.s.dev_auth and token.startswith("dev:") and len(token) > 4:
            return token[4:]
        if not self.s.google_client_ids:
            return None
        key = hashlib.sha256(token.encode()).hexdigest()
        now = time.time()
        with self.lock:
            hit = self.cache.get(key)
            if hit and hit[1] > now:
                return hit[0]
        try:
            info = self._fetch(token)
            if info.get("aud") in self.s.google_client_ids and info.get("iss") in ISSUERS and int(info.get("exp", 0)) > now and info.get("sub"):
                with self.lock:
                    if len(self.cache) > 2000:
                        self.cache.clear()
                    self.cache[key] = (info["sub"], min(int(info["exp"]), now + 3000))
                return info["sub"]
        except Exception:
            return None
        return None
