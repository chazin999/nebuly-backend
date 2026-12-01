import json, os, queue, sys, tempfile, unittest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from app import create_app
from auth import TokenVerifier
from config import Settings
from db import Database, migrate


def settings(**kw):
    s = Settings({"DATABASE_URL": "sqlite:///" + kw.pop("path"), "NEBULY_DEV_AUTH": "1", **{k: str(v) for k, v in kw.items()}})
    return s


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.path = os.path.join(self.dir, "t.db")
        self.app = create_app(settings(path=self.path))
        self.c = self.app.test_client()
        self.hub = self.app.extensions["hub"]

    def call(self, who, method, url, body=None):
        h = {"Authorization": "Bearer dev:" + who} if who else {}
        r = self.c.open(url, method=method, json=body, headers=h)
        return r.status_code, (r.get_json(silent=True) or {})

    def mk(self, who, username, **extra):
        st, d = self.call(who, "POST", "/v1/me", {"displayName": username.title(), "username": username, **extra})
        self.assertEqual(st, 200, d)
        return d

    def befriend(self, a, ua, b, ub):
        self.call(a, "POST", "/v1/friends/%s/request" % ub); self.call(b, "POST", "/v1/friends/%s/accept" % ua)


class AuthAndProfile(Base):
    def test_health_is_public_and_reports_the_database(self):
        st, d = self.call(None, "GET", "/v1/health")
        self.assertEqual((st, d["ok"], d["db"]), (200, True, "sqlite"))

    def test_everything_else_needs_a_valid_token(self):
        self.assertEqual(self.call(None, "GET", "/v1/friends")[0], 401)
        r = self.c.get("/v1/friends", headers={"Authorization": "Bearer lixo"}); self.assertEqual(r.status_code, 401)
        self.assertEqual(r.get_json()["code"], "UNAUTHORIZED")

    def test_registration_and_username_rules(self):
        self.assertEqual(self.call("a", "GET", "/v1/me")[0], 404)      # ainda sem perfil
        d = self.mk("a", "ana_lima")
        self.assertEqual((d["username"], d["relation"]), ("ana_lima", "self"))
        self.assertEqual(self.call("a", "GET", "/v1/me")[1]["displayName"], "Ana_Lima")
        self.assertEqual(self.call("b", "POST", "/v1/me", {"username": "ANA_LIMA"})[0], 409)   # sem diferenciar maiúsculas
        for bad in ("a", "ab..cd", "_ana", "ana_", "a" * 21, "ana lima", "ação"):
            self.assertEqual(self.call("b", "POST", "/v1/me", {"username": bad})[0], 400, bad)
        self.assertEqual(self.call("b", "GET", "/v1/usernames/ana_lima")[1]["available"], False)
        self.assertEqual(self.call("a", "GET", "/v1/usernames/ana_lima")[1]["available"], True)
        self.mk("a", "ana_nova")                                        # trocar libera o antigo
        self.assertEqual(self.call("b", "GET", "/v1/usernames/ana_lima")[1]["available"], True)

    def test_validation_and_limits(self):
        self.assertEqual(self.c.post("/v1/me", data="{nao", headers={"Authorization": "Bearer dev:a", "Content-Type": "application/json"}).status_code, 400)
        self.assertEqual(self.c.post("/v1/me", data="x" * 20000, headers={"Authorization": "Bearer dev:a"}).status_code, 413)
        self.assertEqual(self.call("a", "POST", "/v1/me", {"username": "ana", "accent": "xx"})[0], 400)
        d = self.call("a", "POST", "/v1/me", {"username": "ana", "bio": "x" * 500, "displayName": "n" * 99, "privacy": {"findMe": "TODOS", "viewStats": "NOBODY"}})
        self.assertEqual(d[0], 200); self.assertEqual(len(d[1]["bio"]), 190); self.assertEqual(len(d[1]["displayName"]), 32)

    def test_rate_limit(self):
        app = create_app(settings(path=os.path.join(self.dir, "r.db"), RATE_LIMIT_PER_MIN=4)); c = app.test_client()
        codes = [c.get("/v1/me", headers={"Authorization": "Bearer dev:a"}).status_code for _ in range(6)]
        self.assertEqual(codes[:4], [404] * 4); self.assertEqual(codes[4], 429)

    def test_cors_only_for_allowed_origins(self):
        app = create_app(settings(path=os.path.join(self.dir, "c.db"), CORS_ORIGINS="https://painel.exemplo.com")); c = app.test_client()
        ok = c.get("/v1/health", headers={"Origin": "https://painel.exemplo.com"}); no = c.get("/v1/health", headers={"Origin": "https://evil.com"})
        self.assertEqual(ok.headers.get("Access-Control-Allow-Origin"), "https://painel.exemplo.com"); self.assertIsNone(no.headers.get("Access-Control-Allow-Origin"))
        self.assertIsNone(self.c.get("/v1/health", headers={"Origin": "https://painel.exemplo.com"}).headers.get("Access-Control-Allow-Origin"))   # sem config: nenhuma


class Friends(Base):
    def test_search_privacy_and_validation(self):
        self.mk("a", "ana"); self.mk("b", "anabela"); self.mk("c", "anaoculta", privacy={"findMe": "NOBODY"}); self.mk("d", "ana_x")
        names = [u["username"] for u in self.call("a", "GET", "/v1/users?q=ana")[1]["users"]]
        self.assertEqual(names, ["ana_x", "anabela"])
        self.assertEqual([u["username"] for u in self.call("a", "GET", "/v1/users?q=ana_")[1]["users"]], ["ana_x"])   # "_" não é curinga
        for q in ("a", "a" * 30, "ana%", "an a", ""):
            self.assertEqual(self.call("a", "GET", "/v1/users?q=" + q)[0], 400, q)
        self.assertEqual(self.call("a", "GET", "/v1/users/anaoculta")[0], 404)

    def test_full_friend_flow_with_persistent_notifications(self):
        self.mk("a", "ana"); self.mk("b", "beto")
        self.assertEqual(self.call("a", "POST", "/v1/friends/beto/request")[1]["relation"], "outgoing")
        self.assertEqual(self.call("a", "POST", "/v1/friends/beto/request")[1]["relation"], "outgoing")   # idempotente
        st, n = self.call("b", "GET", "/v1/notifications?unread=1")
        self.assertEqual([(x["kind"], x["payload"]["username"]) for x in n["notifications"]], [("friend_request", "ana")])   # chegou mesmo com beto offline
        self.assertEqual([u["username"] for u in self.call("b", "GET", "/v1/friends/requests/incoming")[1]["users"]], ["ana"])
        self.assertEqual(self.call("a", "POST", "/v1/friends/beto/accept")[0], 409)                      # quem pediu não aceita
        self.assertEqual(self.call("b", "POST", "/v1/friends/ana/accept")[1]["relation"], "friend")
        self.assertEqual([x["kind"] for x in self.call("a", "GET", "/v1/notifications")[1]["notifications"]], ["friend_accepted"])
        self.assertEqual([u["username"] for u in self.call("a", "GET", "/v1/friends")[1]["users"]], ["beto"])
        self.assertEqual(self.call("a", "POST", "/v1/friends/beto/remove")[1]["relation"], "none")
        self.assertEqual(self.call("b", "GET", "/v1/friends")[1]["users"], [])
        nid = n["notifications"][0]["id"]
        self.assertEqual(self.call("b", "POST", "/v1/notifications/read", {"ids": [nid]})[1]["updated"], 1)
        self.assertEqual(self.call("b", "GET", "/v1/notifications?unread=1")[1]["notifications"], [])
        self.assertEqual(self.call("a", "POST", "/v1/notifications/read", {"ids": [nid]})[1]["updated"], 0)   # não mexe em notificação alheia

    def test_realtime_event_reaches_an_online_user(self):
        self.mk("a", "ana"); self.mk("b", "beto")
        q, _ = self.hub.register("b")                          # beto está com o app aberto
        self.call("a", "POST", "/v1/friends/beto/request")
        ev = q.get(timeout=1)
        self.assertEqual((ev["type"], ev["kind"], ev["payload"]["username"]), ("notification", "friend_request", "ana"))

    def test_decline_cancel_mutual_and_privacy(self):
        self.mk("a", "ana"); self.mk("b", "beto"); self.mk("c", "caio"); self.mk("d", "duda", privacy={"sendRequests": "NOBODY"})
        self.call("a", "POST", "/v1/friends/beto/request"); self.assertEqual(self.call("b", "POST", "/v1/friends/ana/decline")[1]["relation"], "none")
        self.call("a", "POST", "/v1/friends/caio/request"); self.assertEqual(self.call("a", "POST", "/v1/friends/caio/cancel")[1]["relation"], "none")
        self.call("a", "POST", "/v1/friends/beto/request")
        self.assertEqual(self.call("b", "POST", "/v1/friends/ana/request")[1]["relation"], "friend")       # pedidos cruzados
        self.assertEqual(self.call("a", "POST", "/v1/friends/ana/request")[0], 400)                         # a si mesmo
        self.assertEqual(self.call("a", "POST", "/v1/friends/duda/request")[0], 403)
        self.assertEqual(self.call("a", "POST", "/v1/friends/inexistente/request")[0], 404)
        self.assertEqual(self.call("a", "POST", "/v1/friends/beto/vender")[0], 404)                         # ação inexistente
        self.call("e", "POST", "/v1/me", {"displayName": "Sem username"})
        self.assertEqual(self.call("e", "POST", "/v1/friends/ana/request")[1]["code"], "PROFILE_REQUIRED")

    def test_block_hides_removes_and_report(self):
        self.mk("a", "ana"); self.mk("b", "beto"); self.befriend("a", "ana", "b", "beto")
        self.assertEqual(self.call("a", "POST", "/v1/blocks/beto")[1]["relation"], "blocked")
        self.assertEqual(self.call("a", "GET", "/v1/friends")[1]["users"], [])
        self.assertEqual(self.call("b", "GET", "/v1/users/ana")[0], 404); self.assertEqual(self.call("b", "POST", "/v1/friends/ana/request")[0], 404)
        self.assertEqual([u["username"] for u in self.call("a", "GET", "/v1/blocks")[1]["users"]], ["beto"])
        self.call("a", "POST", "/v1/blocks/beto/remove"); self.assertEqual(self.call("b", "GET", "/v1/users/ana")[0], 200)
        self.assertEqual(self.call("a", "POST", "/v1/reports", {"username": "beto", "reason": "spam"})[0], 200)
        self.assertEqual(self.call("a", "POST", "/v1/reports", {"username": "beto", "reason": ""})[0], 400)


class Presence(Base):
    def test_presence_is_visible_to_friends_only_and_respects_privacy(self):
        self.mk("a", "ana"); self.mk("b", "beto"); self.mk("c", "caio"); self.befriend("a", "ana", "b", "beto")
        row = lambda who, u: [x for x in self.call(who, "GET", "/v1/friends")[1]["users"] if x["username"] == u][0]
        self.assertFalse(row("a", "beto")["online"])
        q, _ = self.hub.register("b")
        self.assertTrue(row("a", "beto")["online"])
        self.assertNotIn("online", self.call("c", "GET", "/v1/users/beto")[1])         # quem não é amigo não vê presença
        self.mk("b", "beto", privacy={"viewActivity": "NOBODY"})
        self.assertNotIn("online", row("a", "beto"))                                    # privacidade escolhida por ele
        self.hub.unregister("b", q)

    def test_sse_stream_hello_backlog_and_presence_events(self):
        self.mk("a", "ana"); self.mk("b", "beto"); self.befriend("a", "ana", "b", "beto")
        h = lambda w: {"Authorization": "Bearer dev:" + w}
        rb = self.c.get("/v1/events", headers=h("b"), buffered=False); ib = iter(rb.response)
        first = next(ib).decode()
        self.assertIn("event: hello", first)
        self.assertEqual(rb.mimetype, "text/event-stream")
        self.assertIn("event: notification", next(ib).decode())                          # backlog: o pedido de amizade que ele ainda não tinha visto
        self.assertTrue(self.hub.is_online("b"))
        ra = self.c.get("/v1/events", headers=h("a"), buffered=False); ia = iter(ra.response); next(ia)   # ana conecta -> beto é avisado
        ev = next(ib).decode()
        self.assertIn("event: presence", ev); data = json.loads(ev.split("data: ", 1)[1]); self.assertEqual((data["username"], data["online"]), ("ana", True))
        ra.close()                                                                       # ana desconecta -> offline
        ev = next(ib).decode(); data = json.loads(ev.split("data: ", 1)[1]); self.assertEqual((data["username"], data["online"]), ("ana", False))
        self.assertFalse(self.hub.is_online("a"))
        rb.close(); self.assertFalse(self.hub.is_online("b"))

    def test_unread_notifications_are_delivered_when_connecting(self):
        self.mk("a", "ana"); self.mk("b", "beto"); self.call("a", "POST", "/v1/friends/beto/request")
        rb = self.c.get("/v1/events", headers={"Authorization": "Bearer dev:b"}, buffered=False); ib = iter(rb.response)
        hello = next(ib).decode(); self.assertIn('"unread": 1', hello)
        n = next(ib).decode(); self.assertIn("event: notification", n); self.assertIn("friend_request", n); rb.close()


class Persistence(Base):
    def test_data_survives_a_restart(self):
        self.mk("a", "ana"); self.mk("b", "beto"); self.befriend("a", "ana", "b", "beto")
        app2 = create_app(settings(path=self.path)); c2 = app2.test_client()          # "reinício do servidor": nova instância, mesmo banco
        r = c2.get("/v1/friends", headers={"Authorization": "Bearer dev:a"}).get_json()
        self.assertEqual([u["username"] for u in r["users"]], ["beto"])
        self.assertEqual(c2.get("/v1/me", headers={"Authorization": "Bearer dev:b"}).get_json()["username"], "beto")

    def test_migrations_are_idempotent(self):
        db = Database("sqlite:///" + self.path)
        self.assertEqual(migrate(db, os.path.join(os.path.dirname(__file__), "..", "migrations"), log=lambda *_: None), [])   # já aplicadas na criação do app
        with db.session() as c:
            self.assertEqual([r["version"] for r in c.all("SELECT version FROM schema_migrations")], ["001_init.sql"])

    def test_username_unique_index_exists_in_the_database(self):
        db = Database("sqlite:///" + self.path); self.mk("a", "ana")
        with self.assertRaises(Exception):
            with db.session() as c:
                c.run("INSERT INTO users (sub, username, username_lc, created_at) VALUES ('x', 'ANA', 'ana', 1)")


class GoogleVerifier(unittest.TestCase):
    def mk(self, info, **kw):
        calls = []
        s = Settings({"NEBULY_GOOGLE_CLIENT_IDS": "meu-id.apps.googleusercontent.com", **kw})
        def fetch(t):
            calls.append(t)
            if t.startswith("dev:"):
                raise ValueError("o Google não conhece este token")   # como o tokeninfo real
            return info
        return TokenVerifier(s, fetch=fetch), calls

    def info(self, **o):
        import time
        return {"aud": "meu-id.apps.googleusercontent.com", "iss": "https://accounts.google.com", "exp": str(int(time.time()) + 600), "sub": "1234", **o}

    def test_valid_token_is_accepted_and_cached(self):
        v, calls = self.mk(self.info())
        self.assertEqual(v.verify("tok"), "1234"); self.assertEqual(v.verify("tok"), "1234"); self.assertEqual(len(calls), 1)

    def test_wrong_audience_issuer_expired_and_garbage_are_rejected(self):
        for bad in (self.info(aud="outro-app"), self.info(iss="https://evil.com"), self.info(exp="1"), self.info(sub="")):
            self.assertIsNone(self.mk(bad)[0].verify("tok"))
        self.assertIsNone(self.mk(self.info())[0].verify("")); self.assertIsNone(self.mk(self.info())[0].verify("x" * 5000))

    def test_dev_tokens_are_rejected_unless_explicitly_enabled(self):
        v, _ = self.mk(self.info()); self.assertIsNone(v.verify("dev:alguem"))
        v2, _ = self.mk(self.info(), NEBULY_DEV_AUTH="1"); self.assertEqual(v2.verify("dev:alguem"), "alguem")

    def test_no_configured_client_id_accepts_nothing(self):
        self.assertIsNone(TokenVerifier(Settings({}), fetch=lambda t: self.info()).verify("tok"))


if __name__ == "__main__":
    unittest.main()
