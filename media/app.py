"""Serviço de download/metadados do Nebuly (Flask, yt-dlp, gallery-dl, Instaloader, Cobalt e universalDownloader). Nada fica em disco
permanentemente (cada download usa uma pasta temporária apagada ao terminar) e só 1 download por vez (memória de 512 MB)."""
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
import requests
from collections import defaultdict, deque
from urllib.parse import quote, urlparse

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

    def alternate_media(url, choice, workdir):
        """Fallbacks for approved links the primary yt-dlp extractor cannot finish."""
        audio = choice["kind"] == "audio"
        extensions = {"mp3", "m4a", "opus", "aac", "wav", "flac", "ogg", "oga", "weba"} if audio else {"mp4", "mkv", "webm", "mov", "m4v"}

        def save_stream(stream, suggested="", fallback="download"):
            disposition = stream.headers.get("Content-Disposition", "")
            match = re.search(r"filename\*=UTF-8''([^;]+)|filename=\"?([^;\"]+)", disposition, re.I)
            header_name = (match.group(1) or match.group(2)) if match else ""
            name = os.path.basename(header_name or suggested or fallback)
            ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
            if ext not in extensions:
                ext = (choice["audioFormat"] if audio and choice["audioFormat"] in extensions else "m4a") if audio else choice["container"]
            base = re.sub(r"[^\w .()\-]+", "_", name.rsplit(".", 1)[0], flags=re.UNICODE).strip(" ._")[:100] or fallback
            path = os.path.join(workdir, "%s.%s" % (base, ext))
            written = 0
            cap = s.max_download_mb * 1024 * 1024 if s.max_download_mb else 0
            try:
                with open(path, "wb") as f:
                    for chunk in stream.iter_content(64 * 1024):
                        if not chunk:
                            continue
                        written += len(chunk)
                        if cap and written > cap:
                            raise ApiError(413, "O arquivo passa do limite do servidor.", "TOO_LARGE")
                        f.write(chunk)
            except BaseException:
                try: os.unlink(path)
                except OSError: pass
                raise
            if written == 0:
                raise ApiError(502, "O provedor retornou um arquivo vazio.", "NO_OUTPUT")
            return path

        errors = []
        try:
            request_body = {
                "url": url,
                "downloadMode": "audio" if audio else "auto",
                "audioFormat": choice["audioFormat"] if choice["audioFormat"] in ("best", "mp3", "ogg", "wav", "opus") else "mp3",
                "audioBitrate": str(choice["bitrateKbps"]),
                "videoQuality": str(choice["height"] or "max"),
                "filenameStyle": "pretty",
            }
            meta = requests.post(s.cobalt_api_url + "/", json=request_body, headers={"Accept": "application/json"}, timeout=(10, s.analyze_timeout_s))
            meta.raise_for_status()
            payload = meta.json()
            target = payload.get("url") if payload.get("status") in ("tunnel", "redirect") else None
            if target:
                if target.startswith(s.cobalt_public_url + "/"):
                    target = s.cobalt_api_url + target[len(s.cobalt_public_url):]
                else:
                    target = guard(target)
                media = requests.get(target, timeout=(10, s.job_timeout_s), stream=True)
                try:
                    media.raise_for_status()
                    save_stream(media, payload.get("filename", ""), "cobalt")
                    return True
                finally:
                    media.close()
            errors.append("Cobalt não retornou um único arquivo direto")
        except ApiError:
            raise
        except (requests.RequestException, ValueError, KeyError) as e:
            errors.append("Cobalt: %s" % type(e).__name__)

        uhost = urlparse(url).hostname.lower().removeprefix("www.") if urlparse(url).hostname else ""
        platform = next((p for suffix, p in (("instagram.com", "meta"), ("facebook.com", "meta"), ("youtube.com", "youtube"), ("youtu.be", "youtube"), ("tiktok.com", "tiktok"), ("twitter.com", "twitter"), ("x.com", "twitter"), ("pinterest.com", "pinterest"), ("reddit.com", "reddit"), ("soundcloud.com", "soundcloud"), ("spotify.com", "spotify"), ("threads.net", "threads"), ("terabox.com", "terabox")) if uhost == suffix or uhost.endswith("." + suffix)), None)
        if platform:
            try:
                response = requests.get(s.universal_downloader_api_url + "/api/%s/download" % platform, params={"url": url}, timeout=(10, s.analyze_timeout_s))
                response.raise_for_status()
                data = response.json().get("data")
                sections = ("audios", "audio", "downloads") if audio else ("videos", "video", "downloads")
                candidates = []
                for section in sections:
                    value = data.get(section) if isinstance(data, dict) else None
                    if isinstance(value, list): candidates.extend(item for item in value if isinstance(item, dict))
                    elif isinstance(value, dict): candidates.append(value)
                if isinstance(data, dict) and isinstance(data.get("downloads"), list):
                    candidates.extend(item for item in data["downloads"] if isinstance(item, dict))
                candidate = next((item for item in candidates if isinstance(item.get("url"), str) and item["url"].startswith(("https://", "http://"))), None)
                if candidate:
                    target = guard(candidate["url"])
                    media = requests.get(target, timeout=(10, s.job_timeout_s), stream=True)
                    try:
                        media.raise_for_status()
                        save_stream(media, candidate.get("format", ""), "universal")
                        return True
                    finally:
                        media.close()
                errors.append("universalDownloader não retornou link de mídia direto")
            except ApiError:
                raise
            except (requests.RequestException, ValueError, KeyError) as e:
                errors.append("universalDownloader: %s" % type(e).__name__)
        log.info("fallback de mídia sem saída: %s", "; ".join(errors))
        return False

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
        return jsonify({"ok": True, "ytdlp": runner.version(), "ffmpeg": runner.ffmpeg_available() if hasattr(runner, "ffmpeg_available") else None,
                        "galleryDl": shutil.which("gallery-dl") is not None, "instaloader": shutil.which("instaloader") is not None,
                        "cobalt": bool(s.cobalt_api_url), "universalDownloader": bool(s.universal_downloader_api_url)})

    @app.get("/v1/capabilities")
    def capabilities():
        return jsonify({
            "providers": [
                {"id": "ytdlp", "available": True, "version": runner.version(), "note": "1000+ sites; metadados e download (com regra de autorização)"},
                {"id": "gallery-dl", "available": shutil.which("gallery-dl") is not None, "note": "download de galerias e coleções"},
                {"id": "instaloader", "available": shutil.which("instaloader") is not None, "note": "download de conteúdo público do Instagram"},
                {"id": "cobalt", "available": bool(s.cobalt_api_url), "note": "instância própria, acessível pelo backend autenticado"},
                {"id": "universalDownloader", "available": bool(s.universal_downloader_api_url), "note": "instância interna, acessível pelo backend autenticado"},
            ],
            "limits": {"maxDurationMin": s.max_duration_min, "maxDownloadMb": s.max_download_mb, "maxConcurrentDownloads": s.max_concurrent_downloads},
            "authorization": {"creativeCommons": True, "authorizedDomains": len(s.authorized_domains), "authorizedChannels": len(s.authorized_channels)},
            "streaming": False,
        })

    @app.post("/v1/providers/<provider>/download")
    def provider_download(provider):
        """Baixa pelo provedor indicado; o cliente recebe um ZIP temporário sem persistência."""
        if provider not in ("gallery-dl", "instaloader", "cobalt", "universalDownloader"):
            raise ApiError(404, "Provedor desconhecido", "NOT_FOUND")
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            raise ApiError(400, "JSON inválido", "BAD_REQUEST")
        url = guard(body.get("url", ""))
        host = url.split("/", 3)[2].lower().removeprefix("www.")
        if not any(host == domain.removeprefix("www.") or host.endswith("." + domain.removeprefix("www.")) for domain in s.authorized_domains):
            raise ApiError(403, "Esta fonte não está autorizada no servidor.", "NOT_AUTHORIZED")
        if not slots.acquire(blocking=False):
            raise ApiError(429, "O servidor está processando outro download. Tente de novo em instantes.", "BUSY")
        released = False

        def release_slot():
            nonlocal released
            if not released:
                released = True
                slots.release()

        if provider in ("cobalt", "universalDownloader"):
            base = s.cobalt_api_url if provider == "cobalt" else s.universal_downloader_api_url
            if not base:
                release_slot()
                raise ApiError(503, "A API deste provedor não está configurada no servidor.", "PROVIDER_UNAVAILABLE")
            try:
                if provider == "cobalt":
                    upstream = requests.post(base + "/", json={"url": url, "videoQuality": "1080", "filenameStyle": "pretty"}, headers={"Accept": "application/json"}, timeout=(10, s.analyze_timeout_s))
                    if upstream.status_code >= 400:
                        raise ApiError(502, "A API do Cobalt recusou a solicitação.", "PROVIDER_ERROR")
                    payload = upstream.json()
                    target = payload.get("url") if payload.get("status") in ("tunnel", "redirect") else None
                    if not target:
                        raise ApiError(422, "O Cobalt não retornou um arquivo direto para este link.", "PROVIDER_ERROR")
                    if target.startswith(s.cobalt_public_url + "/"):
                        local_path = target[len(s.cobalt_public_url):]
                        target = s.cobalt_api_url + local_path
                    else:
                        target = guard(target)
                    media = requests.get(target, timeout=(10, s.job_timeout_s), stream=True)
                    if media.status_code >= 400:
                        media.close()
                        raise ApiError(502, "O Cobalt não entregou o arquivo.", "PROVIDER_ERROR")
                    name = os.path.basename(payload.get("filename") or "download.bin")[:120]
                    def cobalt_stream():
                        try:
                            yield from media.iter_content(64 * 1024)
                        finally:
                            media.close()
                            release_slot()
                    return Response(cobalt_stream(), mimetype=media.headers.get("Content-Type", "application/octet-stream"), headers={"Content-Disposition": "attachment; filename=\"%s\"" % name.replace('"', ''), "Cache-Control": "no-store"})

                # O universalDownloader documenta respostas JSON por plataforma; retornamos esse payload ao cliente.
                uhost = url.split("/", 3)[2].lower().removeprefix("www.")
                platform = next((p for suffix, p in (("instagram.com", "meta"), ("facebook.com", "meta"), ("youtube.com", "youtube"), ("youtu.be", "youtube"), ("tiktok.com", "tiktok"), ("twitter.com", "twitter"), ("x.com", "twitter"), ("pinterest.com", "pinterest"), ("reddit.com", "reddit"), ("soundcloud.com", "soundcloud"), ("spotify.com", "spotify"), ("threads.net", "threads"), ("terabox.com", "terabox")) if uhost == suffix or uhost.endswith("." + suffix)), None)
                if not platform:
                    raise ApiError(422, "O universalDownloader não tem uma rota mapeada para este domínio.", "UNSUPPORTED")
                upstream = requests.get(base + "/api/%s/download" % platform, params={"url": url}, timeout=(10, s.analyze_timeout_s))
                if upstream.status_code >= 400:
                    raise ApiError(502, "O universalDownloader recusou a solicitação.", "PROVIDER_ERROR")
                result = upstream.content
                release_slot()
                return Response(result, mimetype="application/json", headers={"Cache-Control": "no-store"})
            except ApiError:
                release_slot()
                raise
            except (requests.RequestException, ValueError):
                release_slot()
                raise ApiError(502, "Não foi possível consultar a API do provedor.", "PROVIDER_ERROR")

        workdir = tempfile.mkdtemp(prefix="nebuly-provider-")
        try:
            if provider == "gallery-dl":
                cmd = ["gallery-dl", "--no-input", "--directory", workdir, url]
            else:
                # Só conteúdo público; não aceita sessão/cookies enviados pelo cliente.
                match = re.search(r"instagram\.com/(?:p|reel|tv)/([^/?#]+)", url, re.I)
                if not match:
                    raise ApiError(400, "O link do Instagram precisa apontar para uma publicação pública.", "BAD_REQUEST")
                cmd = ["instaloader", "--dirname-pattern", workdir, "--filename-pattern", "{shortcode}_{date_utc}", "--no-captions", "--no-metadata-json", "--no-compress-json", "--", match.group(1)]
            try:
                subprocess.run(cmd, check=True, timeout=s.job_timeout_s, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            except subprocess.TimeoutExpired:
                raise ApiError(504, "O provedor excedeu o tempo limite.", "TIMEOUT")
            except subprocess.CalledProcessError as e:
                log.warning("provider=%s falhou: %s", provider, (e.stderr or b"").decode("utf-8", "replace")[-500:])
                raise ApiError(502, "O provedor não conseguiu obter o conteúdo.", "PROVIDER_ERROR")
            files = []
            for root, _, names in os.walk(workdir):
                for filename in names:
                    path = os.path.join(root, filename)
                    if os.path.isfile(path):
                        files.append(path)
            if not files:
                raise ApiError(502, "O provedor não gerou arquivos.", "NO_OUTPUT")
            archive = shutil.make_archive(workdir, "zip", workdir)
            size = os.path.getsize(archive)
            if s.max_download_mb and size > s.max_download_mb * 1024 * 1024:
                raise ApiError(413, "O arquivo passa do limite do servidor.", "TOO_LARGE")

            def stream_archive():
                try:
                    with open(archive, "rb") as f:
                        while chunk := f.read(64 * 1024):
                            yield chunk
                finally:
                    shutil.rmtree(workdir, ignore_errors=True)
                    release_slot()

            return Response(stream_archive(), mimetype="application/zip", headers={"Content-Length": str(size), "Content-Disposition": "attachment; filename=\"%s.zip\"" % provider.replace('-', '_'), "Cache-Control": "no-store"})
        except BaseException:
            shutil.rmtree(workdir, ignore_errors=True)
            release_slot()
            raise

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
        out = {k: info[k] for k in ("id", "extractor", "title", "uploader", "channelId", "durationSec", "thumbnail", "webpageUrl", "domain", "license", "description", "isLive", "isPlaylist", "availability", "artist", "track", "album")}
        out["uploaderId"] = info.get("channelId")
        out["formats"] = [{
            "format_id": f["id"], "ext": f["ext"], "vcodec": f.get("vcodec") or ("present" if f["video"] else "none"),
            "acodec": f.get("acodec") or ("present" if f["audio"] else "none"), "width": f.get("width"), "height": f.get("height"),
            "fps": f.get("fps"), "abr": f.get("abr"), "tbr": f.get("tbr"), "filesize": f.get("filesize"),
            "filesize_approx": f.get("filesizeApprox"), "format_note": f.get("formatNote"), "protocol": f.get("protocol"), "has_drm": f["drm"],
        } for f in info["formats"]]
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
            try:
                runner_call(runner.download, info["webpageUrl"] or b["url"], planner.build_download_args(choice, workdir, s.max_download_mb, s.max_duration_min), s.job_timeout_s)
            except ApiError as primary_error:
                if primary_error.kind not in ("UNSUPPORTED", "EXTRACTOR_BROKEN", "NETWORK"):
                    raise
                if not alternate_media(b["url"], choice, workdir):
                    raise primary_error
                log.info("download fallback usado id=%s", info["id"])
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
