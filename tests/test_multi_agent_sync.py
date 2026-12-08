"""Tests for v5.1.0 unified multi-agent feedback sharing, auto-attribution, and sync."""

import base64
import hashlib
import http.client
import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
import urllib.parse
from contextlib import closing

from helpers import load_server
from music_state import normalize_agent_name
from oauth import OAuthProvider

PUBLIC = "https://music.example.com"
PASSWORD = "correct horse battery staple"
SECRET = "s" * 32
VERIFIER = "A" * 64
CLIENT_REDIRECT = "https://client.example/callback"


def _pkce_challenge():
    return base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).rstrip(b"=").decode()


def _song(song_id, name, artist, album="Album", *, year=2021):
    pub = int(time.mktime((year, 6, 15, 0, 0, 0, 0, 0, 0)) * 1000)
    return {"id": song_id, "name": name, "ar": [{"name": artist}], "al": {"name": album, "publishTime": pub}}


def _wiki(styles=(), tags=(), language="国语", bpm=96):
    creatives = []
    if styles:
        creatives.append({
            "creativeType": "songTag",
            "resources": [{"uiElement": {"mainTitle": {"title": s}}} for s in styles],
        })
    if tags:
        creatives.append({
            "creativeType": "songBizTag",
            "resources": [{"uiElement": {"mainTitle": {"title": t}}} for t in tags],
        })
    if language:
        creatives.append({"creativeType": "language", "uiElement": {"textLinks": [{"text": language}]}})
    if bpm is not None:
        creatives.append({"creativeType": "bpm", "uiElement": {"textLinks": [{"text": str(bpm)}]}})
    return {"code": 200, "data": {"blocks": [{"code": "SONG_PLAY_ABOUT_SONG_BASIC", "creatives": creatives}]}}


def _wire_fake_netease(s, catalog, daily_songs, wiki_map):
    s.NETEASE_COOKIE = "MUSIC_U=multi_agent_test_cookie; __csrf=test_csrf"
    s.get_uid = lambda: "42"
    s._lookup_uid = lambda: 42
    s._VERIFIED_ACCOUNT.clear()
    s.netease_eapi = lambda path, payload: wiki_map.get(int(payload["songId"]), {"code": 404})
    s.netease_weapi = lambda path, payload=None: {
        "code": 200,
        "weekData": [{"playCount": 12, "song": _song(10, "Anchor Seed", "AnchorArtist")}],
        "allData": [{"playCount": 30, "song": _song(10, "Anchor Seed", "AnchorArtist")}],
    }

    def fake_read_call(path, payload=None, **kwargs):
        if "play-record/song/list" in path or "recent/song" in path:
            return {"code": 200, "data": {"list": []}}
        if "playlist/detail" in path:
            return {"code": 200, "playlist": {"id": 999, "creator": {"userId": 42}, "trackCount": 0, "tracks": [], "trackIds": []}}
        return {"code": 404}

    def fake_request(path, data=None, method="POST"):
        if "song/like/get" in path:
            return {"code": 200, "ids": [10]}
        if "recommend/songs" in path:
            return {"code": 200, "data": {"dailySongs": list(daily_songs)}}
        if "simiSong" in path:
            return {"code": 200, "songs": []}
        if "v3/song/detail" in path:
            ids = [int(x["id"]) for x in json.loads(data["c"])]
            return {"code": 200, "songs": [catalog[i] for i in ids if i in catalog]}
        if "playlist/tracks" in path or "playlist/manipulate/tracks" in path:
            return {"code": 200}
        if "playlist/detail" in path:
            return {"code": 200, "playlist": {"id": 999, "creator": {"userId": 42}, "trackCount": 0, "tracks": [], "trackIds": []}}
        return {"code": 404}

    s.read_call = fake_read_call
    s.write_call = lambda path, payload=None: {"code": 200}
    s.netease_request = fake_request


class AgentNameNormalizationTest(unittest.TestCase):
    def test_canonical_aliases_and_generic_filtering(self):
        cases = {
            "openai-mcp": "chatgpt",
            "ChatGPT": "chatgpt",
            "chatgpt-web/1.2": "chatgpt",
            "codex-mcp-client": "codex",
            "Codex CLI": "codex",
            "Claude Code": "claude-code",
            "claude-code/2.0": "claude-code",
            "Claude Desktop": "claude",
            "claude-ai": "claude",
            "Gemini CLI": "gemini",
            "Dot": "dot",
            "Dot App": "dot",
            "Muse": "muse",
            "Muse/1.4": "muse",
            "Cherry Studio": "cherry-studio",
            "Cursor": "cursor",
            "Antigravity": "antigravity",
            "My Agent / v2\n\t": "my-agent-v2",
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(normalize_agent_name(raw), expected)

        for ignored in ("", "   ", "\x00\x07", "MCP client", "mcp-client", "unknown", "default", "client", None, 123):
            with self.subTest(ignored=ignored):
                self.assertIsNone(normalize_agent_name(ignored))


class MultiAgentUnifiedSyncTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db_path = os.path.join(self.temp.name, "state.sqlite")
        self.s = load_server({"MCP_MUSIC_DB": self.db_path})
        self.song_a = _song(2001, "Midnight City", "DreamWave", "Neon", year=2018)
        self.song_b = _song(2002, "Rainy Balcony", "SoftKeys", "Drizzle", year=2020)
        self.song_c = _song(2003, "Too Loud Intro", "NoiseBand", "Static", year=2022)
        self.song_d = _song(2004, "Evening Breeze", "VelvetDuo", "Dusk", year=2019)
        self.catalog = {
            2001: self.song_a,
            2002: self.song_b,
            2003: self.song_c,
            2004: self.song_d,
        }
        self.daily_songs = [self.song_a, self.song_b, self.song_c, self.song_d]
        self.wiki_map = {
            2001: _wiki(styles=["合成器流行"], tags=["抓耳", "夜晚"], language="英语", bpm=105),
            2002: _wiki(styles=["独立流行"], tags=["治愈", "放松"], language="日语", bpm=84),
            2003: _wiki(styles=["重金属"], tags=["噪", "激烈"], language="英语", bpm=155),
            2004: _wiki(styles=["流行", "R&B"], tags=["舒服", "耐听"], language="国语", bpm=92),
        }
        _wire_fake_netease(self.s, self.catalog, self.daily_songs, self.wiki_map)

    def test_cross_agent_shared_memory_cursor_sync_and_batch_visibility(self):
        # 1. Agent A (muse) generates a recommendation batch.
        muse_rec = self.s.recommend_music({"limit": 3, "source_agent": "Muse"})
        req_id = muse_rec["request_id"]
        self.assertTrue(req_id)

        # 2. Agent B (dot) immediately sees Muse's unrated batch in history & shared_memory_sync.
        other_hist = self.s.get_recommendation_history({"exclude_source_agent": "dot", "unrated_only": True})
        self.assertEqual(len(other_hist["batches"]), 1)
        self.assertEqual(other_hist["batches"][0]["source_agent"], "muse")
        self.assertEqual(other_hist["batches"][0]["request_id"], req_id)

        only_dot_hist = self.s.get_recommendation_history({"source_agent": "dot"})
        self.assertEqual(only_dot_hist["batches"], [])
        self.assertEqual(only_dot_hist["exposures"], [])

        # 3. Agent A (muse) logs a song-scoped 5-star love and a block_song.
        fb1 = self.s.record_recommendation_feedback({
            "song_id": 2001,
            "rating": 5,
            "scope": "song",
            "reason_tags": ["抓耳"],
            "note": "副歌很惊艳",
            "request_id": req_id,
            "source_agent": "Muse",
        })
        self.assertEqual(fb1["status"], "recorded")
        self.assertEqual(fb1["source_agent"], "muse")
        fb2 = self.s.record_recommendation_feedback({
            "song_id": 2003,
            "action": "block_song",
            "note": "太吵了直接屏蔽",
            "source_agent": "Muse",
        })
        self.assertEqual(fb2["status"], "recorded")

        # 4. Agent B (dot) inspects get_taste_memory: sees watermark, agent contributions, cached titles & blocked details.
        mem = self.s.get_taste_memory({"top": 10})
        sync = mem["memory_sync"]
        self.assertEqual(sync["last_feedback_id"], fb2["feedback_id"])
        self.assertEqual(sync["last_active_agent"], "muse")
        self.assertGreaterEqual(sync["total_feedback_events"], 2)
        self.assertIsNotNone(sync["last_feedback_at"])
        self.assertIsNotNone(sync["last_batch_at"])

        contribs = mem["agent_contributions"]
        self.assertIn("muse", contribs)
        self.assertEqual(contribs["muse"]["explicit"], 2)
        self.assertEqual(contribs["muse"]["positive"], 1)
        self.assertEqual(contribs["muse"]["negative"], 1)
        self.assertEqual(contribs["muse"]["batches"], 1)

        notes_by_song = {n["song_id"]: n for n in mem["recent_notes"]}
        self.assertEqual(notes_by_song[2001]["title"], "Midnight City")
        self.assertEqual(notes_by_song[2001]["source_agent"], "muse")

        blocked = mem["blocked_songs"]
        self.assertEqual(len(blocked), 1)
        self.assertEqual(blocked[0]["song_id"], 2003)
        self.assertEqual(blocked[0]["title"], "Too Loud Intro")
        self.assertEqual(blocked[0]["note"], "太吵了直接屏蔽")

        # 5. Agent B (dot) calls recommend_music -> shared_memory_sync shows Muse's notes & pending batch;
        #    compact mode strips bulky fields to keep payload lean.
        dot_std = self.s.recommend_music({"limit": 2, "source_agent": "Dot", "evidence_level": "standard"})
        std_sync = dot_std["decision_context"]["shared_memory_sync"]
        self.assertEqual(std_sync["calling_agent"], "dot")
        self.assertEqual(std_sync["last_active_agent"], "muse")
        self.assertIn("muse", std_sync["contributing_agents"])
        self.assertTrue(any(n["song_id"] == 2001 and n["source_agent"] == "muse"
                            for n in std_sync["recent_other_agent_notes"]))
        self.assertTrue(any(b["request_id"] == req_id and b["unrated_count"] >= 1
                            for b in std_sync["pending_unrated_batches"]))
        self.assertNotIn(2003, dot_std["song_ids"])

        dot_compact = self.s.recommend_music({
            "limit": 2, "source_agent": "Dot", "evidence_level": "compact", "track_impressions": False,
        })
        compact_sync = dot_compact["decision_context"]["shared_memory_sync"]
        self.assertEqual(compact_sync["calling_agent"], "dot")
        self.assertEqual(compact_sync["last_feedback_id"], fb2["feedback_id"])
        self.assertNotIn("recent_other_agent_notes", compact_sync)
        self.assertNotIn("pending_unrated_batches", compact_sync)
        self.assertNotIn("agent_contributions", dot_compact["learned_preferences"])

        # 6. Incremental cursor sync via get_feedback_history(since_feedback_id=..., exclude_source_agent=...).
        dot_fb = self.s.record_recommendation_feedback({
            "song_id": 2004, "rating": 4, "note": "Dot觉得不错", "source_agent": "Dot",
        })
        page1 = self.s.get_feedback_history({"since_feedback_id": 0, "exclude_source_agent": "dot"})
        self.assertEqual([item["feedback_id"] for item in page1["items"]], [fb1["feedback_id"], fb2["feedback_id"]])
        self.assertEqual(page1["items"][0]["title"], "Midnight City")
        self.assertEqual(page1["latest_feedback_id"], dot_fb["feedback_id"])

        page2 = self.s.get_feedback_history({
            "since_feedback_id": page1["latest_feedback_id"],
            "exclude_source_agent": "dot",
        })
        self.assertEqual(page2["items"], [])
        self.assertEqual(page2["latest_feedback_id"], dot_fb["feedback_id"])

    def test_cross_agent_dedupe_non_destructive_merge_exposure_guard_and_revision(self):
        rec = self.s.recommend_music({"limit": 2, "source_agent": "muse"})
        req_id = rec["request_id"]

        # Agent A (muse) logs rich song-scoped 5-star feedback linked to req_id.
        first = self.s.record_recommendation_feedback({
            "song_id": 2001,
            "rating": 5,
            "scope": "song",
            "reason_tags": ["抓耳"],
            "note": "副歌很惊艳",
            "request_id": req_id,
            "source_agent": "muse",
        })
        self.assertEqual(first["status"], "recorded")
        total_after_first = first["total_feedback_events"]

        # Agent B (dot) replays the same verdict with omitted tags/note/scope -> deduplicated, nothing erased!
        dup1 = self.s.record_recommendation_feedback({
            "song_id": 2001,
            "rating": 5,
            "source_agent": "dot",
        })
        self.assertEqual(dup1["status"], "duplicate_skipped")
        self.assertTrue(dup1["deduplicated"])
        self.assertEqual(dup1["existing_source_agent"], "muse")
        self.assertEqual(dup1["reason_tags"], ["抓耳"])
        self.assertEqual(dup1["scope"], "song")
        self.assertEqual(dup1["total_feedback_events"], total_after_first)

        # Agent B (dot) replays subset tags -> still deduplicated, original note & scope untouched.
        dup2 = self.s.record_recommendation_feedback({
            "song_id": 2001,
            "rating": 5,
            "reason_tags": ["抓耳"],
            "source_agent": "dot",
        })
        self.assertTrue(dup2["deduplicated"])
        self.assertEqual(dup2["feedback_id"], first["feedback_id"])

        # Agent B (dot) enriches same verdict with a new tag and new note -> non-destructive merge!
        merged = self.s.record_recommendation_feedback({
            "song_id": 2001,
            "rating": 5,
            "reason_tags": ["耐听"],
            "note": "夜间适合",
            "source_agent": "dot",
        })
        self.assertEqual(merged["status"], "recorded")
        self.assertTrue(merged["merged_with_existing"])
        self.assertTrue(merged["revised"])
        self.assertEqual(merged["previous_source_agent"], "muse")
        self.assertEqual(merged["feedback_id"], first["feedback_id"])
        self.assertEqual(merged["reason_tags"], ["抓耳", "耐听"])
        self.assertEqual(merged["scope"], "song")

        hist = self.s.get_feedback_history({"song_id": 2001})
        self.assertEqual(len(hist["items"]), 1)
        self.assertEqual(hist["items"][0]["note"], "副歌很惊艳 | 夜间适合")
        self.assertEqual(hist["items"][0]["reason_tags"], ["抓耳", "耐听"])
        self.assertEqual(hist["items"][0]["scope"], "song")

        # Backdate feedback by 72h (> 24h) and replay with the same request_id -> STILL deduplicated!
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute("UPDATE rec_feedback SET created_at = created_at - ? WHERE id = ?", (72 * 3600.0, first["feedback_id"]))
            conn.commit()
        late_backfill = self.s.record_recommendation_feedback({
            "song_id": 2001,
            "rating": 5,
            "request_id": req_id,
            "source_agent": "chatgpt",
        })
        self.assertEqual(late_backfill["status"], "duplicate_skipped")
        self.assertTrue(late_backfill["deduplicated"])
        self.assertEqual(late_backfill["feedback_id"], first["feedback_id"])

        # Genuine verdict change (5 -> 1) -> revised=True with previous verdict provenance and bandit rebuilt!
        revised = self.s.record_recommendation_feedback({
            "song_id": 2001,
            "rating": 1,
            "note": "听腻了",
            "request_id": req_id,
            "source_agent": "claude",
        })
        self.assertEqual(revised["status"], "recorded")
        self.assertTrue(revised["revised"])
        self.assertNotIn("merged_with_existing", revised)
        self.assertEqual(revised["previous_source_agent"], "dot")
        self.assertEqual(revised["previous_action"], "love")
        self.assertEqual(revised["previous_rating"], 5)
        self.assertEqual(revised["action"], "veto")

    def test_inline_feedback_and_save_recommendations_propagate_source_agent(self):
        out = self.s.recommend_music({
            "limit": 2,
            "source_agent": "Dot",
            "feedback": [{"song_id": 2002, "rating": 5, "note": "行内反馈"}],
        })
        self.assertEqual(out["feedback_applied"]["recorded_count"], 1)
        self.assertEqual(out["feedback_applied"]["results"][0]["source_agent"], "dot")

        rec_sid = out["song_ids"][0]
        saved_imp = self.s.save_recommendations({
            "song_ids": [rec_sid],
            "playlist_id": 999,
            "source_agent": "ChatGPT",
            "request_id": out["request_id"],
        })
        self.assertEqual(saved_imp["status"], "saved")
        exp_hist = self.s.get_recommendation_history({"request_id": out["request_id"], "song_id": rec_sid})
        self.assertEqual(exp_hist["exposures"][0]["stage"], "impression")
        self.assertEqual(exp_hist["exposures"][0]["source_agent"], "chatgpt")

        saved_endorse = self.s.save_recommendations({
            "song_ids": [2004],
            "playlist_id": 999,
            "endorse": True,
            "source_agent": "ChatGPT",
            "request_id": out["request_id"],
        })
        self.assertEqual(saved_endorse["status"], "saved")
        fb_rows = self.s.get_feedback_history({"song_id": 2004, "origin": "implicit"})
        self.assertEqual(len(fb_rows["items"]), 1)
        self.assertEqual(fb_rows["items"][0]["action"], "save")
        self.assertEqual(fb_rows["items"][0]["source_agent"], "chatgpt")
        self.assertEqual(fb_rows["items"][0]["request_id"], out["request_id"])


class HTTPAutoAgentAttributionTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.db_path = os.path.join(cls.temp.name, "http_sync.sqlite")
        cls.s = load_server({"MCP_MUSIC_DB": cls.db_path})
        cls.s.AUTH_TOKEN = "test-static-token-0123456789"
        cls.s.OAUTH = OAuthProvider(public_url=PUBLIC, password=PASSWORD, signing_key=SECRET)
        cls.catalog = {
            3001: _song(3001, "Alpha Track", "ArtOne"),
            3002: _song(3002, "Beta Track", "ArtTwo"),
            3003: _song(3003, "Gamma Track", "ArtThree"),
            3004: _song(3004, "Delta Track", "ArtFour"),
            3005: _song(3005, "Epsilon Track", "ArtFive"),
        }
        cls.wiki_map = {sid: _wiki(styles=["流行"], tags=["放松"]) for sid in cls.catalog}
        _wire_fake_netease(cls.s, cls.catalog, list(cls.catalog.values()), cls.wiki_map)
        cls.server = cls.s.ThreadedHTTPServer(("127.0.0.1", 0), cls.s.MCPHandler)
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.temp.cleanup()

    def request(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        h = {}
        if isinstance(body, dict):
            body = json.dumps(body)
            h["Content-Type"] = "application/json"
        elif isinstance(body, str):
            h["Content-Type"] = "application/x-www-form-urlencoded"
        h.update(headers or {})
        conn.request(method, path, body=body, headers=h)
        resp = conn.getresponse()
        raw = resp.read()
        conn.close()
        ctype = resp.headers.get("Content-Type", "")
        parsed = json.loads(raw) if raw and "json" in ctype else raw.decode("utf-8", "replace")
        return resp.status, dict(resp.getheaders()), parsed

    def _static_headers(self, extra=None):
        h = {"Authorization": "Bearer " + self.s.AUTH_TOKEN}
        if extra:
            h.update(extra)
        return h

    def _mint_oauth_token(self, client_name):
        status, _, reg = self.request("POST", "/register", {
            "redirect_uris": [CLIENT_REDIRECT],
            "client_name": client_name,
        })
        self.assertEqual(status, 201)
        client_id = reg["client_id"]
        form = {
            "client_id": client_id,
            "redirect_uri": CLIENT_REDIRECT,
            "response_type": "code",
            "code_challenge": _pkce_challenge(),
            "code_challenge_method": "S256",
            "resource": PUBLIC + "/mcp",
            "scope": "netease.read netease.write",
            "password": PASSWORD,
            "confirm_write": "yes",
        }
        status, headers, _ = self.request("POST", "/authorize", urllib.parse.urlencode(form))
        self.assertEqual(status, 302)
        code = urllib.parse.parse_qs(urllib.parse.urlsplit(headers["Location"]).query)["code"][0]
        status, _, tokens = self.request("POST", "/token", urllib.parse.urlencode({
            "grant_type": "authorization_code",
            "client_id": client_id,
            "code": code,
            "redirect_uri": CLIENT_REDIRECT,
            "code_verifier": VERIFIER,
        }))
        self.assertEqual(status, 200)
        return tokens["access_token"]

    def _mcp_tool(self, name, arguments, headers):
        status, _, body = self.request("POST", "/mcp", {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }, headers)
        self.assertEqual(status, 200)
        self.assertFalse(body["result"].get("isError", False), body)
        return json.loads(body["result"]["content"][0]["text"])

    def test_streamable_http_session_header_and_explicit_override(self):
        # 1. Initialize with clientInfo.name="Dot App" -> session remembers agent="dot".
        status, headers, _ = self.request("POST", "/mcp", {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "clientInfo": {"name": "Dot App", "version": "1.0"},
            },
        }, self._static_headers())
        self.assertEqual(status, 200)
        sid = headers["Mcp-Session-Id"]
        sess_headers = self._static_headers({"Mcp-Session-Id": sid})

        # Tool call omitting source_agent inherits "dot" from session.
        fb = self._mcp_tool("record_recommendation_feedback", {
            "song_id": 3001, "rating": 5, "note": "session auto agent",
        }, sess_headers)
        self.assertEqual(fb["source_agent"], "dot")

        # run_music_workflow(discover) without options also inherits "dot".
        wf = self._mcp_tool("run_music_workflow", {"workflow": "discover"}, sess_headers)
        self.assertEqual(wf["decision_context"]["shared_memory_sync"]["calling_agent"], "dot")

        # Explicit source_agent overrides session clientInfo.
        explicit_fb = self._mcp_tool("record_recommendation_feedback", {
            "song_id": 3002, "rating": 4, "source_agent": "Muse",
        }, sess_headers)
        self.assertEqual(explicit_fb["source_agent"], "muse")

        # X-MCP-Agent header overrides session clientInfo when tool arg omits source_agent.
        hdr_fb = self._mcp_tool("record_recommendation_feedback", {
            "song_id": 3003, "rating": 5,
        }, self._static_headers({"Mcp-Session-Id": sid, "X-MCP-Agent": "Claude Code"}))
        self.assertEqual(hdr_fb["source_agent"], "claude-code")

    def test_oauth_client_name_fallback_and_precedence(self):
        access = self._mint_oauth_token("openai-mcp")
        oauth_headers = {"Authorization": "Bearer " + access}

        # Stateless call with OAuth token only -> inherits "chatgpt" from registered client_name.
        fb = self._mcp_tool("record_recommendation_feedback", {
            "song_id": 3004, "rating": 5,
        }, oauth_headers)
        self.assertEqual(fb["source_agent"], "chatgpt")

        # X-MCP-Agent overrides OAuth client_name.
        hdr_rec = self._mcp_tool("recommend_music", {
            "limit": 1, "track_impressions": False,
        }, {**oauth_headers, "X-MCP-Agent": "Codex CLI"})
        self.assertEqual(hdr_rec["decision_context"]["shared_memory_sync"]["calling_agent"], "codex")

    def test_legacy_sse_captures_initialize_client_info_and_cleans_up(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request("GET", "/sse", headers=self._static_headers())
        resp = conn.getresponse()
        self.assertEqual(resp.status, 200)
        endpoint = None
        for _ in range(10):
            line = resp.fp.readline().decode("utf-8", "replace").strip()
            if line.startswith("data:"):
                endpoint = line.split(":", 1)[1].strip()
                break
        self.assertTrue(endpoint and "sessionId=" in endpoint)
        sse_sid = urllib.parse.parse_qs(urllib.parse.urlsplit(endpoint).query)["sessionId"][0]

        try:
            # Post initialize with clientInfo.name="Muse" on /message.
            st, _, _ = self.request("POST", endpoint, {
                "jsonrpc": "2.0",
                "id": 10,
                "method": "initialize",
                "params": {"clientInfo": {"name": "Muse", "version": "2.1"}},
            }, self._static_headers())
            self.assertEqual(st, 202)
            self.assertEqual(self.s._sse_session_meta[sse_sid]["agent"], "muse")

            # Post feedback omitting source_agent -> auto-attributed to "muse".
            st, _, _ = self.request("POST", endpoint, {
                "jsonrpc": "2.0",
                "id": 11,
                "method": "tools/call",
                "params": {
                    "name": "record_recommendation_feedback",
                    "arguments": {"song_id": 3005, "rating": 5, "note": "via sse"},
                },
            }, self._static_headers())
            self.assertEqual(st, 202)

            # Read SSE events until id=11 response arrives.
            tool_resp = None
            for _ in range(40):
                line = resp.fp.readline().decode("utf-8", "replace").strip()
                if line.startswith("data:"):
                    msg = json.loads(line.split(":", 1)[1].strip())
                    if msg.get("id") == 11:
                        tool_resp = json.loads(msg["result"]["content"][0]["text"])
                        break
            self.assertIsNotNone(tool_resp)
            self.assertEqual(tool_resp["source_agent"], "muse")
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
