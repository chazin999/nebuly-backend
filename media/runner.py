"""Executa o yt-dlp (processo separado, com timeout) e devolve resultados já interpretados. Injetável nos testes."""
import json
import os
import shutil
import subprocess
import sys


class RunnerError(Exception):
    def __init__(self, message, kind="OTHER"):
        super().__init__(message)
        self.kind = kind


def classify(stderr: str) -> RunnerError:
    t = (stderr or "").lower()
    has = lambda *k: any(x in t for x in k)
    if has("not a bot", "confirm you"):
        return RunnerError("O site pediu verificação anti-robô (comum em IPs de servidores). O servidor não usa cookies nem contorna isso.", "BOT_CHECK")
    if has("unsupported url", "no suitable extractor"):
        return RunnerError("Link não compatível com os extratores do yt-dlp.", "UNSUPPORTED")
    if has("private video", "members-only", "sign in", "login required", "premium", "age-restricted"):
        return RunnerError("Conteúdo com acesso restrito. O servidor não contorna controles de acesso.", "RESTRICTED")
    if has("not available in your country", "geo"):
        return RunnerError("Conteúdo indisponível na região do servidor. Não há contorno de restrição regional.", "GEO")
    if has("does not pass filter", "larger than max", "max-filesize"):
        return RunnerError("O conteúdo ultrapassa o limite de duração/tamanho do servidor.", "FILTERED")
    if has("429", "too many requests"):
        return RunnerError("O site limitou as requisições. Tente de novo em alguns minutos.", "RATE_LIMIT")
    if has("timed out", "unable to download", "temporary failure", "connection reset"):
        return RunnerError("Falha de rede ao acessar o site.", "NETWORK")
    if has("unable to extract", "extractorerror"):
        return RunnerError("O extrator ficou desatualizado para este site (atualize o yt-dlp: novo deploy).", "EXTRACTOR_BROKEN")
    return RunnerError("Falha ao processar: %s" % (stderr or "erro desconhecido").strip().splitlines()[-1][:200] if (stderr or "").strip() else "Falha desconhecida.", "OTHER")


class YtDlpRunner:
    def __init__(self, python=sys.executable):
        self.base = [python, "-m", "yt_dlp"]

    def _run(self, args, timeout):
        try:
            p = subprocess.run(self.base + args, capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            raise RunnerError("Tempo esgotado ao consultar o site.", "TIMEOUT")
        if p.returncode != 0:
            raise classify(p.stderr)
        return p.stdout

    def version(self):
        try:
            return self._run(["--version"], 15).strip()
        except Exception:
            return None

    def dump_json(self, url, timeout):
        out = self._run(["--dump-single-json", "--no-playlist", "--flat-playlist", "--skip-download", "--no-warnings", "--socket-timeout", "20", "--color", "never", url], timeout)
        try:
            return json.loads(out)
        except ValueError:
            raise RunnerError("Resposta inválida do yt-dlp.")

    def search(self, query, source, limit, timeout):
        prefix = {"youtube": "ytsearch", "soundcloud": "scsearch"}[source]
        out = self._run(["--flat-playlist", "--dump-single-json", "--no-warnings", "--color", "never", "%s%d:%s" % (prefix, limit, query)], timeout)
        return json.loads(out).get("entries") or []

    def download(self, url, args, timeout):
        self._run(args + [url], timeout)

    @staticmethod
    def ffmpeg_available():
        return shutil.which("ffmpeg") is not None
