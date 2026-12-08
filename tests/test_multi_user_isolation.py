"""Multi-user isolation and anti-hardcoding regression tests across distinct NetEase UIDs."""
from contextlib import closing
import json
import os
import sqlite3
import tempfile
import time
import unittest

from helpers import load_server
from music_eval import evaluate_offline_history
from music_evidence import analyze_listening_sessions
from music_state import MusicState
import recommender


UID_A = "1000001"  # Jazz / Midwest Emo listener
UID_B = "2000002"  # Classical / Folk listener
UID_C = "3000003"  # Cold-start: liked-only user
UID_D = "4000004"  # Cold-start: plays-only user

COOKIE_A = "MUSIC_U=cookie_A; __csrf=csrfA"
COOKIE_B = "MUSIC_U=cookie_B; __csrf=csrfB"
COOKIE_C = "MUSIC_U=cookie_C; __csrf=csrfC"
COOKIE_D = "MUSIC_U=cookie_D; __csrf=csrfD"

COOKIE_TO_UID = {
    COOKIE_A: UID_A,
    COOKIE_B: UID_B,
    COOKIE_C: UID_C,
    COOKIE_D: UID_D,
}


def _song(sid, name, artist_id, artist_name, album_id, album_name, dt=240000, pub=1500000000000):
    return {
        "id": sid,
        "name": name,
        "ar": [{"id": artist_id, "name": artist_name}],
        "al": {"id": album_id, "name": album_name, "publishTime": pub},
        "dt": dt,
        "publishTime": pub,
    }


def _wiki(styles=(), tags=(), language=None, bpm=None):
    creatives = []
    if styles:
        creatives.append({
            "creativeType": "songTag",
            "resources": [{"uiElement": {"mainTitle": {"title": st}}} for st in styles],
        })
    if tags:
        creatives.append({
            "creativeType": "songBizTag",
            "resources": [{"uiElement": {"mainTitle": {"title": tg}}} for tg in tags],
        })
    if language:
        creatives.append({"creativeType": "language", "uiElement": {"textLinks": [{"text": language}]}})
    if bpm is not None:
        creatives.append({"creativeType": "bpm", "uiElement": {"textLinks": [{"text": str(bpm)}]}})
    return {"code": 200, "data": {"blocks": [{"code": "SONG_PLAY_ABOUT_SONG_BASIC", "creatives": creatives}]}}


CATALOG = {
    1001: _song(1001, "Never Meant", 11, "American Football", 501, "AF1", 268000, 938476800000),
    1002: _song(1002, "Blue Train", 12, "John Coltrane", 502, "Blue Train", 643000, 1000000000000),
    2001: _song(2001, "Clair de Lune", 21, "Claude Debussy", 601, "Suite Bergamasque", 300000, 1100000000000),
    2002: _song(2002, "River Man", 22, "Nick Drake", 602, "Five Leaves Left", 261000, 1200000000000),
    3001: _song(3001, "Midnight City", 31, "M83", 701, "Hurry Up", 243000, 1318896000000),
    3002: _song(3002, "Resonance", 32, "HOME", 702, "Odyssey", 212000, 1404172800000),
    4001: _song(4001, "Redbone", 41, "Childish Gambino", 801, "Awaken", 326000, 1480636800000),
    4002: _song(4002, "Pink + White", 42, "Frank Ocean", 802, "Blonde", 184000, 1471651200000),
    5001: _song(5001, "Autumn Leaves", 51, "Bill Evans", 901, "Portrait in Jazz", 360000, 1262304000000),
    5002: _song(5002, "Cinco de Mayo Shit Show", 52, "Marietta", 902, "Summer Death", 230000, 1383264000000),
    5003: _song(5003, "Nocturne Op 9", 53, "Frederic Chopin", 903, "Nocturnes", 270000, 1262304000000),
    5004: _song(5004, "Holocene", 54, "Bon Iver", 904, "Bon Iver", 336000, 1308268800000),
    5005: _song(5005, "Sunset Lover", 55, "Petit Biscuit", 905, "Presence", 238000, 1447545600000),
    5006: _song(5006, "Best Part", 56, "Daniel Caesar", 906, "Freudian", 209000, 1503619200000),
    5007: _song(5007, "Target Blockable Track", 57, "Shared Indie Band", 907, "Common Ground", 220000, 1609459200000),
    5008: _song(5008, "Target Blockable Track 2", 58, "Artist Blocked By A", 908, "Common Ground 2", 225000, 1609459200000),
}

WIKI_MAP = {
    1001: _wiki(styles=["摇滚-中西部情绪核"], tags=["伤感", "怀旧"], language="英语", bpm=110),
    1002: _wiki(styles=["爵士-硬波普"], tags=["夜晚", "放松"], language="纯音乐", bpm=105),
    2001: _wiki(styles=["古典-印象派"], tags=["安静", "治愈"], language="纯音乐", bpm=72),
    2002: _wiki(styles=["民谣-当代民谣"], tags=["孤独", "安静"], language="英语", bpm=82),
    3001: _wiki(styles=["电子-合成器流行"], tags=["夜晚", "活力"], language="英语", bpm=105),
    3002: _wiki(styles=["电子-蒸汽波"], tags=["放松", "夜晚"], language="纯音乐", bpm=100),
    4001: _wiki(styles=["R&B/Soul-灵魂乐"], tags=["浪漫", "夜晚"], language="英语", bpm=80),
    4002: _wiki(styles=["R&B/Soul-另类R&B"], tags=["治愈", "放松"], language="英语", bpm=86),
    5001: _wiki(styles=["爵士-酷派爵士"], tags=["夜晚", "放松"], language="纯音乐", bpm=102),
    5002: _wiki(styles=["摇滚-中西部情绪核"], tags=["伤感"], language="英语", bpm=115),
    5003: _wiki(styles=["古典-浪漫主义"], tags=["安静", "治愈"], language="纯音乐", bpm=70),
    5004: _wiki(styles=["民谣-独立民谣"], tags=["孤独", "治愈"], language="英语", bpm=80),
    5005: _wiki(styles=["电子-弛放电子"], tags=["放松", "夜晚"], language="英语", bpm=96),
    5006: _wiki(styles=["R&B/Soul-当代R&B"], tags=["浪漫", "治愈"], language="英语", bpm=78),
    5007: _wiki(styles=["民谣-独立民谣"], tags=["安静", "温暖"], language="英语", bpm=85),
    5008: _wiki(styles=["古典-室内乐"], tags=["安静", "治愈"], language="纯音乐", bpm=76),
}

USER_DATA = {
    UID_A: {"weekly": [1001, 1002], "all_time": [1001, 1002], "liked": [1001, 1002], "owned_pl": [(9001, "A Mix", [1001])]},
    UID_B: {"weekly": [2001, 2002], "all_time": [2001, 2002], "liked": [2001, 2002], "owned_pl": [(9002, "B Mix", [2001])]},
    UID_C: {"weekly": [], "all_time": [], "liked": [3001, 3002], "owned_pl": []},
    UID_D: {"weekly": [4001, 4002], "all_time": [4001, 4002], "liked": [], "owned_pl": []},
}

SIMILAR_MAP = {
    1001: [CATALOG[5002], CATALOG[5001], CATALOG[5007]],
    1002: [CATALOG[5001], CATALOG[5002], CATALOG[5008]],
    2001: [CATALOG[5003], CATALOG[5008], CATALOG[5004]],
    2002: [CATALOG[5004], CATALOG[5007], CATALOG[5003]],
    3001: [CATALOG[5005], CATALOG[5001]],
    3002: [CATALOG[5005], CATALOG[5006]],
    4001: [CATALOG[5006], CATALOG[5001]],
    4002: [CATALOG[5006], CATALOG[5005]],
}

SHARED_DAILY = [CATALOG[sid] for sid in (5001, 5002, 5003, 5004, 5005, 5006, 5007, 5008)]


class MultiUserIsolationTest(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.db_path = os.path.join(self.tmpdir.name, "multi_user.sqlite")
        self.env_path = os.path.join(self.tmpdir.name, ".env")
        self.old_env = {k: os.environ.get(k) for k in ("NETEASE_COOKIE", "NETEASE_CSRF", "NETEASE_UID")}
        self.addCleanup(self._restore_env)

        recommender.invalidate_account_caches()
        self.s = load_server({"MCP_MUSIC_DB": self.db_path, "NETEASE_COOKIE": COOKIE_A})
        self.s._DOTENV_PATH = self.env_path
        self.s.NETEASE_UID = ""

        def fake_weapi(path, payload=None):
            payload = payload or {}
            cur_uid = COOKIE_TO_UID.get(self.s.current_cookie())
            if path in ("/nuser/account/get", "/w/nuser/account/get"):
                if cur_uid:
                    return {"code": 200, "account": {"id": int(cur_uid)}, "profile": {"userId": int(cur_uid)}}
                return {"code": 301}
            if path == "/v1/play/record":
                req_uid = str(payload.get("uid"))
                u = USER_DATA.get(req_uid, {"weekly": [], "all_time": []})
                key = "weekly" if payload.get("type") == 1 else "all_time"
                field = "weekData" if payload.get("type") == 1 else "allData"
                return {
                    "code": 200,
                    field: [{"playCount": 12, "score": 100, "song": CATALOG[sid]} for sid in u[key]],
                }
            if path == "/user/playlist":
                req_uid = str(payload.get("uid"))
                u = USER_DATA.get(req_uid, {"owned_pl": []})
                return {
                    "code": 200,
                    "playlist": [
                        {"id": pid, "name": name, "userId": int(req_uid), "specialType": 0}
                        for pid, name, _ in u["owned_pl"]
                    ],
                }
            return {"code": 404}

        def fake_request(path, data=None, method="POST"):
            cur_uid = COOKIE_TO_UID.get(self.s.current_cookie())
            if "/nuser/account/get" in path:
                return {"code": 200, "account": {"id": int(cur_uid)}} if cur_uid else {"code": 301}
            if "song/like/get" in path:
                req_uid = path.split("uid=")[1].split("&")[0] if "uid=" in path else str(cur_uid or "")
                u = USER_DATA.get(req_uid, {"liked": []})
                return {"code": 200, "ids": list(u["liked"])}
            if "recommend/songs" in path:
                return {"code": 200, "data": {"dailySongs": list(SHARED_DAILY)}}
            if "simiSong" in path:
                sid = int(path.split("songid=")[1].split("&")[0])
                return {"code": 200, "songs": list(SIMILAR_MAP.get(sid, []))}
            if "v3/song/detail" in path:
                ids = [int(x["id"]) for x in json.loads(data["c"])]
                return {"code": 200, "songs": [CATALOG[i] for i in ids if i in CATALOG]}
            if "playlist/detail" in path:
                pid = int(path.split("id=")[1].split("&")[0])
                for u in USER_DATA.values():
                    for pl_id, name, tids in u["owned_pl"]:
                        if pl_id == pid:
                            return {
                                "code": 200,
                                "playlist": {
                                    "id": pid,
                                    "name": name,
                                    "tracks": [CATALOG[t] for t in tids],
                                    "trackIds": [{"id": t} for t in tids],
                                },
                            }
                return {"code": 404}
            return {"code": 404}

        def fake_read_call(path, payload=None, **kwargs):
            if "play-record/song/list" in path or "recent/song" in path:
                return {"code": 200, "data": {"list": []}}
            return {"code": 404}

        self.s.netease_weapi = fake_weapi
        self.s.netease_request = fake_request
        self.s.read_call = fake_read_call
        self.s.netease_eapi = lambda path, payload: WIKI_MAP.get(int(payload["songId"]), {"code": 404})

    def _restore_env(self):
        recommender.invalidate_account_caches()
        for key, value in self.old_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def _switch(self, cookie, *, persist=False):
        self.s.apply_netease_cookie(cookie, persist=persist, env_path=self.env_path)

    def test_01_feedback_blocks_and_fatigue_are_strictly_isolated_between_uids(self):
        # 1. User A gives strong positive feedback on Jazz/Midwest Emo tracks.
        self._switch(COOKIE_A)
        fb1 = self.s.record_recommendation_feedback({"action": "love", "song_id": 5001, "rating": 5})
        fb2 = self.s.record_recommendation_feedback({"action": "love", "song_id": 5002, "rating": 5})
        self.assertNotIn("error", fb1)
        self.assertNotIn("error", fb2)

        mem_a = self.s.get_taste_memory({})
        self.assertGreaterEqual(mem_a["feedback_events"]["explicit"], 2)
        self.assertTrue(mem_a["liked_styles"])

        # Switch to User B: B's learned preferences and channel weights must be untouched.
        self._switch(COOKIE_B)
        mem_b = self.s.get_taste_memory({})
        self.assertEqual(mem_b["feedback_events"]["total"], 0)
        self.assertEqual(mem_b["liked_styles"], [])
        self.assertEqual(mem_b["channel_weights"], {})

        # 2. User A blocks a song (5007), an artist (5008's artist), and vetoes 5003.
        self._switch(COOKIE_A)
        self.assertNotIn("error", self.s.record_recommendation_feedback({"action": "block_song", "song_id": 5007}))
        self.assertNotIn("error", self.s.record_recommendation_feedback({"action": "block_artist", "artist": "Artist Blocked By A"}))
        self.assertNotIn("error", self.s.record_recommendation_feedback({"action": "veto", "song_id": 5003}))

        rec_a = self.s.recommend_music({"limit": 6, "mode": "balanced", "wildcard_slots": 0, "track_impressions": False})
        self.assertEqual(rec_a["filtered"]["blocked"], 2)
        self.assertNotIn(5007, rec_a["song_ids"])
        self.assertNotIn(5008, rec_a["song_ids"])

        # User B must NOT have 5007/5008 blocked or 5003 penalized.
        self._switch(COOKIE_B)
        rec_b = self.s.recommend_music({"limit": 8, "mode": "balanced", "wildcard_slots": 0, "track_impressions": False})
        self.assertEqual(rec_b["filtered"]["blocked"], 0)
        self.assertTrue({5003, 5007, 5008}.issubset(set(rec_b["song_ids"])))
        for item in rec_b["recommendations"]:
            self.assertEqual(item["score_breakdown"]["learned_affinity"], 0.0)

        # 3. User A accrues exposure fatigue over 3 tracked runs; User B has zero fatigue on the same pool.
        self._switch(COOKIE_A)
        for _ in range(3):
            out_a = self.s.recommend_music({"limit": 3, "mode": "balanced", "wildcard_slots": 0, "track_impressions": True})
        self.assertTrue(any(item["score_breakdown"]["fatigue_penalty"] < 0 for item in out_a["recommendations"]))

        self._switch(COOKIE_B)
        out_b = self.s.recommend_music({
            "limit": 5, "mode": "balanced", "wildcard_slots": 0,
            "track_impressions": False, "exclude_recent_exposures": True,
        })
        self.assertEqual(out_b["filtered"]["recent_exposures"], 0)
        for item in out_b["recommendations"]:
            self.assertEqual(item["score_breakdown"]["fatigue_penalty"], 0.0)
            self.assertFalse(item["evidence"]["exposure_history"]["previously_shown"])

    def test_02_independent_recommendations_and_cold_start_by_likes_or_plays(self):
        params = {"limit": 3, "mode": "balanced", "wildcard_slots": 0, "track_impressions": False}

        self._switch(COOKIE_A)
        out_a = self.s.recommend_music(params)
        self.assertEqual(set(out_a["song_ids"][:2]), {5001, 5002})

        self._switch(COOKIE_B)
        out_b = self.s.recommend_music(params)
        self.assertTrue({5003, 5004}.issubset(set(out_b["song_ids"])))
        self.assertNotEqual(out_a["song_ids"], out_b["song_ids"])

        # Cold-start user C: liked songs only, zero plays, zero SQLite state.
        self._switch(COOKIE_C)
        out_c = self.s.recommend_music(params)
        self.assertEqual(out_c["profile"]["sample_layers"], {"liked": 2})
        self.assertEqual(out_c["song_ids"][0], 5005)

        # Cold-start user D: play records only, zero liked songs, zero SQLite state.
        self._switch(COOKIE_D)
        out_d = self.s.recommend_music(params)
        self.assertEqual(out_d["profile"]["sample_layers"], {"recent": 2})
        self.assertEqual(out_d["song_ids"][0], 5006)

    def test_03_hot_switch_clears_stale_netease_uid_and_prevents_brain_split(self):
        with open(self.env_path, "w", encoding="utf-8") as f:
            f.write(f"NETEASE_COOKIE={COOKIE_A}\nNETEASE_UID={UID_A}\nMCP_AUTH_TOKEN=keep_token\n")
        self.s.NETEASE_UID = UID_A
        os.environ["NETEASE_UID"] = UID_A

        # Populate recommender per-account caches under account A.
        self.s.recommend_music({"limit": 3, "wildcard_slots": 0, "track_impressions": False})
        self.assertTrue(recommender._OWNED_LIBRARY_CACHE or recommender._LIKED_DETAILS_CACHE)

        # Hot-switch to account B (persisting .env): must drop stale NETEASE_UID and clear caches.
        self._switch(COOKIE_B, persist=True)
        self.assertEqual(self.s.NETEASE_UID, "")
        self.assertNotIn("NETEASE_UID", os.environ)
        self.assertEqual(recommender._OWNED_LIBRARY_CACHE, {})
        self.assertEqual(recommender._LIKED_DETAILS_CACHE, {})
        self.assertEqual(self.s.get_uid(), UID_B)
        self.assertEqual(self.s._verified_playback_uid(), int(UID_B))

        with open(self.env_path, encoding="utf-8") as f:
            env_text = f.read()
        self.assertIn(f"NETEASE_COOKIE={COOKIE_B}", env_text)
        self.assertIn("MCP_AUTH_TOKEN=keep_token", env_text)
        self.assertNotIn("NETEASE_UID=", env_text)

        out_b = self.s.recommend_music({"limit": 3, "wildcard_slots": 0, "track_impressions": False})
        seed_ids = {seed["id"] for seed in out_b["seeds"]}
        self.assertTrue(seed_ids.issubset({2001, 2002}))
        self.assertFalse(seed_ids & {1001, 1002})

        # Defense in depth: even if NETEASE_UID is manually misconfigured to UID_A while cookie is B,
        # recommender still prefers verified cookie UID (B) for history & profile reads.
        self.s.NETEASE_UID = UID_A
        out_b2 = self.s.recommend_music({"limit": 3, "wildcard_slots": 0, "track_impressions": False})
        self.assertTrue({seed["id"] for seed in out_b2["seeds"]}.issubset({2001, 2002}))
        prof_b = self.s.get_user_taste_profile({})
        self.assertIn("Claude Debussy", prof_b["top_artists"])
        self.assertNotIn("American Football", prof_b["top_artists"])

    def test_04_listening_sessions_isolation_and_legacy_pk_migration(self):
        ts = 1760000000.0
        raw_event = [{
            "song_id": 5001,
            "title": "Autumn Leaves",
            "artists": ["Bill Evans"],
            "event_timestamp": ts,
            "track_duration_ms": 360000,
            "actual_play_duration_sec": 180.0,
            "source": "mcp_host_measured",
        }]
        sess_a = analyze_listening_sessions(raw_event, {}, owner=UID_A)
        sess_b = analyze_listening_sessions(raw_event, {}, owner=UID_B)
        self.assertNotEqual(sess_a[0]["session_id"], sess_b[0]["session_id"])

        # Even if identical session_ids are persisted for two owners, composite PK keeps both intact.
        shared_sess = analyze_listening_sessions(raw_event, {})
        self.s.MUSIC_STATE.save_listening_sessions(UID_A, shared_sess, now=ts + 10)
        self.s.MUSIC_STATE.save_listening_sessions(UID_B, shared_sess, now=ts + 20)
        res_a = self.s.MUSIC_STATE.get_listening_sessions(UID_A)
        res_b = self.s.MUSIC_STATE.get_listening_sessions(UID_B)
        self.assertEqual(res_a["total"], 1)
        self.assertEqual(res_b["total"], 1)

        # Legacy DB created with single-column `session_id TEXT PRIMARY KEY` migrates cleanly.
        legacy_db = os.path.join(self.tmpdir.name, "legacy_sessions.sqlite")
        with closing(sqlite3.connect(legacy_db)) as conn, conn:
            conn.executescript("""
                CREATE TABLE listening_sessions (
                    session_id TEXT PRIMARY KEY,
                    owner TEXT NOT NULL,
                    started_at REAL NOT NULL,
                    ended_at REAL NOT NULL,
                    track_count INTEGER NOT NULL DEFAULT 0,
                    measured_count INTEGER NOT NULL DEFAULT 0,
                    dominant_styles_json TEXT,
                    transition_json TEXT,
                    context_label TEXT,
                    context_confidence REAL,
                    events_json TEXT,
                    updated_at REAL NOT NULL
                );
                INSERT INTO listening_sessions
                    (session_id, owner, started_at, ended_at, track_count, measured_count, updated_at)
                VALUES ('sess_shared', '1000001', 1760000000.0, 1760000200.0, 1, 1, 1760000300.0);
            """)
        migrated = MusicState(legacy_db)
        migrated.save_listening_sessions(UID_B, [{
            "session_id": "sess_shared",
            "started_at": 1760000000.0,
            "ended_at": 1760000250.0,
            "track_count": 2,
            "measured_count": 2,
            "dominant_styles": ["古典"],
            "events": [],
        }], now=1760000400.0)
        with migrated.connect() as conn:
            pk_cols = {row[1] for row in conn.execute("PRAGMA table_info(listening_sessions)").fetchall() if row[5] > 0}
        self.assertEqual(pk_cols, {"owner", "session_id"})
        self.assertEqual(migrated.get_listening_sessions(UID_A)["total"], 1)
        self.assertEqual(migrated.get_listening_sessions(UID_B)["total"], 1)

    def test_05_offline_eval_exposure_ledger_and_feedback_correction_isolation(self):
        self._switch(COOKIE_A)
        batch_a = self.s.recommend_music({"limit": 3, "wildcard_slots": 0, "track_impressions": True})
        req_a = batch_a["request_id"]
        fb_a = self.s.record_recommendation_feedback({
            "action": "love",
            "song_id": batch_a["song_ids"][0],
            "request_id": req_a,
        })
        fb_id_a = fb_a["feedback_id"]

        eval_a = evaluate_offline_history(self.s.MUSIC_STATE, UID_A)
        eval_b = evaluate_offline_history(self.s.MUSIC_STATE, UID_B)
        self.assertEqual(eval_a["coverage_details"]["recorded_batches"], 1)
        self.assertEqual(eval_a["explicit_summary"]["total_events"], 1)
        self.assertEqual(eval_b["coverage_details"]["recorded_batches"], 0)
        self.assertEqual(eval_b["explicit_summary"]["total_events"], 0)

        # User B cannot read A's batch/evidence or delete/edit A's feedback.
        self._switch(COOKIE_B)
        self.assertEqual(self.s.get_recommendation_history({})["total"], 0)
        self.assertEqual(self.s.get_feedback_history({})["total"], 0)
        self.assertIn("error", self.s.get_candidate_evidence({"request_id": req_a}))
        self.assertIn("error", self.s.get_candidate_relations({"request_id": req_a}))
        self.assertIn("error", self.s.record_recommendation_feedback({
            "action": "delete_feedback",
            "feedback_id": fb_id_a,
        }))

        # Verify A's feedback is completely intact.
        self._switch(COOKIE_A)
        self.assertEqual(self.s.get_feedback_history({})["total"], 1)

    def test_06_classical_exploration_is_bandit_driven_not_hardcoded(self):
        empty_profile = {"styles": {}, "tags": {}}
        # Across a 90-day window, a neutral user must NOT see "古典" pinned to the bottom; it reaches #1 on some days.
        ranks = []
        for day in range(90):
            picked_all = recommender._pick_exploration_genres(
                empty_profile, {}, {}, {}, count=len(recommender.DISCOVERY_GENRES), day_bucket=day,
            )
            ranks.append(picked_all.index("古典"))
        self.assertIn(0, ranks, "Neutral user should fairly explore 古典 on some days without hardcoded penalty")

        # When all core genres are already in the user's profile, 古典 remains eligible in full rotation.
        full_profile = {"styles": {g: 5 for g in recommender.DISCOVERY_GENRES}, "tags": {}}
        rotated = recommender._pick_exploration_genres(
            full_profile, {}, {}, {}, count=len(recommender.DISCOVERY_GENRES), day_bucket=ranks.index(0),
        )
        self.assertIn("古典", rotated)

        # Negative Bandit feedback for User A suppresses 古典 for A only; neutral User B is unaffected.
        self._switch(COOKIE_A)
        self.s.record_recommendation_feedback({"action": "dislike", "styles": ["古典"]})
        mem_a = self.s.MUSIC_STATE.recommendation_memory(UID_A)
        mem_b = self.s.MUSIC_STATE.recommendation_memory(UID_B)
        classical_day = ranks.index(0)
        picked_a = recommender._pick_exploration_genres(
            empty_profile, mem_a["bandit"].get("style", {}), mem_a["bandit"].get("tag", {}), {},
            count=3, day_bucket=classical_day,
        )
        picked_b = recommender._pick_exploration_genres(
            empty_profile, mem_b["bandit"].get("style", {}), mem_b["bandit"].get("tag", {}), {},
            count=3, day_bucket=classical_day,
        )
        self.assertNotIn("古典", picked_a)
        self.assertEqual(picked_b[0], "古典")

        # When wildcard exploration picks "古典", classical tracks are NOT dropped by _CLASSICAL_HINTS.
        self._switch(COOKIE_C)
        self.s._category_songs = lambda cat: (
            [(_song(6101, "Nocturne in E-flat", 61, "Chopin", 961, "Nocturnes"), "古典精选")]
            if cat == "古典" else []
        )
        orig_pick = recommender._pick_exploration_genres
        recommender._pick_exploration_genres = lambda *a, **kw: ["古典"]
        try:
            out_wild = self.s.recommend_music({"limit": 4, "mode": "explore", "wildcard_slots": 1, "track_impressions": False})
        finally:
            recommender._pick_exploration_genres = orig_pick
        self.assertIn(6101, out_wild["song_ids"])


if __name__ == "__main__":
    unittest.main()
