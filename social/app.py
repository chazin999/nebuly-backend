"""Servidor social do Nebuly (Flask). Contrato compatível com o cliente Android existente (BackendClient) + presença,
notificações e eventos em tempo real (SSE). Dados SEMPRE no banco; só a presença é em memória."""
import json
import logging
import os
import queue
import threading
import time
import uuid
from collections import defaultdict, deque

from flask import Flask, Response, g, jsonify, request, stream_with_context
from werkzeug.exceptions import HTTPException

import service as svc
from auth import TokenVerifier
from config import Settings
from db import Database, migrate, now
from hub import Hub

HERE = os.path.dirname(os.path.abspath(__file__))
log = logging.getLogger("nebuly.social")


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


def create_app(settings=None, verifier=None, database=None, run_migrations=True):
    s = settings or Settings()
    logging.basicConfig(level=getattr(logging, s.log_level, logging.INFO), format="%(asctime)s %(levelname)s %(name)s %(message)s")
    app = Flask(__name__)
    app.config["MAX_CONTENT_LENGTH"] = 16 * 1024
    db = database or Database(s.database_url)
    if run_migrations:
        migrate(db, os.path.join(HERE, "migrations"), log=log.info)
    hub, verifier = Hub(), verifier or TokenVerifier(s)
    user_rl, anon_rl = RateLimiter(s.rate_limit_per_min), RateLimiter(s.anon_rate_limit_per_min)
    if s.dev_auth:
        log.warning("NEBULY_DEV_AUTH ligado: aceite apenas em testes locais, NUNCA em produção")
    if not s.google_client_ids and not s.dev_auth:
        log.warning("NEBULY_GOOGLE_CLIENT_IDS vazio: nenhuma autenticação será aceita")
    app.extensions.update(db=db, hub=hub, settings=s)

    def ip():
        return (request.headers.get("X-Forwarded-For", request.remote_addr or "?").split(",")[0]).strip()

    def publish(events):
        for sub, ev in events:
            hub.publish(sub, ev)

    def set_presence(sub, online):
        """Atualiza last_seen e avisa os amigos conectados (conforme a privacidade)."""
        with db.session() as c:
            c.run("UPDATE users SET last_seen = ? WHERE sub = ?", (now(), sub))
            u = svc.get_user(c, sub)
            friends = svc.friend_subs_for_presence(c, sub)
        if u and u["username"]:
            for f in friends:
                hub.publish(f, {"type": "presence", "username": u["username"], "online": online, "lastSeen": now()})

    # ---------------------------------------------------------------- ciclo de requisição
    @app.before_request
    def _before():
        g.t0, g.rid = time.time(), uuid.uuid4().hex[:8]
        g.sub = None
        if request.method == "OPTIONS" or request.path == "/v1/health":
            return None
        if not anon_rl.allow("ip:" + ip()) and not request.headers.get("Authorization"):
            raise svc.ApiError(429, "Muitas requisições", "RATE_LIMIT")
        auth = request.headers.get("Authorization", "")
        if not auth.startswith("Bearer "):
            raise svc.ApiError(401, "Token ausente", "UNAUTHORIZED")
        sub = verifier.verify(auth[7:])
        if not sub:
            anon_rl.allow("ip:" + ip())
            raise svc.ApiError(401, "Token inválido ou expirado", "UNAUTHORIZED")
        if not user_rl.allow(sub):
            raise svc.ApiError(429, "Muitas requisições", "RATE_LIMIT")
        g.sub = sub
        return None

    @app.after_request
    def _after(resp):
        origin = request.headers.get("Origin")
        if origin and origin in s.cors_origins:  # só origens explicitamente liberadas (o app Android nem usa CORS)
            resp.headers["Access-Control-Allow-Origin"] = origin
            resp.headers["Vary"] = "Origin"
            resp.headers["Access-Control-Allow-Headers"] = "Authorization, Content-Type"
            resp.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
        resp.headers["X-Content-Type-Options"] = "nosniff"
        if resp.mimetype != "text/event-stream":
            resp.headers["Cache-Control"] = "no-store"
        log.info("%s %s %s %s %dms rid=%s", request.method, request.path, resp.status_code, "u" if g.get("sub") else "-", int((time.time() - g.get("t0", time.time())) * 1000), g.get("rid"))
        return resp

    @app.errorhandler(svc.ApiError)
    def _api_error(e):
        return jsonify({"error": e.message, "code": e.kind}), e.code

    @app.errorhandler(HTTPException)
    def _http(e):
        return jsonify({"error": {413: "Corpo grande demais", 404: "Rota inexistente", 405: "Método não permitido"}.get(e.code, e.description), "code": "NOT_FOUND" if e.code == 404 else "BAD_REQUEST"}), e.code

    @app.errorhandler(Exception)
    def _boom(e):
        if svc.is_unique_violation(e):
            return jsonify({"error": "Já existe (conflito de unicidade)", "code": "CONFLICT"}), 409
        log.exception("erro interno rid=%s", g.get("rid"))
        return jsonify({"error": "Erro interno", "code": "INTERNAL"}), 500

    def body():
        b = request.get_json(silent=True)
        if b is None and request.data:
            raise svc.ApiError(400, "JSON inválido", "BAD_REQUEST")
        if b is not None and not isinstance(b, dict):
            raise svc.ApiError(400, "JSON inválido", "BAD_REQUEST")
        return b or {}

    # ---------------------------------------------------------------- rotas
    @app.get("/v1/health")
    def health():
        try:
            with db.session() as c:
                c.one("SELECT 1 AS ok")
            return jsonify({"ok": True, "db": "postgres" if db.is_pg else "sqlite", "online": hub.online_count()})
        except Exception:
            log.exception("health: banco indisponível")
            return jsonify({"ok": False, "db": "down"}), 503

    @app.get("/v1/me")
    def me_get():
        with db.session() as c:
            u = svc.get_user(c, g.sub)
            if not u:
                raise svc.ApiError(404, "Perfil ainda não criado", "NOT_FOUND")
            return jsonify(svc.card(c, u, g.sub, hub))

    @app.post("/v1/me")
    def me_put():
        with db.session() as c:
            u = svc.put_me(c, g.sub, body())
            return jsonify(svc.card(c, u, g.sub, hub))

    @app.get("/v1/usernames/<u>")
    def usernames(u):
        with db.session() as c:
            return jsonify(svc.username_available(c, g.sub, u))

    @app.get("/v1/users")
    def users_search():
        with db.session() as c:
            return jsonify({"users": svc.search_users(c, g.sub, request.args.get("q"), hub)})

    @app.get("/v1/users/<username>")
    def user_get(username):
        with db.session() as c:
            return jsonify(svc.public_profile(c, g.sub, username, hub))

    @app.get("/v1/friends")
    def friends():
        with db.session() as c:
            return jsonify({"users": svc.list_friends(c, g.sub, "friend", hub)})

    @app.get("/v1/friends/requests/incoming")
    def req_in():
        with db.session() as c:
            return jsonify({"users": svc.list_friends(c, g.sub, "incoming", hub)})

    @app.get("/v1/friends/requests/outgoing")
    def req_out():
        with db.session() as c:
            return jsonify({"users": svc.list_friends(c, g.sub, "outgoing", hub)})

    @app.post("/v1/friends/<username>/<action>")
    def friend_act(username, action):
        events = []
        with db.session() as c:
            r = svc.friend_action(c, events, g.sub, username, action)
        publish(events)  # só depois do commit
        return jsonify(r)

    @app.get("/v1/blocks")
    def blocks():
        with db.session() as c:
            return jsonify({"users": svc.list_blocked(c, g.sub)})

    @app.post("/v1/blocks/<username>")
    def block_on(username):
        with db.session() as c:
            return jsonify(svc.set_block(c, g.sub, username, True))

    @app.post("/v1/blocks/<username>/remove")
    def block_off(username):
        with db.session() as c:
            return jsonify(svc.set_block(c, g.sub, username, False))

    @app.post("/v1/reports")
    def reports():
        b = body()
        with db.session() as c:
            return jsonify(svc.report(c, g.sub, b.get("username"), b.get("reason")))

    @app.get("/v1/notifications")
    def notifications():
        with db.session() as c:
            return jsonify({"notifications": svc.list_notifications(c, g.sub, request.args.get("unread") in ("1", "true"), request.args.get("limit", 50))})

    @app.post("/v1/notifications/read")
    def notifications_read():
        b = body()
        with db.session() as c:
            return jsonify({"updated": svc.mark_read(c, g.sub, b.get("ids"), bool(b.get("all")))})

    @app.get("/v1/events")
    def events():
        sub = g.sub
        q, first = hub.register(sub)
        if first:
            set_presence(sub, True)
        with db.session() as c:
            backlog = svc.list_notifications(c, sub, True, 50)

        def sse(name, data):
            return "event: %s\ndata: %s\n\n" % (name, json.dumps(data, ensure_ascii=False))

        def stream():
            last_touch = time.time()
            try:
                yield "retry: 5000\n" + sse("hello", {"ok": True, "unread": len(backlog)})
                for n in reversed(backlog):
                    yield sse("notification", {"type": "notification", **n})
                while True:
                    try:
                        ev = q.get(timeout=s.sse_keepalive_s)
                        yield sse(ev.get("type", "message"), ev)
                    except queue.Empty:
                        yield ": ping\n\n"
                        if time.time() - last_touch > 120:  # mantém "visto por último" atualizado
                            last_touch = time.time()
                            with db.session() as c:
                                c.run("UPDATE users SET last_seen = ? WHERE sub = ?", (now(), sub))
            finally:
                if hub.unregister(sub, q):
                    set_presence(sub, False)

        return Response(stream_with_context(stream()), mimetype="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "Connection": "keep-alive"})

    return app


app = None


def get_app():
    global app
    if app is None:
        app = create_app()
    return app
