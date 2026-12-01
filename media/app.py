"""Serviço de download/metadados do Nebuly (Flask + yt-dlp + FFmpeg). Roda no plano gratuito do Render: nada é guardado em disco
permanentemente (cada download usa uma pasta temporária apagada ao terminar) e só 1 download por vez (memória de 512 MB)."""
import json
import logging
import os
import re
import shutil
import tempfile
import threading
import time
import uuid
from collections import defaultdict, deque
from urllib.parse import quote

from flask import Flask, Response, g, jsonify, request
from werkzeug.exceptions import HTTPException

import planner
import policy
import urlguard
from auth import TokenVerifier
from config import Settings
from runner import RunnerError, YtDlpRunner

log = logging.getLogger("nebuly.media")


class RateLimiter:
    def __init__(self, per_min):
        self.per_min, self.hits, self.lock = per_min, defaultdict(deque), threading.Lock()

    def allow(self, key):
        t = time.time()
        with self.lock:
            q = self.hits[key]
            while q and t - q[0] > 60:
                q.popleft()
            if len(q) >= self.per_min:
                return False
            q.append(t)
            if len(self.hits) > 5000:
                self.hits.clear()
            return True


class ApiError(Exception):
    def __init__(self, code, message, kind="ERROR"):
        super().__init__(message)
        self.code, self.message, self.kind = code, message, kind


def create_app(settings=None, runner=None, verifier=None, resolver=urlguard.default_resolver):
    s = settings or Settings()
    logging.basicConfig(level=getattr(logging, s.log_level, logging.INFO), format="%(asctime)s %(levelname)s %(name)s %(message)s")
    app = Flask(__name__)
    app.config["MAX_CONTENT_LENGTH"] = 8 * 1024
    runner, verifier = runner or YtDlpRunner(), verifier or TokenVerifier(s)
    user_rl, anon_rl = RateLimiter(s.rate_limit_per_min), RateLimiter(s.anon_rate_limit_per_min)
    slots = threading.BoundedSemaphore(max(1, s.max_concurrent_downloads))
    cache, cache_lock = {}, threading.Lock()
    if s.dev_auth:
        log.warning("NEBULY_DEV_AUTH ligado: aceite apenas em testes locais, NUNCA em produção")
    app.extensions.update(settings=s, runner=runner, slots=slots)

    def ip():
        return (request.headers.get("X-Forwarded-For", request.remote_addr or "?").split(",")[0]).strip()

    @app.before_request
    def _before():
        g.t0, g.rid, g.sub = time.time(), uuid.uuid4().hex[:8], None
        if request.method == "OPTIONS" or request.path == "/v1/health":
            return None
        auth = request.headers.get("Authorization", "")
        if not auth.startswith("Bearer "):
            if not anon_rl.allow("ip:" + ip()):
                raise ApiError(429, "Muitas requisições", "RATE_LIMIT")
            raise ApiError(401, "Token ausente", "UNAUTHORIZED")
        sub = verifier.verify(auth[7:])
        if not sub:
            anon_rl.allow("ip:" + ip())
            raise ApiError(401, "Token inválido ou expirado", "UNAUTHORIZED")
        if not user_rl.allow(sub):
            raise ApiError(429, "Muitas requisições", "RATE_LIMIT")
        g.sub = sub

    @app.after_request
    def _after(resp):
        origin = request.headers.get("Origin")
        if origin and origin in s.cors_origins:
            resp.headers.update({"Access-Control-Allow-Origin": origin, "Vary": "Origin", "Access-Control-Allow-Headers": "Authorization, Content-Type", "Access-Control-Allow-Methods": "GET, POST, OPTIONS"})
        resp.headers["X-Content-Type-Options"] = "nosniff"
        log.info("%s %s %s %dms rid=%s", request.method, request.path, resp.status_code, int((time.time() - g.get("t0", time.time())) * 1000), g.get("rid"))
        return resp

    @app.errorhandler(ApiError)
    def _api(e):
        return jsonify({"error": e.message, "code": e.kind}), e.code

    @app.errorhandler(HTTPException)
    def _http(e):
        return jsonify({"error": e.description, "code": "NOT_FOUND" if e.code == 404 else "BAD_REQUEST"}), e.code

    @app.errorhandler(Exception)
    def _boom(e):
        log.exception("erro interno rid=%s", g.get("rid"))
        return jsonify({"error": "Erro interno", "code": "INTERNAL"}), 500

    def guard(url):
        try:
            return urlguard.check(url, resolver)
        except urlguard.Blocked as e:
            raise ApiError(400, str(e), "BLOCKED")

    def runner_call(fn, *a):
        try:
            return fn(*a)
        except RunnerError as e:
            code = {"UNSUPPORTED": 422, "RESTRICTED": 403, "GEO": 403, "BOT_CHECK": 502, "NETWORK": 502, "TIMEOUT": 504, "RATE_LIMIT": 429, "FILTERED": 422, "EXTRACTOR_BROKEN": 502}.get(e.kind, 502)
            raise ApiError(code, str(e), e.kind)

    def analyze(url):
        url = guard(url)
        key = url.lower()
        with cache_lock:
            hit = cache.get(key)
            if hit and hit[0] > time.time():
                return hit[1]
        info = policy.normalize_info(runner_call(runner.dump_json, url, s.analyze_timeout_s))
        with cache_lock:
            if len(cache) > 200:
                cache.clear()
            cache[key] = (time.time() + 600, info)
        return info

    def decision(info):
        ok, basis, reason = policy.decide(info, s.authorized_domains, s.authorized_channels, s.max_duration_min)
        return {"allowed": ok, "basis": basis, "reason": reason}

    # ---------------------------------------------------------------- rotas
    @app.get("/v1/health")
    def health():
        return jsonify({"ok": True, "ytdlp": runner.version(), "ffmpeg": runner.ffmpeg_available() if hasattr(runner, "ffmpeg_available") else None})

    @app.get("/v1/capabilities")
    def capabilities():
        return jsonify({
            "providers": [
                {"id": "ytdlp", "available": True, "version": runner.version(), "note": "1000+ sites; metadados e download (com regra de autorização)"},
                {"id": "gallery-dl", "available": False, "note": "não instalado: GPL-2.0 e uso de memória; imagens/galerias não suportadas"},
                {"id": "instaloader", "available": False, "note": "não instalado: exige login e raspagem que o Instagram não permite"},
                {"id": "cobalt", "available": False, "note": "não instalado: exige instância própria (AGPL-3.0)"},
            ],
            "limits": {"maxDurationMin": s.max_duration_min, "maxDownloadMb": s.max_download_mb, "maxConcurrentDownloads": s.max_concurrent_downloads},
            "authorization": {"creativeCommons": True, "authorizedDomains": len(s.authorized_domains), "authorizedChannels": len(s.authorized_channels)},
            "streaming": False,
        })

    @app.get("/v1/search")
    def search():
        q = (request.args.get("q") or "").strip()
        source = request.args.get("source", "youtube")
        if not 2 <= len(q) <= 100 or any(ord(c) < 32 for c in q):
            raise ApiError(400, "A pesquisa precisa ter de 2 a 100 caracteres.", "BAD_REQUEST")
        if source not in ("youtube", "soundcloud"):
            raise ApiError(400, "source deve ser youtube ou soundcloud", "BAD_REQUEST")
        try:
            limit = max(1, min(int(request.args.get("limit", 10)), 20))
        except ValueError:
            raise ApiError(400, "limit inválido", "BAD_REQUEST")
        entries = runner_call(runner.search, q, source, limit, s.analyze_timeout_s)
        items = [{"id": e.get("id"), "title": (e.get("title") or "")[:300], "uploader": e.get("uploader") or e.get("channel"), "durationSec": int(e["duration"]) if isinstance(e.get("duration"), (int, float)) else None,
                  "url": e.get("url") or e.get("webpage_url"), "thumbnail": next((t.get("url") for t in (e.get("thumbnails") or []) if isinstance(t, dict) and str(t.get("url", "")).startswith("https://")), None)} for e in entries if isinstance(e, dict) and e.get("id")]
        return jsonify({"items": items, "source": source})

    @app.get("/v1/analyze")
    def analyze_route():
        info = analyze(request.args.get("url", ""))
        d = decision(info)
        out = {k: info[k] for k in ("id", "extractor", "title", "uploader", "channelId", "durationSec", "thumbnail", "webpageUrl", "domain", "license", "isLive", "isPlaylist")}
        out["heights"] = sorted({f["height"] for f in info["formats"] if f["video"] and f["height"]}, reverse=True)
        out["hasAudio"] = any(f["audio"] for f in info["formats"]); out["hasVideo"] = any(f["video"] for f in info["formats"])
        out["audioFormats"] = [k for k in planner.AUDIO]; out["containers"] = list(planner.CONTAINERS)
        out["authorization"] = d
        return jsonify(out)

    @app.post("/v1/download")
    def download():
        b = request.get_json(silent=True)
        if not isinstance(b, dict):
            raise ApiError(400, "JSON inválido", "BAD_REQUEST")
        try:
            choice = planner.parse_choice(b)
        except planner.BadChoice as e:
            raise ApiError(400, str(e), "BAD_REQUEST")
        info = analyze(b.get("url", ""))
        d = decision(info)
        if not d["allowed"]:
            raise ApiError(403, d["reason"], "NOT_AUTHORIZED")
        if not slots.acquire(blocking=False):
            raise ApiError(429, "O servidor está processando outro download. Tente de novo em instantes.", "BUSY")
        workdir = tempfile.mkdtemp(prefix="nebuly-dl-")
        released = False

        def cleanup():
            nonlocal released
            shutil.rmtree(workdir, ignore_errors=True)  # nada de arquivos permanentes
            if not released:
                released = True
                slots.release()

        try:
            runner_call(runner.download, info["webpageUrl"] or b["url"], planner.build_download_args(choice, workdir, s.max_download_mb, s.max_duration_min), s.job_timeout_s)
            files = [(n, os.path.getsize(os.path.join(workdir, n))) for n in os.listdir(workdir) if os.path.isfile(os.path.join(workdir, n))]
            name = planner.pick_output(files, choice["kind"] == "audio")
            if not name:
                raise ApiError(502, "O yt-dlp terminou, mas nenhum arquivo foi gerado.", "NO_OUTPUT")
            path = os.path.join(workdir, name)
            size = os.path.getsize(path)
            if s.max_download_mb and size > s.max_download_mb * 1024 * 1024:
                raise ApiError(413, "O arquivo gerado passa do limite do servidor.", "TOO_LARGE")
        except BaseException:
            cleanup()
            raise
        ext = name.rsplit(".", 1)[-1].lower()
        pretty = re.sub(r"[^\w .()\-]+", "_", info["title"], flags=re.UNICODE).strip(" ._")[:100] or "download"

        def stream():
            try:
                with open(path, "rb") as f:
                    while True:
                        chunk = f.read(64 * 1024)
                        if not chunk:
                            break
                        yield chunk
            finally:
                cleanup()

        log.info("download concluído id=%s ext=%s bytes=%d basis=%s", info["id"], ext, size, d["basis"])
        return Response(stream(), mimetype=planner.MIME.get(ext, "application/octet-stream"), headers={
            "Content-Length": str(size), "Content-Disposition": "attachment; filename*=UTF-8''%s" % quote("%s.%s" % (pretty, ext)),
            "X-Nebuly-Basis": d["basis"] or "", "Cache-Control": "no-store"})

    return app
