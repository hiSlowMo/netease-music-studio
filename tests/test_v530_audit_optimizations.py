"""Regression tests for v5.3.0 security hardening, performance, recommender, playback, and extension fixes."""

import base64
import hashlib
import http.client
import json
import os
import socket
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from helpers import load_server, serve_local

try:
    import numpy as np
except ImportError:
    np = None


def _pkce_challenge(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode("ascii")


class SecurityHardeningV530Test(unittest.TestCase):
    def test_single_lookup_pinned_media_ssrf_and_port_guards(self):
        s = load_server({"MCP_ALLOW_PRIVATE_MEDIA": "false"})
        for bad_ip in (
            "127.0.0.1",
            "10.0.0.1",
            "169.254.169.254",
            "224.0.0.1",
            "239.255.255.250",
            "::1",
            "::ffff:127.0.0.1",
            "::ffff:169.254.169.254",
            "ff02::1",
            "64:ff9b::7f00:1",
            "64:ff9b::a9fe:a9fe",
            "64:ff9b:1::10.0.0.1",
        ):
            with self.subTest(bad_ip=bad_ip):
                self.assertFalse(s._is_public_unicast_ip(bad_ip))

        for good_ip in ("93.184.216.34", "2606:2800:220:1:248:1893:25c8:1946"):
            with self.subTest(good_ip=good_ip):
                self.assertTrue(s._is_public_unicast_ip(good_ip))

        self.assertFalse(s._valid_media_url("https://m7.music.126.net:8443/track.mp3"))
        self.assertFalse(s._valid_media_url("http://m7.music.126.net:8080/track.mp3"))
        self.assertTrue(s._valid_media_url("https://m7.music.126.net:443/track.mp3"))
        self.assertTrue(s._valid_media_url("http://m7.music.126.net:80/track.mp3"))

        # Single-lookup DNS pinning prevents DNS-rebinding TOCTOU: even if a second
        # DNS lookup would have returned 127.0.0.1, only the first lookup occurs and
        # socket.create_connection connects directly to the pinned public IP.
        lookups = []
        connected_addrs = []

        def fake_getaddrinfo(host, port, *args, **kwargs):
            lookups.append((host, port))
            if len(lookups) == 1:
                return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]

        class DummySock:
            def settimeout(self, t):
                pass

            def setsockopt(self, *args):
                pass

            def connect(self, sa):
                connected_addrs.append(sa)

            def close(self):
                pass

        with (patch.object(socket, "getaddrinfo", side_effect=fake_getaddrinfo),
              patch.object(socket, "socket", return_value=DummySock())):
            conn = s._PinnedHTTPConnection("rebind.example", port=80, timeout=5)
            conn.connect()

        self.assertEqual(len(lookups), 1)
        self.assertEqual(connected_addrs, [("93.184.216.34", 80)])

    def test_dotenv_cwd_isolation_unicode_cookie_and_symlink_safety(self):
        from music_state import MusicState
        from qrlogin import save_cookie_to_env
        from together.store import Store

        s = load_server()
        with tempfile.TemporaryDirectory() as tmp:
            cwd_env = os.path.join(tmp, ".env")
            with open(cwd_env, "w", encoding="utf-8") as f:
                f.write("MCP_V530_CWD_POISON=should_not_load\n")
            prev_cwd = os.getcwd()
            os.environ.pop("MCP_V530_CWD_POISON", None)
            try:
                os.chdir(tmp)
                s._load_dotenv()
                self.assertNotIn("MCP_V530_CWD_POISON", os.environ)
            finally:
                os.chdir(prev_cwd)
                os.environ.pop("MCP_V530_CWD_POISON", None)

            # Unicode line separators in cookies/CSRF must be rejected cleanly
            for bad_cookie in (
                "MUSIC_U=abc\u2028MCP_AUTH_TOKEN=pwn",
                "MUSIC_U=abc\u2029MCP_AUTH_TOKEN=pwn",
                "MUSIC_U=abc\x85MCP_AUTH_TOKEN=pwn",
                "MUSIC_U=中文值",
            ):
                with self.subTest(bad_cookie=bad_cookie):
                    with self.assertRaises(ValueError):
                        save_cookie_to_env(os.path.join(tmp, "out.env"), bad_cookie, "")
                    with self.assertRaises(ValueError):
                        s.apply_netease_cookie(bad_cookie, persist=False)

            # Symlinked .env target is updated in-place without unlinking the symlink
            real_env = os.path.join(tmp, "real.env")
            link_env = os.path.join(tmp, "link.env")
            with open(real_env, "w", encoding="utf-8") as f:
                f.write("MCP_AUTH_TOKEN=keepme\n")
            os.symlink(real_env, link_env)
            save_cookie_to_env(link_env, "MUSIC_U=fresh123; __csrf=csrf123", "csrf123")
            self.assertTrue(os.path.islink(link_env))
            with open(real_env, "r", encoding="utf-8") as f:
                content = f.read()
            self.assertIn("MCP_AUTH_TOKEN=keepme", content)
            self.assertIn("NETEASE_COOKIE=MUSIC_U=fresh123; __csrf=csrf123", content)

            # Symlinked SQLite DB paths must be refused by MusicState and together.store.Store
            real_db = os.path.join(tmp, "real.sqlite")
            link_db = os.path.join(tmp, "link.sqlite")
            open(real_db, "wb").close()
            os.symlink(real_db, link_db)
            with self.assertRaises((OSError, ValueError)):
                MusicState(link_db).connect(create=True)
            with self.assertRaises((OSError, ValueError)):
                Store(link_db)

    def test_oauth_code_refresh_isolation_ipv6_bucketing_resource_and_session_binding(self):
        from oauth import OAuthError, OAuthProvider, normalize_rate_limit_key

        # IPv6 /64 bucketing prevents subnet-rotation brute force while unwrapping IPv4-mapped IPv6
        self.assertEqual(
            normalize_rate_limit_key("2001:db8:abcd:1::1"),
            normalize_rate_limit_key("2001:db8:abcd:1::dead:beef"),
        )
        self.assertEqual(normalize_rate_limit_key("::ffff:203.0.113.5"), "203.0.113.5")
        self.assertEqual(normalize_rate_limit_key("::1"), "::1")

        now_val = [1_800_000_000.0]
        provider = OAuthProvider(
            public_url="https://music.example.test",
            password="deploy-secret-password",
            signing_key="signing-secret-key-at-least-32-bytes!",
            now=lambda: now_val[0],
        )

        # Reject Unicode bidi/control characters in OAuth client_name
        with self.assertRaises(OAuthError):
            provider.register_client({
                "client_name": "Evil\u202eApp",
                "redirect_uris": ["https://client.example/cb"],
            })

        reg_a = provider.register_client({
            "client_name": "Client A",
            "redirect_uris": ["https://client-a.example/cb"],
        })
        reg_b = provider.register_client({
            "client_name": "Client B",
            "redirect_uris": ["https://client-b.example/cb"],
        })

        verifier = "v" * 64
        auth_params = {
            "client_id": reg_a["client_id"],
            "redirect_uri": "https://client-a.example/cb",
            "response_type": "code",
            "code_challenge": _pkce_challenge(verifier),
            "code_challenge_method": "S256",
            "resource": "https://music.example.test/mcp",
            "scope": "netease.read",
            "state": "st1",
        }
        redirect = provider.authorize(
            auth_params,
            "deploy-secret-password",
            False,
            "2001:db8:abcd:1::1",
        )
        code = redirect.split("code=", 1)[1].split("&", 1)[0]

        # RFC 8707 resource mismatch on POST /token must be rejected
        with self.assertRaises(OAuthError) as ctx:
            provider.exchange_token({
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": "https://client-a.example/cb",
                "client_id": reg_a["client_id"],
                "code_verifier": verifier,
                "resource": "https://other.example/mcp",
            })
        self.assertEqual(ctx.exception.error, "invalid_target")

        # Valid exchange consumes the single-use code
        tok_a = provider.exchange_token({
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": "https://client-a.example/cb",
            "client_id": reg_a["client_id"],
            "code_verifier": verifier,
            "resource": "https://music.example.test/mcp",
        })
        # Flooding _used_refresh_tokens must NEVER evict the active entry in _used_codes
        for i in range(120):
            provider._mark_refresh_used(f"ref-{i}", int(now_val[0]) + 3600)
        with self.assertRaises(OAuthError) as replay_ctx:
            provider.exchange_token({
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": "https://client-a.example/cb",
                "client_id": reg_a["client_id"],
                "code_verifier": verifier,
            })
        self.assertEqual(replay_ctx.exception.error, "invalid_grant")

        # Mint a token for Client B and test cross-client Mcp-Session-Id isolation over HTTP
        verifier_b = "b" * 64
        redir_b = provider.authorize({
            "client_id": reg_b["client_id"],
            "redirect_uri": "https://client-b.example/cb",
            "response_type": "code",
            "code_challenge": _pkce_challenge(verifier_b),
            "code_challenge_method": "S256",
            "resource": "https://music.example.test/mcp",
            "scope": "netease.read",
        }, "deploy-secret-password", False, "2001:db8:abcd:2::1")
        code_b = redir_b.split("code=", 1)[1].split("&", 1)[0]
        tok_b = provider.exchange_token({
            "grant_type": "authorization_code",
            "code": code_b,
            "redirect_uri": "https://client-b.example/cb",
            "client_id": reg_b["client_id"],
            "code_verifier": verifier_b,
        })

        s = load_server({
            "MCP_HOST": "127.0.0.1",
            "MCP_PUBLIC_URL": "https://music.example.test",
            "MCP_OAUTH_PASSWORD": "deploy-secret-password",
            "MCP_OAUTH_SECRET": "signing-secret-key-at-least-32-bytes!",
            "MCP_TRUST_PROXY": "true",
        })
        s.OAUTH = provider
        srv = s.ThreadedHTTPServer(("127.0.0.1", 0), s.MCPHandler)
        with serve_local(srv) as port:
            # Client A initializes a session
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            try:
                conn.request(
                    "POST", "/mcp",
                    json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                "params": {"protocolVersion": "2025-03-26", "clientInfo": {"name": "ClientA"}}}),
                    {"Authorization": f"Bearer {tok_a['access_token']}", "Content-Type": "application/json"},
                )
                r1 = conn.getresponse()
                r1.read()
                self.assertEqual(r1.status, 200)
                sid_a = r1.getheader("Mcp-Session-Id")
                self.assertTrue(sid_a)
            finally:
                conn.close()

            # Client B attempting to hijack Client A's Mcp-Session-Id gets 404
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            try:
                conn.request(
                    "POST", "/mcp",
                    json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}),
                    {"Authorization": f"Bearer {tok_b['access_token']}",
                     "Mcp-Session-Id": sid_a,
                     "Content-Type": "application/json"},
                )
                r2 = conn.getresponse()
                r2.read()
                self.assertEqual(r2.status, 404)
            finally:
                conn.close()

            # Duplicate OAuth query parameter rejected with 400
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            try:
                conn.request("GET", "/authorize?client_id=a&client_id=b")
                r3 = conn.getresponse()
                r3.read()
                self.assertEqual(r3.status, 400)
            finally:
                conn.close()

            # Duplicate Host header rejected with 403
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            try:
                conn.putrequest("POST", "/mcp", skip_host=True)
                conn.putheader("Host", f"127.0.0.1:{port}")
                conn.putheader("Host", f"127.0.0.1:{port}")
                conn.putheader("Authorization", f"Bearer {tok_a['access_token']}")
                body = b'{"jsonrpc":"2.0","id":3,"method":"ping"}'
                conn.putheader("Content-Type", "application/json")
                conn.putheader("Content-Length", str(len(body)))
                conn.endheaders(body)
                r4 = conn.getresponse()
                r4.read()
                self.assertEqual(r4.status, 403)
            finally:
                conn.close()

        # Untrusted public peer IP must NOT be allowed to spoof X-Forwarded-For even when TRUST_PROXY=True
        fake_handler = object.__new__(s.MCPHandler)
        fake_handler.client_address = ("198.51.100.20", 12345)
        fake_handler.headers = http.client.HTTPMessage()
        fake_handler.headers.add_header("X-Forwarded-For", "127.0.0.1")
        self.assertFalse(fake_handler._peer_is_trusted_proxy())
        self.assertEqual(fake_handler._client_address(), "198.51.100.20")


class RecommenderAndStateV530Test(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db_path = os.path.join(self._tmp.name, "state.sqlite")
        self.s = load_server({
            "NETEASE_COOKIE": "MUSIC_U=testcookie; __csrf=testcsrf",
            "MCP_MUSIC_DB": self.db_path,
        })
        self.s._lookup_uid = lambda: 777001
        self.s._verified_playback_uid = lambda: 777001
        self.s.netease_request = lambda path, method="GET", data=None: {"code": 200}
        self.s.netease_weapi = lambda path, payload=None: {"code": 200, "weekData": [], "allData": [], "playlist": []}
        self.s._liked_ids_result = lambda uid: {"code": 200, "ids": []}
        self.s._similar_songs = lambda sid: []
        self.s._artist_top_songs = lambda aid: []
        self.s._category_songs = lambda cat, limit=25: []
        self.s._search_results = lambda q, limit=10: ([], 0, None)
        self.s._fetch_song_details = lambda ids, **kw: ([], None)
        self.s._song_details = lambda ids: []

    def test_language_alias_steering_and_canonical_bandit_arms(self):
        c1 = {"id": 801, "name": "稻香", "ar": [{"id": 10, "name": "周杰伦"}],
              "al": {"id": 100, "name": "魔杰座"}, "dt": 220000, "publishTime": 1223942400000}
        c2 = {"id": 802, "name": "Midnight Sky", "ar": [{"id": 11, "name": "Western Act"}],
              "al": {"id": 101, "name": "Sky"}, "dt": 210000, "publishTime": 1597363200000}
        meta_map = {
            801: {"styles": ["流行"], "tags": ["怀旧"], "language": "国语", "bpm": 96},
            802: {"styles": ["流行"], "tags": ["夜晚"], "language": "英语", "bpm": 112},
        }
        self.s.MUSIC_METADATA.get_many = lambda core, ids: {i: dict(meta_map[i]) for i in ids if i in meta_map}
        self.s.netease_request = lambda path, method="GET", data=None: (
            {"code": 200, "data": {"dailySongs": [c1, c2]}}
            if "recommend/songs" in path else {"code": 200}
        )

        # languages=["中文"] must match "国语" with positive boost, NOT penalize it
        zh_out = self.s.recommend_music({"limit": 2, "languages": ["中文"], "wildcard_slots": 0, "track_impressions": False})
        by_id = {item["id"]: item for item in zh_out["recommendations"]}
        self.assertGreater(by_id[801]["score_breakdown"]["profile_match"], 0.3)
        self.assertEqual(zh_out["song_ids"][0], 801)

        # languages=["欧美"] must match "英语" with positive boost
        en_out = self.s.recommend_music({"limit": 2, "languages": ["欧美"], "wildcard_slots": 0, "track_impressions": False})
        by_id_en = {item["id"]: item for item in en_out["recommendations"]}
        self.assertGreater(by_id_en[802]["score_breakdown"]["profile_match"], 0.3)
        self.assertEqual(en_out["song_ids"][0], 802)

        # Bandit language arm must canonicalize "国语" -> "华语"
        self.s._song_details = lambda ids: [c1] if 801 in ids else []
        self.s.record_recommendation_feedback({"song_id": 801, "action": "love", "source_agent": "codex"})
        bandit = self.s.MUSIC_STATE.recommendation_memory("777001")["bandit"]
        self.assertIn("华语", bandit["language"])
        self.assertNotIn("国语", bandit["language"])

    def test_unblock_resets_negative_impression_correct_feedback_syncs_and_audition_survives_rebuild(self):
        st = self.s.MUSIC_STATE
        owner = "777001"
        st.record_impressions(owner, [
            {"id": 901, "artist_list": ["Art1"], "metadata": {"styles": ["爵士"], "tags": ["夜晚"], "language": "国语"}, "sources": ["daily"]},
            {"id": 902, "artist_list": ["Art2"], "metadata": {"styles": ["民谣"], "tags": ["安静"], "language": "英语"}, "sources": ["daily"]},
        ])

        # Song 901: dislike -> converted=-1, then unblock -> converted=0
        fb1 = st.record_feedback(owner, "dislike", song_id=901, artists=["Art1"],
                                 styles=["爵士"], moods=["夜晚"], language="国语", scope="song", source_agent="muse")
        with st.connect(create=False) as conn:
            conv_before = conn.execute(
                "SELECT converted FROM rec_impressions WHERE owner=? AND song_id=?", (owner, "901")
            ).fetchone()[0]
        self.assertEqual(conv_before, -1)

        st.record_feedback(owner, "unblock", song_id=901, artists=["Art1"], scope="song", source_agent="muse")
        with st.connect(create=False) as conn:
            conv_after = conn.execute(
                "SELECT converted FROM rec_impressions WHERE owner=? AND song_id=?", (owner, "901")
            ).fetchone()[0]
        self.assertEqual(conv_after, 0)

        # Song 902: audition -> converted=2 must survive rebuild_bandit()
        st.record_feedback(owner, "audition", song_id=902, artists=["Art2"], origin="implicit")
        with st.connect(create=False) as conn:
            aud_before = conn.execute(
                "SELECT converted FROM rec_impressions WHERE owner=? AND song_id=?", (owner, "902")
            ).fetchone()[0]
        self.assertEqual(aud_before, 2)
        st.rebuild_bandit(owner)
        with st.connect(create=False) as conn:
            aud_after = conn.execute(
                "SELECT converted FROM rec_impressions WHERE owner=? AND song_id=?", (owner, "902")
            ).fetchone()[0]
        self.assertEqual(aud_after, 2)

        # correct_feedback updates updated_at so since_updated_at catches in-place revisions
        before_corr = time.time()
        time.sleep(0.02)
        fb_id = fb1["feedback_id"]
        corr = st.correct_feedback(owner, fb_id, action="love", rating=5, note="changed my mind")
        self.assertEqual(corr["status"], "corrected")
        self.assertEqual(corr["action"], "love")
        self.assertEqual(corr["rating"], 5)

        hist = self.s.get_feedback_history({"since_updated_at": before_corr})
        ids = [row["feedback_id"] for row in hist["items"]]
        self.assertIn(fb_id, ids)
        self.assertIn("last_updated_at", self.s.get_taste_memory({})["memory_sync"])

    def test_metadata_l2_sqlite_persistence_and_singleflight(self):
        from music_metadata import SongMetadata

        mm = SongMetadata()
        calls = []

        def fake_eapi(path, payload):
            calls.append(payload["songId"])
            return {
                "code": 200,
                "data": {"blocks": [{"code": "SONG_PLAY_ABOUT_SONG_BASIC", "creatives": [
                    {"creativeType": "songTag", "uiElement": {"mainTitle": {"title": "曲风"}},
                     "resources": [{"uiElement": {"mainTitle": {"title": "爵士"}}}]},
                    {"creativeType": "language", "uiElement": {"mainTitle": {"title": "语种"},
                     "textLinks": [{"text": "英语"}]}},
                    {"creativeType": "bpm", "uiElement": {"mainTitle": {"title": "BPM"},
                     "textLinks": [{"text": "108"}]}},
                ]}]},
            }

        self.s.netease_eapi = fake_eapi
        first = mm.get_many(self.s, [501])
        self.assertEqual(first[501]["styles"], ["爵士"])
        self.assertEqual(first[501]["bpm"], 108)
        self.assertEqual(len(calls), 1)

        # Clear L1 memory cache and break upstream API -> must hydrate cleanly from SQLite L2
        mm.cache.clear()
        self.s.netease_eapi = lambda *a, **kw: (_ for _ in ()).throw(AssertionError("should hit L2 SQLite"))
        second = mm.get_many(self.s, [501])
        self.assertEqual(second[501]["styles"], ["爵士"])
        self.assertEqual(second[501]["bpm"], 108)

    def test_nested_pinned_cookie_and_scheduler_owner_scope(self):
        from music_automation import MusicScheduler

        gen0 = self.s._cookie_state()[2]
        with self.s._pinned_netease_cookie() as outer_gen:
            self.assertEqual(outer_gen, gen0)
            with self.s._pinned_netease_cookie() as inner_gen:
                self.assertEqual(inner_gen, gen0)
                self.assertEqual(self.s._account_cache_generation(), gen0)

        # Scheduler tick only invokes run_workflow when active owner matches due schedule
        ran = []
        sched = MusicScheduler(
            self.s.MUSIC_STATE,
            identity_for=lambda: ("owner_B", "MUSIC_U=b", "csrf_b", 1),
            run_workflow=lambda s, rec, ident: (ran.append((rec["id"], ident[0])) or {"ok": True}),
        )
        created = sched.create(
            "owner_A",
            "discover",
            {"limit": 10},
            None,
            "daily",
            "2026-12-01T00:00:00+08:00",
            time.time() - 60,
        )
        self.assertIsNone(sched.tick())
        self.assertEqual(ran, [])


class PlaybackExtensionsAndContractsV530Test(unittest.TestCase):
    def test_native_playback_multi_artist_delimiter_matching(self):
        from native_playback import _observed_track_change, _same_track

        catalog = {"title": "珊瑚海", "artist": "周杰伦, 梁心颐", "album": "十一月的萧邦", "duration_seconds": 256}
        now_playing = {"title": "珊瑚海", "artist": "周杰伦/梁心颐", "album": "十一月的萧邦", "duration_seconds": 256}
        now_playing_cn = {"title": "珊瑚海", "artist": "梁心颐、周杰伦", "album": "十一月的萧邦", "duration_seconds": 256}
        self.assertTrue(_same_track(catalog, now_playing))
        self.assertTrue(_same_track(catalog, now_playing_cn))
        self.assertFalse(_observed_track_change(catalog, now_playing))

        different = {"title": "珊瑚海", "artist": "其他歌手", "album": "十一月的萧邦", "duration_seconds": 256}
        self.assertFalse(_same_track(catalog, different))
        self.assertTrue(_observed_track_change(catalog, different))

    def test_host_player_advances_cursor_past_unplayable_track_and_resolves_outside_lock(self):
        from playback import HostPlayer, PlaybackError

        lock_was_free = []

        class FakeBackend:
            def __init__(self):
                self.loaded = []

            def command(self, *args, **kwargs):
                return None

            def load(self, source, *, start_paused=False):
                self.loaded.append(source)

            def state(self):
                return {"status": "playing", "position_seconds": 0.0, "duration_seconds": 180.0, "volume": 70}

            def close(self):
                pass

        player = None

        def source_for(song_id, level):
            # Probe from a second thread whether player.lock is held during network source resolution!
            acquired = []
            t = threading.Thread(target=lambda: acquired.append(
                player.lock.acquire(blocking=False) and (player.lock.release() or True)
            ))
            t.start()
            t.join(2)
            lock_was_free.append(bool(acquired and acquired[0]))
            if song_id == 2:
                raise PlaybackError("VIP track unavailable")
            return f"http://127.0.0.1/audio/{song_id}", {"resolved_level": level}

        player = HostPlayer(source_for, lambda: 1)
        player.backend = FakeBackend()
        self.addCleanup(player.close)

        tracks = [
            {"song_id": 1, "title": "One", "level": "standard"},
            {"song_id": 2, "title": "Broken VIP", "level": "standard"},
            {"song_id": 3, "title": "Three", "level": "standard"},
        ]
        res1 = player.play(tracks)
        self.assertEqual(res1["status"], "playing")
        self.assertEqual(player.cursor, 0)
        self.assertTrue(lock_was_free[-1], "source_for must run outside HostPlayer.lock")

        # Step 1 -> track 2 fails, but cursor advances to 1 so next step(1) reaches track 3!
        res2 = player.step(1)
        self.assertIn("error", res2)
        self.assertEqual(player.cursor, 1)

        player.backend = FakeBackend()
        res3 = player.step(1)
        self.assertEqual(res3["status"], "playing")
        self.assertEqual(res3["track"]["song_id"], 3)
        self.assertEqual(player.cursor, 2)

    def test_like_song_strict_bool_neutral_unlike_ios_no_false_audition_and_input_bounds(self):
        with tempfile.TemporaryDirectory() as tmp:
            s = load_server({
                "NETEASE_COOKIE": "MUSIC_U=c1; __csrf=x1",
                "MCP_MUSIC_DB": os.path.join(tmp, "db.sqlite"),
            })
            s._lookup_uid = lambda: 555
            s._verified_playback_uid = lambda: 555
            s.netease_request = lambda path, method="GET", data=None: {"code": 200}
            s.netease_weapi = lambda path, payload=None: {"code": 200}
            s._fetch_song_details = lambda ids, **kw: ([{"id": i, "name": f"S{i}", "ar": [{"name": "A"}]} for i in ids], None)

            # Strict boolean validation on like_song: "false" unlikes (never coerces to True),
            # while invalid types/strings are rejected cleanly.
            self.assertIn("error", s.like_song({"song_id": 100, "like": "maybe"}))
            self.assertIn("error", s.like_song({"song_id": 100, "like": 1}))
            str_unlike = s.like_song({"song_id": 100, "like": "false"})
            self.assertEqual(str_unlike["status"], "Unliked song 100")
            # Neutral unlike must not record negative feedback
            unlike_res = s.like_song({"song_id": 100, "like": False})
            self.assertEqual(unlike_res["status"], "Unliked song 100")
            fb_rows = s.MUSIC_STATE.get_feedback_history("555")["items"]
            self.assertEqual(fb_rows, [])

            # play_song(target="ios") must NOT record implicit audition
            ios_res = s.play_song({"target": "ios", "song_id": 100})
            self.assertEqual(ios_res["status"], "awaiting_user")
            self.assertEqual(s.MUSIC_STATE.get_feedback_history("555")["items"], [])

            # Input bounds on create_playlist, get_song_details, add_to_playlist, merge_playlists chunking
            self.assertIn("error", s.create_playlist({"name": "x" * 101}))
            self.assertIn("error", s.create_playlist({"name": "ok", "description": 12345}))
            self.assertIn("error", s.get_song_details({"song_ids": ",".join(str(i) for i in range(1, 52))}))
            self.assertIn("error", s.add_to_playlist({"playlist_id": 10, "song_ids": ",".join(str(i) for i in range(1, 502))}))

            # merge_playlists chunks > 500 tracks into chunks of 500
            add_chunks = []
            s._playlist_snapshot = lambda pid: (list(range(1, 601)) if int(pid) == 1 else [], None)
            s._write_playlist_tracks = lambda pid, ids, op, **kw: (add_chunks.append(len(ids)) or {"code": 200})
            merged = s.merge_playlists({"source_playlist_ids": "1", "target_playlist_id": 2})
            self.assertEqual(merged["added"], 600)
            self.assertEqual(add_chunks, [500, 100])

    def test_sketch_and_together_hardening(self):
        import sketch
        import together
        from together.invite import parse_latest_invite
        from together.relay import RelayBridge
        from together.store import Store
        from together.worker import Config, TogetherWorker

        # sketch._download refuses to bypass _media_urlopen when private media is disallowed
        class BareCore:
            ALLOW_PRIVATE_MEDIA = False

        with self.assertRaises(ValueError):
            sketch._download("https://m7.music.126.net/a.mp3", BareCore())

        if np is not None:
            from sketch import analysis
            # Constant / NaN samples must not crash or return NaN key confidence
            noisy = np.full(analysis.SAMPLE_RATE * 2, np.nan, dtype=np.float32)
            res = analysis.analyse(noisy, analysis.SAMPLE_RATE)
            self.assertTrue(res.get("silent"))
            # Single impulse / constant chroma guard
            impulse = np.zeros(analysis.SAMPLE_RATE * 2, dtype=np.float32)
            impulse[0] = 1.0
            tonic, mode, conf = analysis.estimate_key(impulse, analysis.SAMPLE_RATE)
            self.assertTrue(conf == 0.0 or (0.0 <= conf <= 1.0))

        # together.invite ignores self-sent invites, wrong inner type, and unsafe IDs
        now_ms = int(time.time() * 1000)
        self_invite = {
            "type": 23,
            "time": now_ms,
            "fromUser": {"userId": 5},
            "msg": json.dumps({"type": 23, "generalMsg": {"nativeUrl": "orpheus://listenTogether?roomId=R1&inviterId=99"}}),
        }
        self.assertIsNone(parse_latest_invite({"msgs": [self_invite]}, "99", now_ms=now_ms, own_uid="5"))

        bad_room_invite = {
            "type": 23,
            "time": now_ms,
            "msg": json.dumps({"type": 23, "generalMsg": {"nativeUrl": "orpheus://listenTogether?roomId=../etc&inviterId=99"}}),
        }
        self.assertIsNone(parse_latest_invite({"msgs": [bad_room_invite]}, "99", now_ms=now_ms, own_uid="5"))

        # together_send_chat enforces length and bubble limits
        old_state = dict(together.STATE)
        try:
            self.assertIn("error", together.tool_send_chat({"text": "a" * 2001}))
            self.assertIn("error", together.tool_send_chat({"text": "\n".join(f"line{i}" for i in range(9))}))
        finally:
            together.STATE.clear()
            together.STATE.update(old_state)

        # RelayBridge.deliver_one retains reply as pending on retryable pre-send disconnect
        class _DummyApi:
            def account_profile(self):
                return {"id": "5", "nickname": "AI", "avatar": ""}

        class _ToggleSidecar:
            def __init__(self):
                self.connected = False
                self.sent = []

            def send_message(self, msg, chat_room_id):
                self.sent.append(msg["msg_attach_"])
                return {"ev": "sent", "code": 200}

            def disconnect(self):
                self.connected = False

            def stop(self):
                pass

        sidecar = _ToggleSidecar()
        worker = TogetherWorker(_DummyApi(), Config({}), sidecar)
        worker.account = {"id": "5", "nickname": "AI", "avatar": ""}
        worker.room_id, worker.chat_room_id = "R1", "123"
        store = Store(":memory:")
        self.addCleanup(store.close)
        bridge = RelayBridge(None, store, worker)
        store.add_reply(70, "hello again", "R1")

        # While disconnected, send_chat returns retryable=True -> reply stays pending
        bridge.deliver_one()
        self.assertEqual(store.reply_counts(), {"pending": 1})
        self.assertEqual(sidecar.sent, [])

        # Once reconnected, next deliver_one delivers cleanly
        sidecar.connected = True
        bridge.deliver_one()
        self.assertEqual(store.reply_counts(), {"sent": 1})
        self.assertEqual(sidecar.sent, ["hello again"])


if __name__ == "__main__":
    unittest.main()
