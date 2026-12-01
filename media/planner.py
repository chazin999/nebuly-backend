"""Monta os argumentos do yt-dlp (que usa o FFmpeg). O link é sempre um argumento próprio; nenhum texto do usuário vira opção."""
AUDIO = {"best": False, "mp3": True, "m4a": True, "opus": True, "aac": True, "wav": False, "flac": False}   # nome -> com perdas?
CONTAINERS = ("mp4", "mkv", "webm")
BITRATES = (96, 128, 160, 192, 256, 320)
TEMPLATE_DL = "download:NEBULY|%(progress.downloaded_bytes)s|%(progress.total_bytes)s|%(progress.total_bytes_estimate)s|%(progress.speed)s|%(progress.eta)s"


class BadChoice(ValueError):
    pass


def parse_choice(d: dict) -> dict:
    kind = d.get("kind")
    if kind not in ("audio", "video"):
        raise BadChoice("kind deve ser audio ou video")
    af = d.get("audioFormat", "best")
    if af not in AUDIO:
        raise BadChoice("audioFormat inválido (%s)" % ", ".join(AUDIO))
    br = int(d.get("bitrateKbps", 192)) if str(d.get("bitrateKbps", 192)).lstrip("-").isdigit() else None
    if br not in BITRATES:
        raise BadChoice("bitrateKbps inválido (%s)" % ", ".join(map(str, BITRATES)))
    h = int(d.get("height", 0)) if str(d.get("height", 0)).isdigit() else None
    if h is None or not (h == 0 or 100 <= h <= 4320):
        raise BadChoice("height inválido")
    c = d.get("container", "mp4")
    if c not in CONTAINERS:
        raise BadChoice("container inválido (%s)" % ", ".join(CONTAINERS))
    return {"kind": kind, "audioFormat": af, "bitrateKbps": br, "height": h, "container": c, "androidCompat": bool(d.get("androidCompat", True))}


def video_selector(c: dict) -> str:
    h = "[height<=?%d]" % c["height"] if c["height"] > 0 else ""
    if c["container"] == "webm":
        return "bv*[ext=webm]%s+ba[ext=webm]/bv*%s+ba/b%s/b" % (h, h, h)
    if c["androidCompat"]:
        return "bv*[vcodec^=avc1]%s+ba[acodec^=mp4a]/bv*[vcodec^=avc1]%s+ba/bv*%s+ba/b%s/b" % (h, h, h, h)
    return "bv*%s+ba/b%s/b" % (h, h)


def build_download_args(c: dict, outdir: str, max_filesize_mb: int, max_duration_min: int) -> list:
    a = ["--no-playlist", "--no-mtime", "--newline", "--restrict-filenames", "--color", "never", "--retries", "3", "--fragment-retries", "3", "--socket-timeout", "30",
         "-o", outdir + "/%(id)s.%(ext)s", "--progress-template", TEMPLATE_DL, "--embed-metadata"]
    flt = ["!is_live"] + (["duration?<=%d" % (max_duration_min * 60)] if max_duration_min else [])
    a += ["--match-filters", " & ".join(flt)]
    if max_filesize_mb:
        a += ["--max-filesize", "%dM" % max_filesize_mb]
    if c["kind"] == "audio":
        a += ["-f", "bestaudio/best", "-x", "--audio-format", c["audioFormat"]]
        if AUDIO[c["audioFormat"]]:
            a += ["--audio-quality", "%dK" % c["bitrateKbps"]]
        if c["audioFormat"] in ("best", "mp3", "m4a", "opus", "flac"):
            a += ["--embed-thumbnail", "--convert-thumbnails", "jpg"]
    else:
        a += ["-f", video_selector(c), "--merge-output-format", c["container"]]
    return a


def pick_output(files: list, audio: bool):
    ok = {"mp3", "m4a", "opus", "aac", "wav", "flac", "ogg", "oga", "weba"} if audio else {"mp4", "mkv", "webm", "mov", "m4v"}
    cands = [(n, s) for n, s in files if n.rsplit(".", 1)[-1].lower() in ok and not n.endswith((".part", ".ytdl")) and s > 0]
    return max(cands, key=lambda x: x[1])[0] if cands else None


MIME = {"mp3": "audio/mpeg", "m4a": "audio/mp4", "aac": "audio/aac", "opus": "audio/ogg", "ogg": "audio/ogg", "wav": "audio/x-wav", "flac": "audio/flac",
        "mp4": "video/mp4", "mkv": "video/x-matroska", "webm": "video/webm"}
