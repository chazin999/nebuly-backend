"""Regras do social: perfis, busca, amizades, bloqueios, denúncias e notificações. Sem Flask aqui (testável)."""
import json
import re
import sqlite3

from db import new_id, now

USERNAME_RE = re.compile(r"^[a-z0-9]([a-z0-9._]*[a-z0-9])?$")
AUDIENCES = ("EVERYONE", "FRIENDS", "NOBODY")
PRIVACY_KEYS = (("findMe", "EVERYONE"), ("sendRequests", "EVERYONE"), ("viewPlaylists", "FRIENDS"), ("viewStats", "FRIENDS"), ("viewActivity", "FRIENDS"))


class ApiError(Exception):
    def __init__(self, code, message, kind="ERROR"):
        super().__init__(message)
        self.code, self.message, self.kind = code, message, kind


def valid_username(u: str) -> bool:
    return 3 <= len(u) <= 20 and bool(USERNAME_RE.match(u)) and ".." not in u and "__" not in u and "._" not in u and "_." not in u


def is_unique_violation(e: Exception) -> bool:
    return isinstance(e, sqlite3.IntegrityError) or getattr(e, "sqlstate", None) == "23505"


def pair(x, y):
    return (x, y) if x < y else (y, x)


def get_user(c, sub):
    return c.one("SELECT * FROM users WHERE sub = ?", (sub,))


def by_username(c, username):
    return c.one("SELECT * FROM users WHERE username_lc = ?", (username.lower(),))


def friendship(c, x, y):
    a, b = pair(x, y)
    return c.one("SELECT * FROM friendships WHERE a = ? AND b = ?", (a, b))


def blocked_either(c, x, y):
    return c.one("SELECT 1 AS one FROM blocks WHERE (blocker = ? AND blocked = ?) OR (blocker = ? AND blocked = ?)", (x, y, y, x)) is not None


def relation(c, me, other):
    if c.one("SELECT 1 AS one FROM blocks WHERE blocker = ? AND blocked = ?", (me, other)):
        return "blocked"
    f = friendship(c, me, other)
    if not f:
        return "none"
    if f["status"] == "accepted":
        return "friend"
    return "outgoing" if f["requester"] == me else "incoming"


def privacy_of(row):
    try:
        p = json.loads(row["privacy"] or "{}")
    except Exception:
        p = {}
    return {k: (p.get(k) if p.get(k) in AUDIENCES else d) for k, d in PRIVACY_KEYS}


def allowed(c, audience, me, owner):
    if me == owner or audience == "EVERYONE":
        return True
    if audience == "FRIENDS":
        f = friendship(c, me, owner)
        return bool(f and f["status"] == "accepted")
    return False


def card(c, row, me, hub=None, rel=None):
    rel = rel or ("self" if row["sub"] == me else relation(c, me, row["sub"]))
    out = {"username": row["username"], "displayName": row["display_name"], "bio": row["bio"], "accent": row["accent"], "relation": rel}
    # Presença só para amigos e conforme a privacidade de "atividade" de quem é visto
    if rel in ("friend", "self") and (rel == "self" or privacy_of(row)["viewActivity"] != "NOBODY"):
        out["online"] = bool(hub and hub.is_online(row["sub"]))
        out["lastSeen"] = row["last_seen"] or None
    return out


def notify(c, events, user_sub, ntype, payload):
    """Grava a notificação (persistente) e agenda a entrega em tempo real depois do commit."""
    nid = new_id()
    c.run("INSERT INTO notifications (id, user_sub, type, payload, created_at) VALUES (?, ?, ?, ?, ?)", (nid, user_sub, ntype, json.dumps(payload), now()))
    events.append((user_sub, {"type": "notification", "id": nid, "kind": ntype, "payload": payload, "createdAt": now()}))


# ---------------------------------------------------------------- perfil
def put_me(c, me, b):
    name = str(b.get("displayName", ""))[:32]
    bio = str(b.get("bio", ""))[:190]
    username = str(b.get("username", "")).lower().lstrip("@")
    if username and not valid_username(username):
        raise ApiError(400, "Username inválido (3 a 20 caracteres: a-z, 0-9, \".\" e \"_\").", "BAD_REQUEST")
    if username:
        other = by_username(c, username)
        if other and other["sub"] != me:
            raise ApiError(409, "Username em uso", "USERNAME_TAKEN")
    privacy = {k: v for k, v in (b.get("privacy") or {}).items() if k in dict(PRIVACY_KEYS) and v in AUDIENCES} if isinstance(b.get("privacy"), dict) else {}
    show = {k: bool(v) for k, v in (b.get("show") or {}).items() if k in ("favorites", "stats", "activity")} if isinstance(b.get("show"), dict) else {}
    try:
        accent = int(b.get("accent", 4286242047)) & 0xFFFFFFFF
    except (TypeError, ValueError):
        raise ApiError(400, "accent inválido", "BAD_REQUEST")
    row = get_user(c, me)
    if row is None:
        c.run("INSERT INTO users (sub, username, username_lc, display_name, bio, accent, privacy, show_flags, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
              (me, username or None, username or None, name, bio, accent, json.dumps(privacy), json.dumps(show), now()))
    else:
        c.run("UPDATE users SET username = ?, username_lc = ?, display_name = ?, bio = ?, accent = ?, privacy = ?, show_flags = ? WHERE sub = ?",
              (username or None, username or None, name, bio, accent, json.dumps(privacy), json.dumps(show), me))
    return get_user(c, me)


def username_available(c, me, u):
    u = u.lower()
    if not valid_username(u):
        return {"available": False, "valid": False}
    row = by_username(c, u)
    return {"available": row is None or row["sub"] == me, "valid": True}


# ---------------------------------------------------------------- busca e perfis
def search_users(c, me, term, hub):
    term = (term or "").strip().lower().lstrip("@")
    if len(term) < 2 or len(term) > 20 or not re.fullmatch(r"[a-z0-9._]+", term):
        raise ApiError(400, "Digite de 2 a 20 caracteres (letras, números, \".\" ou \"_\").", "BAD_REQUEST")
    pat = term.replace("!", "!!").replace("%", "!%").replace("_", "!_") + "%"
    rows = c.all("SELECT * FROM users WHERE username_lc LIKE ? ESCAPE '!' AND sub != ? AND username_lc IS NOT NULL ORDER BY username_lc LIMIT 20", (pat, me))
    out = []
    for r in rows:
        if blocked_either(c, me, r["sub"]) or not allowed(c, privacy_of(r)["findMe"], me, r["sub"]):
            continue
        out.append(card(c, r, me, hub))
    return out


def public_profile(c, me, username, hub):
    r = by_username(c, username)
    if not r or blocked_either(c, me, r["sub"]):
        raise ApiError(404, "Perfil não encontrado", "NOT_FOUND")
    if r["sub"] != me and not allowed(c, privacy_of(r)["findMe"], me, r["sub"]):
        raise ApiError(404, "Perfil não encontrado", "NOT_FOUND")
    return card(c, r, me, hub)


# ---------------------------------------------------------------- amizades
def list_friends(c, me, which, hub):
    rows = c.all("SELECT * FROM friendships WHERE a = ? OR b = ?", (me, me))
    out = []
    for f in rows:
        other = f["b"] if f["a"] == me else f["a"]
        rel = "friend" if f["status"] == "accepted" else ("outgoing" if f["requester"] == me else "incoming")
        if rel != which or blocked_either(c, me, other):
            continue
        u = get_user(c, other)
        if u and u["username"]:
            out.append(card(c, u, me, hub, rel))
    return sorted(out, key=lambda x: x["username"])


def _other(c, me, username):
    t = by_username(c, username)
    if not t:
        raise ApiError(404, "Usuário não encontrado", "NOT_FOUND")
    if t["sub"] == me:
        raise ApiError(400, "Ação inválida para você mesmo", "BAD_REQUEST")
    if blocked_either(c, me, t["sub"]):
        raise ApiError(404, "Usuário não encontrado", "NOT_FOUND")
    return t


def friend_action(c, events, me, username, action):
    t = _other(c, me, username.lower())
    other = t["sub"]
    mine = get_user(c, me)
    if not mine or not mine["username"]:
        raise ApiError(409, "Crie seu perfil (username) antes de usar amizades.", "PROFILE_REQUIRED")
    f = friendship(c, me, other)
    a, b = pair(me, other)
    who = {"username": mine["username"], "displayName": mine["display_name"]}
    if action == "request":
        if f and f["status"] == "accepted":
            return {"relation": "friend"}
        if f and f["requester"] == me:
            return {"relation": "outgoing"}  # idempotente
        if f and f["requester"] == other:  # pedidos cruzados viram amizade
            c.run("UPDATE friendships SET status = 'accepted' WHERE a = ? AND b = ?", (a, b))
            notify(c, events, other, "friend_accepted", who)
            return {"relation": "friend"}
        if not allowed(c, privacy_of(t)["sendRequests"], me, other):
            raise ApiError(403, "Este usuário não aceita solicitações", "FORBIDDEN")
        c.run("INSERT INTO friendships (a, b, status, requester, created_at) VALUES (?, ?, 'pending', ?, ?)", (a, b, me, now()))
        notify(c, events, other, "friend_request", who)
        return {"relation": "outgoing"}
    if not f:
        raise ApiError(404, "Não há solicitação ou amizade", "NOT_FOUND")
    if action == "accept":
        if f["status"] != "pending" or f["requester"] != other:
            raise ApiError(409, "Não há solicitação recebida deste usuário", "CONFLICT")
        c.run("UPDATE friendships SET status = 'accepted' WHERE a = ? AND b = ?", (a, b))
        notify(c, events, other, "friend_accepted", who)
        return {"relation": "friend"}
    if action == "decline" and not (f["status"] == "pending" and f["requester"] == other):
        raise ApiError(409, "Não há solicitação recebida deste usuário", "CONFLICT")
    if action == "cancel" and not (f["status"] == "pending" and f["requester"] == me):
        raise ApiError(409, "Não há solicitação enviada a este usuário", "CONFLICT")
    if action == "remove" and f["status"] != "accepted":
        raise ApiError(409, "Vocês não são amigos", "CONFLICT")
    if action not in ("decline", "cancel", "remove"):
        raise ApiError(404, "Ação inexistente", "NOT_FOUND")
    c.run("DELETE FROM friendships WHERE a = ? AND b = ?", (a, b))
    return {"relation": "none"}


def set_block(c, me, username, on):
    r = by_username(c, username.lower())
    if not r or r["sub"] == me:
        raise ApiError(404, "Usuário não encontrado", "NOT_FOUND")
    other = r["sub"]
    if on:
        if not c.one("SELECT 1 AS one FROM blocks WHERE blocker = ? AND blocked = ?", (me, other)):
            c.run("INSERT INTO blocks (blocker, blocked, created_at) VALUES (?, ?, ?)", (me, other, now()))
        a, b = pair(me, other)
        c.run("DELETE FROM friendships WHERE a = ? AND b = ?", (a, b))  # bloquear desfaz amizade/solicitações
        return {"relation": "blocked"}
    c.run("DELETE FROM blocks WHERE blocker = ? AND blocked = ?", (me, other))
    return {"relation": "none"}


def list_blocked(c, me):
    rows = c.all("SELECT u.* FROM blocks b JOIN users u ON u.sub = b.blocked WHERE b.blocker = ? AND u.username IS NOT NULL ORDER BY u.username_lc", (me,))
    return [card(c, r, me, None, "blocked") for r in rows]


def report(c, me, username, reason):
    t = by_username(c, str(username or "").lower())
    reason = str(reason or "").strip()[:500]
    if not t or not reason:
        raise ApiError(400, "Informe o usuário e o motivo", "BAD_REQUEST")
    c.run("INSERT INTO reports (id, reporter, target, reason, created_at) VALUES (?, ?, ?, ?, ?)", (new_id(), me, t["sub"], reason, now()))
    return {"ok": True}


# ---------------------------------------------------------------- notificações
def list_notifications(c, me, unread_only, limit):
    limit = max(1, min(int(limit or 50), 100))
    sql = "SELECT id, type, payload, created_at, read_at FROM notifications WHERE user_sub = ?" + (" AND read_at IS NULL" if unread_only else "") + " ORDER BY created_at DESC LIMIT ?"
    return [{"id": r["id"], "kind": r["type"], "payload": json.loads(r["payload"]), "createdAt": r["created_at"], "read": r["read_at"] is not None} for r in c.all(sql, (me, limit))]


def mark_read(c, me, ids, all_):
    if all_:
        return c.run("UPDATE notifications SET read_at = ? WHERE user_sub = ? AND read_at IS NULL", (now(), me))
    n = 0
    for i in (ids or [])[:100]:
        if isinstance(i, str) and len(i) <= 64:
            n += c.run("UPDATE notifications SET read_at = ? WHERE id = ? AND user_sub = ? AND read_at IS NULL", (now(), i, me))
    return n


def friend_subs_for_presence(c, sub):
    """Amigos que podem ver a presença de `sub` (a privacidade de atividade dele não pode ser NOBODY)."""
    me = get_user(c, sub)
    if not me or privacy_of(me)["viewActivity"] == "NOBODY":
        return []
    out = []
    for f in c.all("SELECT * FROM friendships WHERE (a = ? OR b = ?) AND status = 'accepted'", (sub, sub)):
        other = f["b"] if f["a"] == sub else f["a"]
        if not blocked_either(c, sub, other):
            out.append(other)
    return out
