"""Regression tests covering all v5.0.3 security, SQLite, recommender, Together, Sketch, and annotation fixes."""

import http.client
import io
import json
import os
import sqlite3
import stat
import tempfile
import threading
import time
import unittest
import urllib.error
from unittest.mock import patch

from helpers import load_server, serve_local


class SecurityAndTransportAuditTest(unittest.TestCase):
    def test_read_only_blocks_login_routes(self):
        s = load_server({
            "MCP_AUTH_TOKEN": "a" * 32,
            "MCP_READ_ONLY": "true",
            "MCP_HOST": "127.0.0.1",
        })
        server = s.ThreadedHTTPServer(("127.0.0.1", 0), s.MCPHandler)
        with serve_local(server) as port:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            try:
                conn.request("GET", "/login")
                r1 = conn.getresponse()
                r1.read()
                self.assertEqual(r1.status, 403)
                conn.request("POST", "/login", "password=" + "a" * 32,
                             {"Content-Type": "application/x-www-form-urlencoded"})
                r2 = conn.getresponse()
                r2.read()
                self.assertEqual(r2.status, 403)
            finally:
                conn.close()

    def test_web_login_uses_ephemeral_key_and_active_session_allowlist(self):
        s = load_server({
            "MCP_AUTH_TOKEN": "t" * 32,
            "MCP_OAUTH_SIGNING_KEY": "k" * 32,
        })
        self.assertIsNotNone(s.WEB_LOGIN)
        self.assertNotEqual(s.WEB_LOGIN._secret, s.SIGNING_SECRET.encode())
        self.assertNotEqual(s.WEB_LOGIN._secret, b"t" * 32)
        # Forged HMAC token using the internal signing key directly must fail because it isn't in _active_sessions.
        from oauth import _sign
        forged_claims = {
            "typ": "admin_login",
            "jti": "forged123",
            "csrf": "csrf123",
            "exp": int(time.time()) + 600,
        }
        forged_tok = _sign(s.WEB_LOGIN._secret, s.WEB_LOGIN._context, forged_claims)
        self.assertIsNone(s.WEB_LOGIN.verify_session(f"{s.WEB_LOGIN.COOKIE_NAME}={forged_tok}"))
        # Genuine issued session verifies until revoked.
        real_tok, sess = s.WEB_LOGIN.issue_session()
        self.assertEqual(s.WEB_LOGIN.verify_session(f"{s.WEB_LOGIN.COOKIE_NAME}={real_tok}")["jti"], sess["jti"])
        s.WEB_LOGIN.revoke_session(sess)
        self.assertIsNone(s.WEB_LOGIN.verify_session(f"{s.WEB_LOGIN.COOKIE_NAME}={real_tok}"))

    def test_multi_xff_headers_and_xfp_secure_cookie(self):
        s = load_server({
            "MCP_AUTH_TOKEN": "t" * 32,
            "MCP_TRUST_PROXY": "true",
            "MCP_HOST": "127.0.0.1",
        })
        server = s.ThreadedHTTPServer(("127.0.0.1", 0), s.MCPHandler)
        with serve_local(server) as port:
            # Multiple X-Forwarded-For headers: rightmost IP must win for lockout tracking.
            for _ in range(5):
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                try:
                    conn.putrequest("POST", "/login", skip_host=True)
                    conn.putheader("Host", f"127.0.0.1:{port}")
                    conn.putheader("Content-Type", "application/x-www-form-urlencoded")
                    conn.putheader("X-Forwarded-For", "1.1.1.1")
                    conn.putheader("X-Forwarded-For", "2.2.2.2, 203.0.113.9")
                    body = b"password=wrongpasswordwrongpassword"
                    conn.putheader("Content-Length", str(len(body)))
                    conn.endheaders(body)
                    resp = conn.getresponse()
                    resp.read()
                    self.assertIn(resp.status, (200, 401))
                finally:
                    conn.close()
            # 6th attempt from same rightmost IP (even with different first header) must get 429.
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            try:
                conn.putrequest("POST", "/login", skip_host=True)
                conn.putheader("Host", f"127.0.0.1:{port}")
                conn.putheader("Content-Type", "application/x-www-form-urlencoded")
                conn.putheader("X-Forwarded-For", "9.9.9.9")
                conn.putheader("X-Forwarded-For", "203.0.113.9")
                body = ("password=" + "t" * 32).encode()
                conn.putheader("Content-Length", str(len(body)))
                conn.endheaders(body)
                resp = conn.getresponse()
                resp.read()
                self.assertEqual(resp.status, 429)
            finally:
                conn.close()

            # Valid login from a fresh IP with X-Forwarded-Proto: https sets Secure flag on cookie.
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            try:
                conn.request(
                    "POST", "/login",
                    "password=" + "t" * 32,
                    {
                        "Host": f"127.0.0.1:{port}",
                        "Content-Type": "application/x-www-form-urlencoded",
                        "X-Forwarded-For": "203.0.113.42",
                        "X-Forwarded-Proto": "https",
                    },
                )
                resp = conn.getresponse()
                resp.read()
                self.assertEqual(resp.status, 303)
                set_cookie = resp.getheader("Set-Cookie") or ""
                self.assertIn("Secure", set_cookie)
            finally:
                conn.close()

    def test_media_url_ssrf_and_stream_mime_csp_headers(self):
        s = load_server({"MCP_AUTH_TOKEN": "t" * 32, "MCP_HOST": "127.0.0.1"})
        for bad in (
            "https://127.1/a.mp3",
            "https://2130706433/a.mp3",
            "https://0x7f000001/a.mp3",
            "https://0177.0.0.1/a.mp3",
            "https://metadata.google.internal/a.mp3",
            "https://intranet/a.mp3",
            "https://nas.local/a.mp3",
        ):
            self.assertFalse(s._valid_media_url(bad), f"Expected SSRF rejection for {bad}")
        self.assertTrue(s._valid_media_url("https://m7.music.126.net/track.mp3"))

        with patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("127.0.0.1", 443))]):
            with self.assertRaises(urllib.error.URLError):
                s._check_media_host_dns("https://rebind.example/a.mp3")

        # Stream proxy must override dangerous MIME types, attach sandbox CSP, and strip CR/LF.
        class FakeResp:
            status = 200
            headers = {
                "Content-Type": "text/html; charset=utf-8",
                "Content-Length": "4",
                "Accept-Ranges": "bytes\r\nX-Injected: bad",
            }
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def close(self): pass
            def read(self, n=-1):
                if getattr(self, "_done", False):
                    return b""
                self._done = True
                return b"ID3\x00"

        s.resolve_song_url = lambda sid, level: {"url": "https://m7.music.126.net/a.mp3"}
        s._media_urlopen = lambda req, timeout=20: FakeResp()
        tok = s.STREAM_SIGNER.sign(123, "standard")
        server = s.ThreadedHTTPServer(("127.0.0.1", 0), s.MCPHandler)
        with serve_local(server) as port:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            try:
                conn.request("GET", f"/stream/123?token={tok}")
                resp = conn.getresponse()
                body = resp.read()
                self.assertEqual(resp.status, 200)
                self.assertEqual(body, b"ID3\x00")
                self.assertEqual(resp.getheader("Content-Type"), "audio/mpeg")
                self.assertEqual(resp.getheader("Content-Security-Policy"), "default-src 'none'; sandbox")
                self.assertEqual(resp.getheader("Content-Disposition"), 'inline; filename="track"')
                self.assertIsNone(resp.getheader("X-Injected"))
            finally:
                conn.close()

    def test_batch_cap_deep_json_urlsplit_and_host_rebinding(self):
        s = load_server({"MCP_AUTH_TOKEN": "t" * 32, "MCP_HOST": "127.0.0.1"})
        # Batch > 32 rejected
        big_batch = [{"jsonrpc": "2.0", "id": i, "method": "ping"} for i in range(33)]
        res, init_ver = s.handle_payload(big_batch, auth={"kind": "static"})
        self.assertIsNone(init_ver)
        self.assertEqual(res["error"]["code"], -32600)

        server = s.ThreadedHTTPServer(("127.0.0.1", 0), s.MCPHandler)
        with serve_local(server) as port:
            # Deeply nested JSON triggering RecursionError -> 400 (never unhandled 500/drop)
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            try:
                with patch.object(s.json, "loads", side_effect=RecursionError("deep")):
                    conn.request("POST", "/mcp", "[[[[[]]]]]", {
                        "Authorization": "Bearer " + "t" * 32,
                        "Content-Type": "application/json",
                    })
                    resp = conn.getresponse()
                    resp.read()
                    self.assertEqual(resp.status, 400)

                # Semicolon path parameter is NOT stripped into /login
                conn.request("GET", "/login;x")
                r_semi = conn.getresponse()
                r_semi.read()
                self.assertIn(r_semi.status, (401, 404))

                # Loopback DNS rebinding Host rejected on /mcp
                conn.request("POST", "/mcp", '{"jsonrpc":"2.0","id":1,"method":"ping"}', {
                    "Host": f"evil.example:{port}",
                    "Authorization": "Bearer " + "t" * 32,
                    "Content-Type": "application/json",
                })
                r_host = conn.getresponse()
                r_host.read()
                self.assertEqual(r_host.status, 403)
            finally:
                conn.close()

    def test_oauth_refresh_rate_limit_and_bounded_used_codes(self):
        import base64
        import hashlib
        from oauth import OAuthError, OAuthProvider
        auth = OAuthProvider(
            public_url="https://music.example.com",
            password="secret-passphrase-1234",
            signing_key=b"s" * 32,
        )
        client = auth.register_client({"redirect_uris": ["https://client.example/cb"]})
        cid = client["client_id"]
        verifier = "v" * 48
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        redirect_url = auth.authorize(
            {
                "client_id": cid, "redirect_uri": "https://client.example/cb",
                "response_type": "code",
                "code_challenge": challenge, "code_challenge_method": "S256",
            },
            password="secret-passphrase-1234",
            confirm_write=False,
            address="198.51.100.1",
        )
        code = redirect_url.split("code=")[1].split("&")[0]
        tokens = auth.exchange_token({
            "grant_type": "authorization_code", "code": code,
            "client_id": cid, "redirect_uri": "https://client.example/cb",
            "code_verifier": verifier,
        })
        rt = tokens["refresh_token"]
        # Rotate 60 times (within limit), 61st must hit 429 rate limit
        for _ in range(60):
            tokens = auth.exchange_token({"grant_type": "refresh_token", "refresh_token": rt, "client_id": cid})
            rt = tokens["refresh_token"]
        with self.assertRaises(OAuthError) as ctx:
            auth.exchange_token({"grant_type": "refresh_token", "refresh_token": rt, "client_id": cid})
        self.assertEqual(ctx.exception.status, 429)


class StateEvalRecommenderAuditTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "state.sqlite")
        self.s = load_server({
            "MCP_MUSIC_DB": self.db_path,
            "MCP_AUTH_TOKEN": "t" * 32,
        })

    def tearDown(self):
        self.tmp.cleanup()

    def test_sqlite_wal_and_experiment_arms_legacy_migration(self):
        # Create a legacy rec_experiment_arms table with single-column arm_id PK.
        conn = sqlite3.connect(self.db_path)
        conn.execute("""
            CREATE TABLE rec_experiment_arms (
                arm_id TEXT PRIMARY KEY,
                owner TEXT NOT NULL,
                request_id TEXT,
                batch_id TEXT,
                arm_type TEXT NOT NULL,
                source_agent TEXT,
                candidate_pool_ids_json TEXT,
                final_song_ids_json TEXT,
                rejected_json TEXT,
                rationale_json TEXT,
                created_at REAL NOT NULL
            )
        """)
        conn.execute(
            "INSERT INTO rec_experiment_arms VALUES ('arm1', '100', 'r1', 'b1', 'mcp_raw', 'a', '[]', '[1]', '[]', '{}', 1000.0)"
        )
        conn.commit()
        conn.close()

        state = self.s.MusicState(self.db_path)
        state.record_experiment_arm("200", arm_id="arm1", arm_type="llm_curated", final_song_ids=[2], now=1001.0)
        with state.connect(create=False) as c:
            mode = c.execute("PRAGMA journal_mode").fetchone()[0]
            self.assertEqual(mode.lower(), "wal")
            pks = [r["name"] for r in c.execute("PRAGMA table_info(rec_experiment_arms)") if r["pk"]]
            self.assertEqual(pks, ["owner", "arm_id"])
        self.assertEqual(len(state.list_experiment_arms("100")), 1)
        self.assertEqual(len(state.list_experiment_arms("200")), 1)

    def test_local_repeat_requires_60s_plays_and_explicit_rating_protected_from_short_skip(self):
        state = self.s.MusicState(self.db_path)
        now = 2000000.0
        state.record_impressions("1", [{"id": 10, "artists": ["A"]}, {"id": 20, "artists": ["B"]}], now=now - 500)
        # 3 consecutive 5-second skips on song 10 must NOT count as local_repeat conversion!
        for offset in (400, 350, 300):
            state.record_play("1", f"k{offset}", 10, now - offset, 5.0)
        # Explicit positive rating on song 20 + a subsequent 5s short play must NOT emit implicit short_skip!
        state.record_feedback("1", "love", song_id=20, artists=["B"], now=now - 450)
        state.record_play("1", "short20", 20, now - 100, 5.0)
        upd = state.reconcile_implicit_conversions("1", set(), now=now)
        self.assertNotIn(10, upd["converted_songs"])
        self.assertIn(10, upd["skipped_songs"])
        self.assertNotIn(20, upd["skipped_songs"])

    def test_single_song_unblock_preserves_artist_block_and_correct_feedback_syncs_blocks(self):
        state = self.s.MusicState(self.db_path)
        self.s._lookup_uid = lambda: "1"
        self.s.get_uid = lambda: "1"
        self.s._song_details = lambda ids: [{"id": 501, "name": "S", "ar": [{"name": "ArtistX"}], "al": {"name": "A"}}]
        self.s.MUSIC_METADATA.get_many = lambda core, ids: {}

        # Block ArtistX AND block song 501 separately.
        self.s.record_recommendation_feedback({"action": "block_artist", "artist": "ArtistX"})
        self.s.record_recommendation_feedback({"action": "block_song", "song_id": 501})
        # Unblock ONLY song 501 (no artist param supplied) -> ArtistX must REMAIN blocked!
        self.s.record_recommendation_feedback({"action": "unblock", "song_id": 501})
        mem = state.recommendation_memory("1")
        self.assertNotIn(501, mem["blocked_songs"])
        self.assertIn("artistx", mem["blocked_artists"])

        # correct_feedback deleting a block_song removes it from rec_blocks; keeping action=None preserves weight.
        rec = state.record_feedback("1", "block_song", song_id=502, note="old")
        self.assertIn(502, state.recommendation_memory("1")["blocked_songs"])
        state.correct_feedback("1", rec["feedback_id"], note="updated note")
        with state.connect(create=False) as c:
            w = c.execute("SELECT weight FROM rec_feedback WHERE id = ?", (rec["feedback_id"],)).fetchone()[0]
        self.assertEqual(w, -2.5)
        state.correct_feedback("1", rec["feedback_id"], delete=True)
        self.assertNotIn(502, state.recommendation_memory("1")["blocked_songs"])

    def test_read_scope_and_dry_run_do_not_mutate_sqlite_and_invalid_params_block_inline_feedback(self):
        self.s._lookup_uid = lambda: "1"
        self.s.get_uid = lambda: "1"
        self.s.netease_weapi = lambda path, payload=None: {"code": 200, "weekData": [], "allData": [], "playlist": []}
        self.s.netease_request = lambda path, data=None, method="POST": (
            {"code": 200, "data": {"dailySongs": [{"id": 901, "name": "Track", "ar": [{"name": "A"}], "al": {"name": "Al"}}]}}
            if "recommend/songs" in path else {"code": 200, "ids": [], "songs": []}
        )
        self.s.read_call = lambda *a, **kw: {"code": 200, "data": {"list": []}}
        self.s.MUSIC_METADATA.get_many = lambda core, ids: {}

        # 1. Invalid parameter (tempo='warp') MUST NOT commit inline feedback!
        bad = self.s.recommend_music({
            "limit": 3,
            "tempo": "warp",
            "feedback": [{"song_id": 901, "rating": 5}],
        })
        self.assertIn("error", bad)
        self.assertFalse(os.path.exists(self.db_path))

        # 2. netease.read OAuth token calling recommend_music or run_music_workflow writes ZERO rows to SQLite!
        read_auth = {"kind": "oauth", "scopes": ["netease.read"]}
        res_rec = self.s.call_tool("recommend_music", {"limit": 3, "wildcard_slots": 0}, auth=read_auth)
        self.assertFalse(res_rec.get("isError", False))
        res_wf = self.s.call_tool("run_music_workflow", {"workflow": "discover", "options": {"limit": 3, "wildcard_slots": 0}}, auth=read_auth)
        self.assertFalse(res_wf.get("isError", False))
        self.assertFalse(os.path.exists(self.db_path))

        # 3. track_impressions=False skips reconcile_implicit_conversions too!
        state = self.s.MUSIC_STATE
        now = time.time()
        state.record_impressions("1", [{"id": 777, "artists": ["A"]}], now=now - 1000)
        state.record_play("1", "skip777", 777, now - 100, 4.0)
        dry = self.s.recommend_music({"limit": 3, "wildcard_slots": 0, "track_impressions": False})
        self.assertEqual(dry["impressions_recorded"], 0)
        self.assertEqual(dry["learned_preferences"]["implicit_updates"]["skipped_songs"], [])

    def test_music_eval_latest_wins_bounds_and_empty_schema(self):
        from music_eval import _empty_offline_report, evaluate_offline_history
        state = self.s.MusicState(self.db_path)
        now = 3000000.0
        empty_report = _empty_offline_report()
        state.record_recommendation_batch(
            "1", request_id="r1", batch_id="b1", algorithm_version="v4", mode="balanced",
            constraints={}, strategy_variant="mcp_raw",
            selected_events=[
                {"impression_id": "i1", "song_id": 100, "rank_pos": 1, "stage": "delivered"},
                {"impression_id": "i2", "song_id": 101, "rank_pos": 2, "stage": "delivered"},
            ],
            pool_events=[], now=now - 200,
        )
        # First dislike 100, then revise to save 100 -> latest wins (positive only, not both!)
        state.record_feedback("1", "dislike", song_id=100, request_id="r1", impression_id="i1", now=now - 150)
        state.record_feedback("1", "save", song_id=100, request_id="r1", impression_id="i1", now=now - 100)
        # Extra save on an undelivered song 999 must not push save_rate > 1.0
        state.record_feedback("1", "save", song_id=999, now=now - 90)
        report = evaluate_offline_history(state, "1", now=now)
        self.assertEqual(set(empty_report.keys()), set(report.keys()))
        self.assertEqual(set(empty_report["metrics"].keys()), set(report["metrics"].keys()))
        self.assertIsInstance(empty_report["evaluated_at"], int)
        self.assertLessEqual(report["metrics"]["save_rate"], 1.0)
        self.assertLessEqual(report["metrics"]["ndcg_at_10"], 1.0)
        self.assertLessEqual(report["metrics"]["recall_at_k"], 1.0)

    def test_metadata_clone_evidence_boundaries_sessions_and_scheduler_resilience(self):
        from music_automation import MusicScheduler
        from music_evidence import analyze_listening_sessions, extract_music_features
        from music_metadata import SongMetadata

        # Metadata cache returns isolated copies
        mm = SongMetadata()
        mm.cache[42] = (time.monotonic() + 3600, {"styles": ["Pop"], "tags": ["治愈"], "language": "英语", "bpm": 100})
        copy1 = mm._get(None, 42, "", "")
        copy1["styles"].append("MUTATED")
        self.assertEqual(mm._get(None, 42, "", "")["styles"], ["Pop"])

        # Word boundaries prevent substring false positives ("Lighthouse", "Ambassador", "Conundrum")
        feats = extract_music_features(
            {"styles": [], "tags": [], "language": "英语", "bpm": None},
            {"name": "Lighthouse Ambassador Conundrum"},
        )
        self.assertIsNone(feats["acousticness"])
        self.assertIsNone(feats["instrumentation"])

        # Same-source short skip + long replay within 90s must NOT be collapsed; session_id stays stable
        ev1 = {"song_id": 1, "title": "A", "artists": ["X"], "event_timestamp": 1000.0,
               "actual_play_duration_sec": 10.0, "source": "mcp_host_measured"}
        ev2 = {"song_id": 1, "title": "A", "artists": ["X"], "event_timestamp": 1030.0,
               "actual_play_duration_sec": 180.0, "source": "mcp_host_measured"}
        ev3 = {"song_id": 2, "title": "B", "artists": ["Y"], "event_timestamp": 1250.0,
               "actual_play_duration_sec": 190.0, "source": "mcp_host_measured"}
        s2 = analyze_listening_sessions([ev1, ev2], {}, owner="1")
        self.assertEqual(s2[0]["track_count"], 2)
        s3 = analyze_listening_sessions([ev1, ev2, ev3], {}, owner="1")
        self.assertEqual(s2[0]["session_id"], s3[0]["session_id"])

        # Scheduler worker survives unexpected RuntimeError
        ran = threading.Event()
        calls = [0]
        sched = MusicScheduler(self.s.MusicState(self.db_path), lambda: (1, 0), lambda *a: {})
        orig_wait = sched.closed.wait
        sched.closed.wait = lambda timeout=None: orig_wait(0.01)
        def flaky_tick():
            calls[0] += 1
            if calls[0] == 1:
                raise RuntimeError("boom")
            ran.set()
            return None
        sched.tick = flaky_tick
        sched.start()
        try:
            self.assertTrue(ran.wait(2.0), "Scheduler thread died on RuntimeError")
        finally:
            sched.close()


class TogetherSketchAndAnnotationsAuditTest(unittest.TestCase):
    def test_together_playback_spoofing_sidecar_env_waiter_race_store_and_relay(self):
        from together.realtime import NimSidecar, _sidecar_env, decode_playback
        from together.relay import RelayBridge
        from together.store import Store

        # Plain chat (msg_type_ == 0) carrying fake event_type 20000 MUST NOT decode as playback!
        spoof = {
            "msg_type_": 0,
            "msg_body_": json.dumps({"event_type": 20000, "commandType": "GOTO", "targetSongId": 999, "serverSeq": 999999}),
            "from_id_": "attacker",
        }
        self.assertIsNone(decode_playback(spoof))

        # Sidecar env strips credentials
        with patch.dict(os.environ, {
            "NETEASE_COOKIE": "secret", "MCP_AUTH_TOKEN": "tok",
            "TOGETHER_COOKIE": "tc", "COMPANION_RELAY_SECRET": "rs",
            "PATH": os.environ.get("PATH", ""),
        }, clear=True):
            env = _sidecar_env()
            for key in ("NETEASE_COOKIE", "MCP_AUTH_TOKEN", "TOGETHER_COOKIE", "COMPANION_RELAY_SECRET"):
                self.assertNotIn(key, env)

        # Store enforces 0o600 file perms and inbox_relay_id index
        with tempfile.TemporaryDirectory() as td:
            db = os.path.join(td, "sub", "bridge.sqlite")
            st = Store(db)
            try:
                mode = stat.S_IMODE(os.stat(db).st_mode)
                self.assertEqual(mode, 0o600)
                idx = [r[1] for r in st.conn.execute("PRAGMA index_list(inbox)").fetchall()]
                self.assertIn("inbox_relay_id", idx)
            finally:
                st.close()

        # RelayBridge drops permanently rejected HTTP 400 event and continues forwarding valid events
        st = Store(":memory:")
        st.put("relay_cursor", 0)
        st.add_event("bad-ev", {"text": "bad", "attachments": [], "route": {"channel": "netease", "account": "1", "peer": "r"}})
        st.add_event("good-ev", {"text": "good", "attachments": [], "route": {"channel": "netease", "account": "1", "peer": "r"}})
        sent = []
        class FakeClient:
            def ready(self): return True
            def call(self, path, body=None):
                if path == "/app/send":
                    if body["client_message_id"] == "bad-ev":
                        raise urllib.error.HTTPError("https://relay.example/app/send", 400, "Bad Request", {}, None)
                    sent.append(body["client_message_id"])
                    return {"id": 42}
                return {"messages": []}
        class DummyWorker:
            room_id = "r"
        bridge = RelayBridge(FakeClient(), st, DummyWorker())
        bridge.cycle()
        self.assertEqual(sent, ["good-ev"])
        self.assertEqual(st.pending_events(), [])
        st.close()

        # NimSidecar._read handles EOF cleanly and wakes pending waiters
        events = []
        sidecar = NimSidecar(events.append)
        class FakeProc:
            stdout = io.StringIO('{"ev":"sent","rid":"missing_rid","code":200}\n')
            def poll(self): return 0
            def wait(self, timeout=None): return 0
        fake_proc = FakeProc()
        sidecar.proc = fake_proc
        w_ev = threading.Event()
        waiter = [w_ev, None]
        sidecar.waiters["inflight"] = waiter
        sidecar._read(fake_proc)
        self.assertTrue(w_ev.is_set())
        self.assertEqual(waiter[1]["ev"], "error")

    def test_sketch_does_not_spawn_helper_when_audio_url_missing(self):
        import sketch
        core = load_server()
        core.netease_weapi = lambda path, data: {"code": 200, "data": [{"url": None}]}
        original = dict(sketch.STATE)
        spawned = []
        orig_thread = threading.Thread
        def spy_thread(*a, **kw):
            spawned.append(True)
            return orig_thread(*a, **kw)
        try:
            sketch.STATE.update(core=core, np=None, miniaudio=object())
            with patch.object(sketch.threading, "Thread", side_effect=spy_thread):
                res = sketch.song_sketch({"song_id": 12345})
        finally:
            sketch.STATE.clear()
            sketch.STATE.update(original)
        self.assertIn("error", res)
        self.assertEqual(spawned, [])

    def test_all_tools_have_annotations_and_version_bumped(self):
        import sketch
        import together
        s = load_server()
        self.assertEqual(s.VERSION, "5.3.0")
        self.assertFalse(hasattr(s, "_related_album_songs"))
        self.assertEqual(len(s.TOOLS), 83)
        for tool in (*s.TOOLS, *together.TOOLS, sketch.TOOL):
            ann = tool.get("annotations")
            self.assertIsInstance(ann, dict, f"Missing annotations on {tool['name']}")
            self.assertIsInstance(ann.get("readOnlyHint"), bool, f"Missing readOnlyHint on {tool['name']}")
            self.assertIsInstance(ann.get("destructiveHint"), bool, f"Missing destructiveHint on {tool['name']}")


if __name__ == "__main__":
    unittest.main()
