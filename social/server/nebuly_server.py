#!/usr/bin/env python3
"""
Servidor de referência do Nebuly (contas sociais: perfis públicos, amizades, bloqueios e denúncias).
Somente biblioteca padrão do Python 3.9+ (http.server + sqlite3). Para produção: coloque atrás de HTTPS (proxy reverso),
use um banco gerenciado e um WSGI/ASGI robusto; o CONTRATO (docs/BACKEND.md) é o que o app usa.

Identidade:
  - "Bearer nbk:<64 hex>": chave secreta que o app gera para a conta do YouTube Music e guarda numa playlist PRIVADA
    dessa conta (é assim que ela volta após reinstalar). O servidor só guarda o hash. Cookies do Google nunca vêm para cá.
  - ID token do Google (opcional, verificado aqui).
O perfil/username/amigos pertencem ao Nebuly.
  NEBULY_GOOGLE_CLIENT_IDS = "id1,id2"   (audiências aceitas)
  NEBULY_DEV_AUTH=1                      (aceita "Bearer dev:<id>" para testes; NUNCA em produção)
  NEBULY_DB=nebuly.db   PORT=8080
"""
import hashlib, json, os, re, sqlite3, threading, time, urllib.parse, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

USERNAME_RE = re.compile(r"^[a-z0-9]([a-z0-9._]*[a-z0-9])?$")
AUDIENCES = ("EVERYONE", "FRIENDS", "NOBODY")
MAX_BODY = 16 * 1024
MAX_PROFILE_BODY = 512 * 1024  # só POST /v1/me (leva avatar e banner)
MAX_AVATAR = 60_000            # caracteres base64
MAX_BANNER = 220_000
KEY_RE = re.compile(r"^nbk:[0-9a-f]{64}$")
B64_RE = re.compile(r"^[A-Za-z0-9+/]+={0,2}$")
RATE_LIMIT = 120  # requisições por minuto por usuário


def valid_username(u: str) -> bool:
    return (3 <= len(u) <= 20 and bool(USERNAME_RE.match(u)) and ".." not in u and "__" not in u and "._" not in u and "_." not in u)


def google_verifier(token: str):
    """Valida o ID token no endpoint oficial do Google e confere a audiência. Devolve o 'sub' ou None."""
    allowed = {x.strip() for x in os.environ.get("NEBULY_GOOGLE_CLIENT_IDS", "").split(",") if x.strip()}
    if not allowed:
        return None
    try:
        url = "https://oauth2.googleapis.com/tokeninfo?id_token=" + urllib.parse.quote(token)
        with urllib.request.urlopen(url, timeout=5) as r:
            info = json.loads(r.read().decode())
        if info.get("aud") in allowed and int(info.get("exp", 0)) > time.time():
            return info.get("sub")
    except Exception:
        return None
    return None


def key_verifier(token: str):
    if not KEY_RE.match(token):
        return None
    return "nbk:" + hashlib.sha256(token.encode()).hexdigest()


def image(value, limit):
    v = value if isinstance(value, str) else ""
    return v if len(v) <= limit and B64_RE.match(v) else ""


def text(value, limit=120):
    return value[:limit] if isinstance(value, str) else ""


def number(value):
    return max(0, min(int(value), 2 ** 53)) if isinstance(value, (int, float)) and value == value and abs(value) != float("inf") else 0


def items(value, limit):
    return [x for x in value if isinstance(x, dict)][:limit] if isinstance(value, list) else []


def clean_extras(b):
    """Só entram os campos conhecidos, com tamanho limitado."""
    st = b.get("stats") if isinstance(b.get("stats"), dict) else None
    ac = b.get("activity") if isinstance(b.get("activity"), dict) else None
    return {
        "favorites": [{"title": text(x.get("title")), "artist": text(x.get("artist"))} for x in items(b.get("favorites"), 10)],
        "stats": None if st is None else {
            "totalMs": number(st.get("totalMs")), "plays": number(st.get("plays")),
            "topSongs": [{"title": text(x.get("title")), "artist": text(x.get("artist")), "plays": number(x.get("plays"))} for x in items(st.get("topSongs"), 5)],
            "topArtists": [{"artist": text(x.get("artist")), "plays": number(x.get("plays"))} for x in items(st.get("topArtists"), 5)],
        },
        "activity": None if ac is None else {
            "title": text(ac.get("title")), "artist": text(ac.get("artist")), "at": number(ac.get("at")), "playing": bool(ac.get("playing"))},
        "playlists": [{"id": text(x.get("id"), 80), "title": text(x.get("title")),
                       "thumbnail": text(x.get("thumbnail"), 500) if str(x.get("thumbnail", "")).startswith("https://") else ""}
                      for x in items(b.get("playlists"), 20)],
    }


def dev_verifier(token: str):
    return token[4:] if token.startswith("dev:") and len(token) > 4 else None


class Store:
    def __init__(self, path: str):
        self.lock = threading.Lock()
        if os.environ.get("RENDER") and not os.environ.get("DATABASE_URL"):
            raise RuntimeError("Configure DATABASE_URL para usar armazenamento persistente no Render.")
        if os.environ.get("DATABASE_URL"):
            try:
                from .pg_store import PgStore
            except ImportError:
                from pg_store import PgStore
            self.db = PgStore(os.environ["DATABASE_URL"])
            return
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.lock = threading.Lock()
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS users(
          sub TEXT PRIMARY KEY, username TEXT UNIQUE COLLATE NOCASE, display_name TEXT NOT NULL DEFAULT '', bio TEXT NOT NULL DEFAULT '',
          accent INTEGER NOT NULL DEFAULT 4286242047, privacy TEXT NOT NULL DEFAULT '{}', show TEXT NOT NULL DEFAULT '{}', created_at REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS friendships(
          a TEXT NOT NULL, b TEXT NOT NULL, status TEXT NOT NULL, requester TEXT NOT NULL, created_at REAL NOT NULL, PRIMARY KEY(a,b));
        CREATE TABLE IF NOT EXISTS blocks(blocker TEXT NOT NULL, blocked TEXT NOT NULL, created_at REAL NOT NULL, PRIMARY KEY(blocker,blocked));
        CREATE TABLE IF NOT EXISTS reports(id INTEGER PRIMARY KEY AUTOINCREMENT, reporter TEXT NOT NULL, target TEXT NOT NULL, reason TEXT NOT NULL, created_at REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS notifications(
          id INTEGER PRIMARY KEY AUTOINCREMENT, owner TEXT NOT NULL, kind TEXT NOT NULL, actor TEXT NOT NULL, created_at REAL NOT NULL, read INTEGER NOT NULL DEFAULT 0);
        """)
        have = {r["name"] for r in self.db.execute("PRAGMA table_info(users)")}
        for col, kind in (("avatar", "TEXT NOT NULL DEFAULT ''"), ("banner", "TEXT NOT NULL DEFAULT ''"), ("extras", "TEXT NOT NULL DEFAULT '{}'")):
            if col not in have:  # banco criado por uma versão anterior
                self.db.execute("ALTER TABLE users ADD COLUMN %s %s" % (col, kind))
        self.db.commit()

    @staticmethod
    def pair(x, y):
        return (x, y) if x < y else (y, x)

    def user(self, sub):
        return self.db.execute("SELECT * FROM users WHERE sub=?", (sub,)).fetchone()

    def by_username(self, u):
        return self.db.execute("SELECT * FROM users WHERE username=?", (u,)).fetchone()

    def friendship(self, x, y):
        a, b = self.pair(x, y)
        return self.db.execute("SELECT * FROM friendships WHERE a=? AND b=?", (a, b)).fetchone()

    def blocked_either(self, x, y):
        return self.db.execute("SELECT 1 FROM blocks WHERE (blocker=? AND blocked=?) OR (blocker=? AND blocked=?)", (x, y, y, x)).fetchone() is not None

    def relation(self, me, other):
        if self.db.execute("SELECT 1 FROM blocks WHERE blocker=? AND blocked=?", (me, other)).fetchone():
            return "blocked"
        f = self.friendship(me, other)
        if not f:
            return "none"
        if f["status"] == "accepted":
            return "friend"
        return "outgoing" if f["requester"] == me else "incoming"


class ApiError(Exception):
    def __init__(self, code, message):
        self.code, self.message = code, message


def card(row, relation):
    return {"username": row["username"], "displayName": row["display_name"], "bio": row["bio"], "accent": row["accent"],
            "avatar": row["avatar"], "relation": relation}


class Api:
    def __init__(self, store: Store, verifier):
        self.s = store
        self.verify = verifier
        self.hits = {}

    # ---------- infraestrutura
    def authenticate(self, header):
        if not header or not header.startswith("Bearer "):
            raise ApiError(401, "Token ausente")
        sub = key_verifier(header[7:]) or self.verify(header[7:])
        if not sub:
            raise ApiError(401, "Token inválido")
        now = time.time()
        recent = [t for t in self.hits.get(sub, []) if now - t < 60]
        if len(recent) >= RATE_LIMIT:
            raise ApiError(429, "Muitas requisições")
        recent.append(now)
        self.hits[sub] = recent
        return sub

    def handle(self, method, path, query, body, auth):
        me = self.authenticate(auth)
        parts = [urllib.parse.unquote(p) for p in path.strip("/").split("/")]
        with self.s.lock:
            try:
                r = self.route(method, parts, query, body, me)
                self.s.db.commit()
                return r
            except Exception:
                self.s.db.rollback()
                raise

    # ---------- regras de privacidade
    def privacy(self, row):
        try:
            p = json.loads(row["privacy"] or "{}")
        except Exception:
            p = {}
        return {k: (p.get(k) if p.get(k) in AUDIENCES else d) for k, d in
                (("findMe", "EVERYONE"), ("sendRequests", "EVERYONE"), ("viewPlaylists", "FRIENDS"), ("viewStats", "FRIENDS"), ("viewActivity", "FRIENDS"))}

    def allowed(self, audience, me, owner):
        if audience == "EVERYONE":
            return True
        if audience == "FRIENDS":
            f = self.s.friendship(me, owner)
            return bool(f and f["status"] == "accepted")
        return False

    # ---------- rotas
    def route(self, method, p, q, body, me):
        s = self.s
        if p == ["v1", "health"] and method == "GET":
            return {"ok": True}
        if p == ["v1", "me"] and method == "POST":
            return self.put_me(me, body)
        if p == ["v1", "me"] and method == "GET":
            return self.get_me(me)
        if p == ["v1", "notifications"] and method == "GET":
            return {"notifications": self.notifications(me, q.get("unread", ["0"])[0] == "1", q.get("limit", ["30"])[0])}
        if p == ["v1", "notifications", "read"] and method == "POST":
            s.db.execute("UPDATE notifications SET read=1 WHERE owner=?", (me,))
            return {"ok": True}
        if len(p) == 3 and p[:2] == ["v1", "usernames"] and method == "GET":
            u = p[2].lower()
            if not valid_username(u):
                return {"available": False, "valid": False}
            row = s.by_username(u)
            return {"available": row is None or row["sub"] == me, "valid": True}
        if p == ["v1", "users"] and method == "GET":
            term = (q.get("q", [""])[0]).strip().lower().lstrip("@")
            if len(term) < 2:
                raise ApiError(400, "Digite pelo menos 2 caracteres")
            rows = s.db.execute("SELECT * FROM users WHERE username LIKE ? ESCAPE '\\' AND sub != ? ORDER BY username LIMIT 20",
                                (term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%", me)).fetchall()
            out = []
            for r in rows:
                if r["username"] is None or s.blocked_either(me, r["sub"]):
                    continue
                if not self.allowed(self.privacy(r)["findMe"], me, r["sub"]):
                    continue
                out.append(card(r, s.relation(me, r["sub"])))
            return {"users": out}
        if len(p) == 3 and p[:2] == ["v1", "users"] and method == "GET":
            r = s.by_username(p[2].lower())
            if not r or s.blocked_either(me, r["sub"]):
                raise ApiError(404, "Perfil não encontrado")
            relation = "self" if r["sub"] == me else s.relation(me, r["sub"])
            # Amigos, e quem recebeu um pedido dessa pessoa, continuam vendo o perfil mesmo fora da busca.
            if relation not in ("self", "friend", "incoming") and not self.allowed(self.privacy(r)["findMe"], me, r["sub"]):
                raise ApiError(404, "Perfil não encontrado")
            return self.full_profile(me, r, relation)
        if p == ["v1", "friends"] and method == "GET":
            return {"users": self.list_friends(me, "accepted")}
        if p == ["v1", "friends", "requests", "incoming"] and method == "GET":
            return {"users": self.list_friends(me, "incoming")}
        if p == ["v1", "friends", "requests", "outgoing"] and method == "GET":
            return {"users": self.list_friends(me, "outgoing")}
        if len(p) == 4 and p[:2] == ["v1", "friends"] and method == "POST":
            return self.friend_action(me, p[2].lower(), p[3])
        if p == ["v1", "blocks"] and method == "GET":
            rows = s.db.execute("SELECT u.* FROM blocks b JOIN users u ON u.sub=b.blocked WHERE b.blocker=? ORDER BY u.username", (me,)).fetchall()
            return {"users": [card(r, "blocked") for r in rows if r["username"]]}
        if len(p) == 3 and p[:2] == ["v1", "blocks"] and method == "POST":
            return self.block(me, p[2].lower(), True)
        if len(p) == 4 and p[:2] == ["v1", "blocks"] and p[3] == "remove" and method == "POST":
            return self.block(me, p[2].lower(), False)
        if p == ["v1", "reports"] and method == "POST":
            t = s.by_username(str(body.get("username", "")).lower())
            reason = str(body.get("reason", "")).strip()[:500]
            if not t or not reason:
                raise ApiError(400, "Informe o usuário e o motivo")
            s.db.execute("INSERT INTO reports(reporter,target,reason,created_at) VALUES(?,?,?,?)", (me, t["sub"], reason, time.time()))
            return {"ok": True}
        raise ApiError(404, "Rota inexistente")

    def full_profile(self, me, row, relation):
        """Cartão + o que a pessoa deixou visível para quem está pedindo."""
        privacy = self.privacy(row)
        try:
            show = json.loads(row["show"] or "{}")
            extras = json.loads(row["extras"] or "{}")
        except Exception:
            show, extras = {}, {}

        def see(field):
            return relation == "self" or self.allowed(privacy[field], me, row["sub"])

        out = card(row, relation)
        out["banner"] = row["banner"]
        if show.get("favorites", True) and see("viewStats"):
            out["favorites"] = extras.get("favorites", [])
        if show.get("stats", True) and see("viewStats") and extras.get("stats"):
            out["stats"] = extras["stats"]
        if show.get("activity", True) and see("viewActivity") and extras.get("activity"):
            out["activity"] = extras["activity"]
        if see("viewPlaylists"):
            out["playlists"] = extras.get("playlists", [])
        return out

    def get_me(self, me):
        """Para o app restaurar o perfil depois de reinstalado."""
        row = self.s.user(me)
        if row is None or not row["username"]:
            raise ApiError(404, "Você ainda não tem perfil")
        out = card(row, "self")
        out["banner"] = row["banner"]
        out["privacy"] = self.privacy(row)
        out["show"] = json.loads(row["show"] or "{}")
        return out

    def notify(self, owner, kind, actor):
        self.s.db.execute("DELETE FROM notifications WHERE owner=? AND kind=? AND actor=?", (owner, kind, actor))
        self.s.db.execute("INSERT INTO notifications(owner,kind,actor,created_at) VALUES(?,?,?,?)", (owner, kind, actor, time.time()))

    def forget_request(self, x, y):
        self.s.db.execute("DELETE FROM notifications WHERE kind='friend_request' AND ((owner=? AND actor=?) OR (owner=? AND actor=?))", (x, y, y, x))

    def notifications(self, me, unread, limit):
        limit = max(1, min(int(limit), 50)) if str(limit).isdigit() else 30
        rows = self.s.db.execute("SELECT * FROM notifications WHERE owner=?" + (" AND read=0" if unread else "") +
                                 " ORDER BY created_at DESC, id DESC LIMIT ?", (me, limit)).fetchall()
        out = []
        for n in rows:
            u = self.s.user(n["actor"])
            if u and u["username"] and not self.s.blocked_either(me, n["actor"]):
                out.append({"id": str(n["id"]), "kind": n["kind"], "createdAt": int(n["created_at"] * 1000), "read": bool(n["read"]),
                            "payload": {"username": u["username"], "displayName": u["display_name"]}})
        return out

    def put_me(self, me, b):
        s = self.s
        name = str(b.get("displayName", ""))[:32]
        bio = str(b.get("bio", ""))[:190]
        username = str(b.get("username", "")).lower().lstrip("@")
        if username and not valid_username(username):
            raise ApiError(400, "Username inválido")
        if username:
            other = s.by_username(username)
            if other and other["sub"] != me:
                raise ApiError(409, "Username em uso")
        privacy = {k: v for k, v in (b.get("privacy") or {}).items() if v in AUDIENCES}
        show = {k: bool(v) for k, v in (b.get("show") or {}).items()}
        accent = int(b.get("accent", 4286242047)) & 0xFFFFFFFF
        row = s.user(me)
        if row is None:
            s.db.execute("INSERT INTO users(sub,username,display_name,bio,accent,privacy,show,created_at) VALUES(?,?,?,?,?,?,?,?)",
                         (me, username or None, name, bio, accent, json.dumps(privacy), json.dumps(show), time.time()))
        else:
            s.db.execute("UPDATE users SET username=?, display_name=?, bio=?, accent=?, privacy=?, show=? WHERE sub=?",
                         (username or None, name, bio, accent, json.dumps(privacy), json.dumps(show), me))
        # Imagens ausentes no pedido ficam como estavam (o app só as reenvia quando mudam).
        if "avatar" in b:
            s.db.execute("UPDATE users SET avatar=? WHERE sub=?", (image(b["avatar"], MAX_AVATAR), me))
        if "banner" in b:
            s.db.execute("UPDATE users SET banner=? WHERE sub=?", (image(b["banner"], MAX_BANNER), me))
        if any(k in b for k in ("favorites", "stats", "activity", "playlists")):
            s.db.execute("UPDATE users SET extras=? WHERE sub=?", (json.dumps(clean_extras(b)), me))
        return card(s.user(me), "self")

    def other(self, me, username):
        r = self.s.by_username(username)
        if not r:
            raise ApiError(404, "Usuário não encontrado")
        if r["sub"] == me:
            raise ApiError(400, "Ação inválida para você mesmo")
        if self.s.blocked_either(me, r["sub"]):
            raise ApiError(404, "Usuário não encontrado")
        return r

    def list_friends(self, me, which):
        rows = self.s.db.execute("SELECT * FROM friendships WHERE a=? OR b=?", (me, me)).fetchall()
        out = []
        for f in rows:
            other = f["b"] if f["a"] == me else f["a"]
            rel = "friend" if f["status"] == "accepted" else ("outgoing" if f["requester"] == me else "incoming")
            want = {"accepted": "friend"}.get(which, which)
            if rel != want or self.s.blocked_either(me, other):
                continue
            u = self.s.user(other)
            if u and u["username"]:
                out.append(card(u, rel))
        return sorted(out, key=lambda c: c["username"])

    def friend_action(self, me, username, action):
        s = self.s
        t = self.other(me, username)
        other = t["sub"]
        f = s.friendship(me, other)
        a, b = s.pair(me, other)
        mine = s.user(me)
        if action == "request" and (mine is None or not mine["username"]):
            raise ApiError(409, "Crie seu perfil (@) antes de adicionar pessoas")
        if action == "request":
            if f and f["status"] == "accepted":
                return {"relation": "friend"}
            if f and f["requester"] == me:
                return {"relation": "outgoing"}  # idempotente
            if f and f["requester"] == other:  # a outra pessoa já tinha pedido: aceita
                s.db.execute("UPDATE friendships SET status='accepted' WHERE a=? AND b=?", (a, b))
                self.forget_request(me, other)
                self.notify(other, "friend_accepted", me)
                return {"relation": "friend"}
            if not self.allowed(self.privacy(t)["sendRequests"], me, other):
                raise ApiError(403, "Este usuário não aceita solicitações")
            s.db.execute("INSERT INTO friendships(a,b,status,requester,created_at) VALUES(?,?,?,?,?)", (a, b, "pending", me, time.time()))
            self.notify(other, "friend_request", me)
            return {"relation": "outgoing"}
        if not f:
            raise ApiError(404, "Não há solicitação ou amizade")
        if action == "accept":
            if f["status"] != "pending" or f["requester"] != other:
                raise ApiError(409, "Não há solicitação recebida deste usuário")
            s.db.execute("UPDATE friendships SET status='accepted' WHERE a=? AND b=?", (a, b))
            self.forget_request(me, other)
            self.notify(other, "friend_accepted", me)
            return {"relation": "friend"}
        if action == "decline":
            if f["status"] != "pending" or f["requester"] != other:
                raise ApiError(409, "Não há solicitação recebida deste usuário")
        elif action == "cancel":
            if f["status"] != "pending" or f["requester"] != me:
                raise ApiError(409, "Não há solicitação enviada a este usuário")
        elif action == "remove":
            if f["status"] != "accepted":
                raise ApiError(409, "Vocês não são amigos")
        else:
            raise ApiError(404, "Ação inexistente")
        s.db.execute("DELETE FROM friendships WHERE a=? AND b=?", (a, b))
        self.forget_request(me, other)
        return {"relation": "none"}

    def block(self, me, username, on):
        s = self.s
        r = s.by_username(username)
        if not r or r["sub"] == me:
            raise ApiError(404, "Usuário não encontrado")
        other = r["sub"]
        if on:
            s.db.execute("INSERT OR IGNORE INTO blocks(blocker,blocked,created_at) VALUES(?,?,?)", (me, other, time.time()))
            a, b = s.pair(me, other)
            s.db.execute("DELETE FROM friendships WHERE a=? AND b=?", (a, b))  # bloquear desfaz amizade/solicitações
            s.db.execute("DELETE FROM notifications WHERE (owner=? AND actor=?) OR (owner=? AND actor=?)", (me, other, other, me))
            return {"relation": "blocked"}
        s.db.execute("DELETE FROM blocks WHERE blocker=? AND blocked=?", (me, other))
        return {"relation": "none"}


def make_handler(api: Api):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _do(self, method):
            u = urllib.parse.urlparse(self.path)
            if method == "GET" and u.path == "/v1/health":
                return self._send(200, {"ok": True})
            length = int(self.headers.get("Content-Length") or 0)
            if length > (MAX_PROFILE_BODY if method == "POST" and u.path == "/v1/me" else MAX_BODY):
                return self._send(413, {"error": "Corpo grande demais"})
            raw = self.rfile.read(length) if length else b""
            try:
                body = json.loads(raw.decode()) if raw else {}
                if not isinstance(body, dict):
                    raise ValueError
            except Exception:
                return self._send(400, {"error": "JSON inválido"})
            try:
                res = api.handle(method, u.path, urllib.parse.parse_qs(u.query), body, self.headers.get("Authorization"))
                self._send(200, res)
            except ApiError as e:
                self._send(e.code, {"error": e.message})
            except Exception:
                self._send(500, {"error": "Erro interno"})

        def _send(self, code, obj):
            data = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self): self._do("GET")
        def do_POST(self): self._do("POST")

    return H


def serve(port=8080, db_path="nebuly.db", dev=False):
    api = Api(Store(db_path), dev_verifier if dev else google_verifier)
    srv = ThreadingHTTPServer(("0.0.0.0", port), make_handler(api))
    return srv, api


if __name__ == "__main__":
    dev = os.environ.get("NEBULY_DEV_AUTH") == "1"
    srv, _ = serve(int(os.environ.get("PORT", "8080")), os.environ.get("NEBULY_DB", "nebuly.db"), dev)
    print("Nebuly server em :%s (dev=%s)" % (srv.server_address[1], dev))
    srv.serve_forever()
