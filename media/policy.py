"""Regra de autorização do servidor (a mesma ideia do app): só baixa o que tem base de direito. Não é verificação jurídica."""
import re


def normalize_info(raw: dict) -> dict:
    """Reduz o JSON do yt-dlp ao que a API expõe (nada de URLs de fluxo: só metadados)."""
    formats = []
    for f in raw.get("formats") or []:
        if not isinstance(f, dict) or not f.get("format_id"):
            continue
        drm = f.get("has_drm") in (True, "True", "true", "maybe")
        v = f.get("vcodec") not in (None, "none", "")
        a = f.get("acodec") not in (None, "none", "")
        formats.append({"id": str(f["format_id"]), "ext": f.get("ext") or "bin", "video": v, "audio": a, "height": f.get("height"), "fps": f.get("fps"),
                        "width": f.get("width"), "vcodec": f.get("vcodec"), "acodec": f.get("acodec"), "tbr": f.get("tbr"),
                        "abr": f.get("abr"), "formatNote": f.get("format_note"), "protocol": f.get("protocol"),
                        "filesize": f.get("filesize"), "filesizeApprox": f.get("filesize_approx"),
                        "sizeBytes": f.get("filesize") or f.get("filesize_approx"), "drm": drm})
    thumb = raw.get("thumbnail") if isinstance(raw.get("thumbnail"), str) and raw["thumbnail"].startswith(("http://", "https://")) else None
    page = raw.get("webpage_url") or raw.get("original_url") or ""
    domain = (raw.get("webpage_url_domain") or re.sub(r"^https?://([^/:]+).*$", r"\1", page)).lower().removeprefix("www.")
    return {
        "id": str(raw.get("id", ""))[:200], "extractor": str(raw.get("extractor_key") or raw.get("extractor") or "generic")[:60],
        "title": str(raw.get("title") or raw.get("fulltitle") or raw.get("id") or "")[:300], "uploader": (raw.get("uploader") or raw.get("channel") or None),
        "channelId": raw.get("channel_id") or raw.get("uploader_id"), "durationSec": int(raw["duration"]) if isinstance(raw.get("duration"), (int, float)) else None,
        "thumbnail": thumb, "webpageUrl": page[:2048], "domain": domain, "license": raw.get("license"), "isLive": bool(raw.get("is_live")) or raw.get("live_status") in ("is_live", "is_upcoming"),
        "availability": raw.get("availability"), "isPlaylist": raw.get("_type") == "playlist", "playlistCount": len(raw.get("entries") or []) if raw.get("_type") == "playlist" else None,
        "formats": [f for f in formats if not f["drm"]], "hadDrmFormats": any(f["drm"] for f in formats),
    }


def decide(info: dict, authorized_domains, authorized_channels, max_duration_min=0):
    """Devolve (permitido, base, motivo)."""
    if info["isPlaylist"]:
        return False, None, "Este link é uma playlist. Envie o link de um item."
    if info["isLive"]:
        return False, None, "Transmissões ao vivo não são suportadas."
    if info.get("availability") in ("premium_only", "subscriber_only", "needs_auth", "private"):
        return False, None, "Conteúdo com acesso restrito. O servidor não contorna controles de acesso."
    if info["hadDrmFormats"] and not info["formats"]:
        return False, None, "Todos os formatos têm DRM. O servidor não quebra proteções."
    if not info["formats"]:
        return False, None, "A fonte não oferece formatos de áudio ou vídeo utilizáveis."
    if max_duration_min and (info.get("durationSec") or 0) > max_duration_min * 60:
        return False, None, "O conteúdo passa do limite de duração do servidor (%d min)." % max_duration_min
    lic = (info.get("license") or "").lower()
    if "creative commons" in lic or lic.startswith("cc-"):
        return True, "LICENSE_CC", "Licença informada pela fonte: %s." % info["license"]
    key = ("%s:%s" % (info["extractor"], info.get("channelId") or "")).lower()
    if info.get("channelId") and key in authorized_channels:
        return True, "AUTHORIZED_CHANNEL", "Canal autorizado pelo dono do servidor."
    d = info["domain"]
    if any(d == a or d.endswith("." + a) for a in authorized_domains):
        return True, "AUTHORIZED_DOMAIN", "Site autorizado pelo dono do servidor."
    return False, None, "Sem autorização de download: só há download de conteúdo com licença Creative Commons ou de fontes autorizadas pelo dono do servidor."
