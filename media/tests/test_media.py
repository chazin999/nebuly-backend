import glob, os, shutil, subprocess, sys, tempfile, time, unittest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import planner, policy, urlguard
from app import create_app
from config import Settings
from runner import RunnerError, classify

PUBLIC = lambda host: ["93.184.216.34"]


def raw_info(**o):
    base = {"id": "abc123", "extractor_key": "Youtube", "title": "Música de Teste", "uploader": "Canal", "channel_id": "UCtest", "duration": 60.0,
            "thumbnail": "https://i.ytimg.com/x.jpg", "webpage_url": "https://www.youtube.com/watch?v=abc123", "webpage_url_domain": "youtube.com",
            "license": "Creative Commons Attribution license (reuse allowed)", "availability": "public",
            "formats": [{"format_id": "140", "ext": "m4a", "vcodec": "none", "acodec": "mp4a.40.2", "abr": 129.5, "filesize": 900000},
                        {"format_id": "137", "ext": "mp4", "vcodec": "avc1", "acodec": "none", "height": 1080, "filesize": 9000000},
                        {"format_id": "136", "ext": "mp4", "vcodec": "avc1", "acodec": "none", "height": 720}]}
    base.update(o)
    return base


class FakeRunner:
    """Imita o yt-dlp. Para downloads gera um arquivo REAL com o FFmpeg (tom de 1 s), para provar o fluxo ponta a ponta."""
    def __init__(self):
        self.infos, self.calls, self.fail, self.size_mult = {}, [], None, 1

    def version(self): return "2099.01.01"
    @staticmethod
    def ffmpeg_available(): return shutil.which("ffmpeg") is not None
    def dump_json(self, url, timeout):
        self.calls.append(("info", url))
        if self.fail: raise self.fail
        return self.infos.get(url, raw_info(webpage_url=url))
    def search(self, q, source, limit, timeout):
        self.calls.append(("search", q, source, limit))
        return [{"id": "v1", "title": "Resultado", "uploader": "Ana", "duration": 100, "url": "https://youtube.com/watch?v=v1", "thumbnails": [{"url": "http://x"}, {"url": "https://t/1.jpg"}]}, {"title": "sem id"}]
    def download(self, url, args, timeout):
        self.calls.append(("download", url, args))
        if self.fail: raise self.fail
        out = args[args.index("-o") + 1].rsplit("/", 1)[0]
        ext = "mp4" if "--merge-output-format" in args else "m4a"
        subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=1", "-c:a", "aac", "-f", "ipod" if ext == "m4a" else "mp4", os.path.join(out, "abc123." + ext)], check=True)
        for junk, data in (("abc123.jpg", b"capa"), ("abc123.f251.webm.part", b"x" * 5000)):      # lixo que NÃO deve ser escolhido
            with open(os.path.join(out, junk), "wb") as f: f.write(data)
        if self.size_mult > 1:
            with open(os.path.join(out, "abc123." + ext), "ab") as f: f.write(b"0" * (self.size_mult * 1024 * 1024))


def mk(**env):
    r = FakeRunner()
    s = Settings({"NEBULY_DEV_AUTH": "1", **{k: str(v) for k, v in env.items()}})
    app = create_app(s, runner=r, resolver=PUBLIC)
    return app, app.test_client(), r


H = {"Authorization": "Bearer dev:u1"}


class UrlGuardTest(unittest.TestCase):
    def test_public_ok_internal_blocked(self):
        self.assertEqual(urlguard.check("https://www.tiktok.com/@u/video/1", PUBLIC), "https://www.tiktok.com/@u/video/1")
        for bad in ("http://127.0.0.1/a", "http://localhost/a", "https://10.0.0.5/x", "http://192.168.1.10/", "http://169.254.169.254/latest", "http://100.64.0.1/", "http://[::1]/",
                    "http://[fd00::1]/", "https://x.local/a", "https://svc.onrender.com.internal/a", "ftp://x.com/a", "file:///etc/passwd", "https://u:p@x.com/", "http://x.com:22/", "", "a b"):
            with self.assertRaises(urlguard.Blocked, msg=bad):
                urlguard.check(bad, lambda h: [h] if h[0].isdigit() or h[0] in "[:f" else PUBLIC(h))
        with self.assertRaises(urlguard.Blocked): urlguard.check("https://evil.example/a", lambda h: ["10.1.1.1"])            # nome -> IP interno
        with self.assertRaises(urlguard.Blocked): urlguard.check("https://mix.example/a", lambda h: ["8.8.8.8", "172.16.0.9"])
        with self.assertRaises(urlguard.Blocked): urlguard.check("https://nao.existe/a", lambda h: (_ for _ in ()).throw(OSError()))


class PolicyTest(unittest.TestCase):
    D = lambda self, **o: policy.decide(policy.normalize_info(raw_info(**o)), {"archive.org"}, {"youtube:uctest"}, 20)

    def test_creative_commons_allowed(self):
        ok, basis, _ = self.D(); self.assertEqual((ok, basis), (True, "LICENSE_CC"))
        self.assertTrue(self.D(license="cc-by")[0])

    def test_owner_authorized_sources(self):
        self.assertEqual(self.D(license=None)[:2], (True, "AUTHORIZED_CHANNEL"))
        ok, basis, _ = policy.decide(policy.normalize_info(raw_info(license=None, channel_id="x", webpage_url_domain="media.archive.org")), {"archive.org"}, set(), 20)
        self.assertEqual((ok, basis), (True, "AUTHORIZED_DOMAIN"))
        self.assertFalse(policy.decide(policy.normalize_info(raw_info(license=None, channel_id="x", webpage_url_domain="notarchive.org")), {"archive.org"}, set(), 20)[0])

    def test_blocked_without_basis_or_for_forbidden_content(self):
        ok, _, why = policy.decide(policy.normalize_info(raw_info(license="Standard YouTube License", channel_id="outro")), {"archive.org"}, {"youtube:uctest"}, 20)
        self.assertFalse(ok); self.assertTrue(why.startswith("Sem autorização"))
        for o in ({"is_live": True}, {"_type": "playlist", "entries": [{}]}, {"availability": "subscriber_only"}, {"duration": 99999}, {"formats": []}):
            self.assertFalse(self.D(**o)[0], o)
        drm = [dict(f, has_drm=True) for f in raw_info()["formats"]]
        self.assertFalse(self.D(formats=drm)[0])

    def test_drm_formats_are_never_exposed_and_thumbnail_is_sanitized(self):
        i = policy.normalize_info(raw_info(thumbnail="javascript:alert(1)", formats=raw_info()["formats"] + [{"format_id": "drm", "ext": "mp4", "vcodec": "avc1", "height": 2160, "has_drm": True}]))
        self.assertIsNone(i["thumbnail"]); self.assertTrue(i["hadDrmFormats"]); self.assertNotIn(2160, [f["height"] for f in i["formats"]])


class PlannerTest(unittest.TestCase):
    def args(self, **c): return planner.build_download_args(planner.parse_choice({"kind": "audio", **c}), "/tmp/j", 80, 20)

    def test_choices_are_validated(self):
        for bad in ({"kind": "gif"}, {"kind": "audio", "audioFormat": "exe"}, {"kind": "audio", "bitrateKbps": 7}, {"kind": "video", "height": 5}, {"kind": "video", "container": "avi"}, {"kind": "audio", "height": "-1"}):
            with self.assertRaises(planner.BadChoice, msg=str(bad)): planner.parse_choice(bad)

    def test_audio_commands(self):
        a = self.args(audioFormat="mp3", bitrateKbps=192)
        self.assertIn("-x", a); self.assertEqual(a[a.index("--audio-format") + 1], "mp3"); self.assertEqual(a[a.index("--audio-quality") + 1], "192K"); self.assertIn("--embed-thumbnail", a)
        o = self.args(audioFormat="best"); self.assertEqual(o[o.index("--audio-format") + 1], "best"); self.assertNotIn("--audio-quality", o)
        w = self.args(audioFormat="wav"); self.assertNotIn("--audio-quality", w); self.assertNotIn("--embed-thumbnail", w)

    def test_video_selectors_and_limits(self):
        c = planner.parse_choice({"kind": "video", "height": 1080})
        self.assertEqual(planner.video_selector(c), "bv*[vcodec^=avc1][height<=?1080]+ba[acodec^=mp4a]/bv*[vcodec^=avc1][height<=?1080]+ba/bv*[height<=?1080]+ba/b[height<=?1080]/b")
        self.assertEqual(planner.video_selector(dict(c, height=0, androidCompat=False)), "bv*+ba/b/b")
        a = planner.build_download_args(c, "/tmp/j", 80, 20)
        self.assertEqual(a[a.index("--match-filters") + 1], "!is_live & duration?<=1200"); self.assertEqual(a[a.index("--max-filesize") + 1], "80M"); self.assertEqual(a[a.index("--merge-output-format") + 1], "mp4")

    def test_pick_output_ignores_temp_files(self):
        files = [("a.f251.webm.part", 9000), ("a.jpg", 50), ("a.m4a", 400), ("a.info.json", 10), ("a.mp3", 300)]
        self.assertEqual(planner.pick_output(files, True), "a.m4a"); self.assertIsNone(planner.pick_output(files, False)); self.assertIsNone(planner.pick_output([("a.mp4", 0)], False))

    def test_error_classification_never_promises_bypass(self):
        self.assertEqual(classify("Sign in to confirm you're not a bot").kind, "BOT_CHECK")
        self.assertEqual(classify("ERROR: Unsupported URL: x").kind, "UNSUPPORTED"); self.assertEqual(classify("HTTP Error 429").kind, "RATE_LIMIT")
        self.assertEqual(classify("Private video").kind, "RESTRICTED"); self.assertEqual(classify("").kind, "OTHER")


class ApiTest(unittest.TestCase):
    def tmp_dirs(self): return set(glob.glob(os.path.join(tempfile.gettempdir(), "nebuly-dl-*")))

    def test_health_public_and_everything_else_needs_a_token(self):
        app, c, _ = mk()
        j = c.get("/v1/health").get_json(); self.assertEqual((j["ok"], j["ytdlp"], j["ffmpeg"]), (True, "2099.01.01", True))
        self.assertEqual(c.get("/v1/analyze?url=https://a.com/x").status_code, 401)
        self.assertEqual(c.get("/v1/capabilities", headers={"Authorization": "Bearer lixo"}).status_code, 401)

    def test_capabilities_are_honest_about_what_is_not_installed(self):
        _, c, _ = mk(); j = c.get("/v1/capabilities", headers=H).get_json()
        self.assertEqual({p["id"]: p["available"] for p in j["providers"]}, {"ytdlp": True, "gallery-dl": False, "instaloader": False, "cobalt": False}); self.assertFalse(j["streaming"])

    def test_analyze_returns_metadata_formats_and_the_decision(self):
        _, c, r = mk()
        j = c.get("/v1/analyze?url=https://www.youtube.com/watch?v=abc123", headers=H).get_json()
        self.assertEqual((j["title"], j["heights"], j["hasAudio"], j["hasVideo"]), ("Música de Teste", [1080, 720], True, True))
        self.assertEqual((j["authorization"]["allowed"], j["authorization"]["basis"]), (True, "LICENSE_CC"))
        self.assertNotIn("url", j["heights"]); c.get("/v1/analyze?url=https://www.youtube.com/watch?v=abc123", headers=H)
        self.assertEqual(sum(1 for x in r.calls if x[0] == "info"), 1)                        # a segunda consulta veio do cache

    def test_analyze_blocks_internal_addresses_before_the_runner(self):
        app = create_app(Settings({"NEBULY_DEV_AUTH": "1"}), runner=FakeRunner(), resolver=lambda h: ["10.0.0.7"]); c = app.test_client()
        r = c.get("/v1/analyze?url=https://qualquer.com/a", headers=H); self.assertEqual((r.status_code, r.get_json()["code"]), (400, "BLOCKED"))
        self.assertEqual(app.extensions["runner"].calls, [])

    def test_unauthorized_download_is_refused_and_nothing_is_processed(self):
        _, c, r = mk(); r.infos["https://site.com/v"] = raw_info(license="Standard YouTube License", webpage_url="https://site.com/v", webpage_url_domain="site.com", channel_id="x")
        before = self.tmp_dirs()
        resp = c.post("/v1/download", json={"url": "https://site.com/v", "kind": "audio"}, headers=H)
        self.assertEqual((resp.status_code, resp.get_json()["code"]), (403, "NOT_AUTHORIZED"))
        self.assertFalse(any(x[0] == "download" for x in r.calls)); self.assertEqual(self.tmp_dirs(), before)

    def test_authorized_download_streams_a_real_file_and_leaves_no_trace(self):
        _, c, r = mk(); before = self.tmp_dirs()
        resp = c.post("/v1/download", json={"url": "https://www.youtube.com/watch?v=abc123", "kind": "audio", "audioFormat": "m4a", "bitrateKbps": 128}, headers=H)
        self.assertEqual(resp.status_code, 200); data = resp.get_data()                      # get_data() consome o stream inteiro (e dispara a limpeza)
        self.assertEqual(resp.mimetype, "audio/mp4"); self.assertEqual(data[4:8], b"ftyp"); self.assertEqual(int(resp.headers["Content-Length"]), len(data))
        self.assertIn("filename*=UTF-8''M%C3%BAsica%20de%20Teste.m4a", resp.headers["Content-Disposition"]); self.assertEqual(resp.headers["X-Nebuly-Basis"], "LICENSE_CC")
        self.assertEqual(self.tmp_dirs(), before)                                              # pasta temporária apagada
        args = next(x for x in r.calls if x[0] == "download")[2]; self.assertEqual(args[args.index("--audio-quality") + 1], "128K")

    def test_video_download_merges_into_the_requested_container(self):
        _, c, r = mk(); resp = c.post("/v1/download", json={"url": "https://www.youtube.com/watch?v=abc123", "kind": "video", "height": 720, "container": "mp4"}, headers=H)
        self.assertEqual((resp.status_code, resp.mimetype), (200, "video/mp4")); resp.get_data()

    def test_only_one_download_at_a_time(self):
        app, c, _ = mk(); slots = app.extensions["slots"]; self.assertTrue(slots.acquire(blocking=False))     # simula um download em andamento
        resp = c.post("/v1/download", json={"url": "https://www.youtube.com/watch?v=abc123", "kind": "audio"}, headers=H)
        self.assertEqual((resp.status_code, resp.get_json()["code"]), (429, "BUSY")); slots.release()
        ok = c.post("/v1/download", json={"url": "https://www.youtube.com/watch?v=abc123", "kind": "audio"}, headers=H); self.assertEqual(ok.status_code, 200); ok.get_data()

    def test_failures_clean_up_and_release_the_slot(self):
        app, c, r = mk(); before = self.tmp_dirs()
        r.fail = None; r.infos["https://www.youtube.com/watch?v=abc123"] = raw_info()
        class Boom(FakeRunner):
            def download(self, url, args, timeout): raise RunnerError("Falha de rede ao acessar o site.", "NETWORK")
        app2 = create_app(Settings({"NEBULY_DEV_AUTH": "1"}), runner=Boom(), resolver=PUBLIC); c2 = app2.test_client()
        resp = c2.post("/v1/download", json={"url": "https://www.youtube.com/watch?v=abc123", "kind": "audio"}, headers=H)
        self.assertEqual((resp.status_code, resp.get_json()["code"]), (502, "NETWORK")); self.assertEqual(self.tmp_dirs(), before)
        self.assertTrue(app2.extensions["slots"].acquire(blocking=False))                       # a vaga foi devolvida

    def test_too_large_and_no_output_are_rejected_cleanly(self):
        before = self.tmp_dirs()
        app, c, r = mk(MAX_DOWNLOAD_MB=1); r.size_mult = 3
        resp = c.post("/v1/download", json={"url": "https://www.youtube.com/watch?v=abc123", "kind": "audio"}, headers=H); self.assertEqual((resp.status_code, resp.get_json()["code"]), (413, "TOO_LARGE"))
        class Empty(FakeRunner):
            def download(self, url, args, timeout): pass
        c2 = create_app(Settings({"NEBULY_DEV_AUTH": "1"}), runner=Empty(), resolver=PUBLIC).test_client()
        self.assertEqual(c2.post("/v1/download", json={"url": "https://www.youtube.com/watch?v=abc123", "kind": "audio"}, headers=H).get_json()["code"], "NO_OUTPUT")
        self.assertEqual(self.tmp_dirs(), before)

    def test_validation_search_and_rate_limit(self):
        _, c, r = mk()
        self.assertEqual(c.post("/v1/download", json={"url": "https://a.com/x", "kind": "gif"}, headers=H).get_json()["code"], "BAD_REQUEST")
        self.assertEqual(c.post("/v1/download", data="{x", headers=H).status_code, 400)
        j = c.get("/v1/search?q=musica&limit=99", headers=H).get_json(); self.assertEqual([i["id"] for i in j["items"]], ["v1"]); self.assertEqual(j["items"][0]["thumbnail"], "https://t/1.jpg")
        self.assertEqual(r.calls[-1], ("search", "musica", "youtube", 20))
        for q in ("a", "x" * 101, "a\x00b"): self.assertEqual(c.get("/v1/search?q=" + q, headers=H).status_code, 400)
        self.assertEqual(c.get("/v1/search?q=musica&source=tiktok", headers=H).status_code, 400)
        _, c3, _ = mk(RATE_LIMIT_PER_MIN=3); codes = [c3.get("/v1/capabilities", headers=H).status_code for _ in range(5)]; self.assertEqual(codes, [200, 200, 200, 429, 429])

    def test_upstream_failures_map_to_clear_http_errors(self):
        _, c, r = mk(); r.fail = RunnerError("Link não compatível com os extratores do yt-dlp.", "UNSUPPORTED")
        self.assertEqual(c.get("/v1/analyze?url=https://x.com/a", headers=H).status_code, 422)
        r.fail = RunnerError("anti-robô", "BOT_CHECK"); self.assertEqual(c.get("/v1/analyze?url=https://y.com/a", headers=H).get_json()["code"], "BOT_CHECK")


if __name__ == "__main__":
    unittest.main()
