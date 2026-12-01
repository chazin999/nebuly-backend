"""Proteção contra SSRF: só http(s) público. O nome é resolvido e QUALQUER endereço interno bloqueia (inclui a rede privada do Render)."""
import ipaddress
import socket
from urllib.parse import urlparse

ALLOWED_PORTS = {None, 80, 443, 8080, 8443}
BLOCKED_SUFFIXES = (".local", ".localhost", ".internal", ".lan", ".home", ".corp", ".intranet", ".onrender.com.internal")


class Blocked(Exception):
    pass


def is_blocked_ip(ip) -> bool:
    ip = ipaddress.ip_address(ip)
    if getattr(ip, "ipv4_mapped", None):
        ip = ip.ipv4_mapped
    if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved or ip.is_unspecified:
        return True
    return ip in ipaddress.ip_network("100.64.0.0/10")  # CGNAT


def default_resolver(host):
    return [i[4][0] for i in socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)]


def check(raw: str, resolve=default_resolver) -> str:
    """Devolve a URL validada ou levanta Blocked com a razão."""
    text = (raw or "").strip()
    if not text or len(text) > 2048:
        raise Blocked("Link vazio ou longo demais.")
    if any(ch.isspace() or ord(ch) < 32 for ch in text):
        raise Blocked("O link contém caracteres inválidos.")
    try:
        u = urlparse(text)
        port = u.port
    except ValueError:
        raise Blocked("Link inválido.")
    if u.scheme not in ("http", "https"):
        raise Blocked("Só links http(s) são aceitos.")
    if u.username or u.password:
        raise Blocked("Links com usuário e senha embutidos não são aceitos.")
    if port not in ALLOWED_PORTS:
        raise Blocked("Porta não permitida.")
    host = (u.hostname or "").lower().rstrip(".")
    if not host:
        raise Blocked("Link sem endereço de site.")
    if host == "localhost" or host.endswith(BLOCKED_SUFFIXES):
        raise Blocked("Endereços locais não são aceitos.")
    try:
        addrs = resolve(host)
    except Exception:
        raise Blocked("Não foi possível encontrar o site \"%s\"." % host)
    if not addrs or any(is_blocked_ip(a) for a in addrs):
        raise Blocked("Este endereço aponta para uma rede interna e foi bloqueado.")
    return text
