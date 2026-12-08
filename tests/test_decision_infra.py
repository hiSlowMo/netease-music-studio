"""Comprehensive tests for v5.0.0 LLM-oriented music recommendation decision infrastructure.

Covers all 14 required verification areas:
 1. Multi-channel retrieval evidence completeness
 2. Exact-ID & cross-ID canonical/title-artist matching (and no false title-only matches)
 3. Distinct recording versions (Studio vs Live vs Remaster vs Instrumental)
 4. Playlist removal & rotation never create negative preference feedback
 5. Feedback idempotency, same-day revision, and historical correction + rebuild
 6. Internal/test runs (track_impressions=False) produce zero real exposures or SQLite mutations
 7. Delivered recommendations link cleanly across the 6-stage exposure & feedback lifecycle
 8. Playback behavior vs explicit feedback separation + honest session analysis
 9. Missing audio features & ISRC are never fabricated
10. Top-K & full-matrix candidate relations + cluster/bridge summary
11. Full feedback audit traceability & query filtering
12. Legacy MCP compatibility, read-only permissions, and legacy SQLite migration safety
13. Offline 11-metric evaluation, strategy variant comparison, and deterministic v3 vs v4 A/B benchmark
14. Pagination, compact/standard/verbose payload size budgets, and latency performance
"""

import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "server" / "mcp-server"))

from music_eval import (
    compare_ab_runs,
    evaluate_four_arm_experiment,
    evaluate_offline_history,
    evaluate_ranked_list,
)
from music_evidence import (
    analyze_listening_sessions,
    build_history_index,
    compute_candidate_relations,
    detect_version_tag,
    evaluate_listening_evidence,
    extract_music_features,
)
from music_state import MusicState
from recommender import _fatigue_penalty
import server


def _song(song_id, name, artist="Artist", album="Album", year=2022, *,
          dt=210000, alia=None, origin_cover_type=1, artist_id=100):
    artists = artist if isinstance(artist, list) else [artist]
    publish_ms = int(time.mktime((year, 6, 1, 0, 0, 0, 0, 0, 0)) * 1000) if year else 0
    obj = {
        "id": song_id,
        "name": name,
        "ar": [{"id": artist_id + i, "name": a} for i, a in enumerate(artists)],
        "al": {"id": song_id * 10, "name": album, "publishTime": publish_ms},
        "publishTime": publish_ms,
        "dt": dt,
        "originCoverType": origin_cover_type,
    }
    if alia:
        obj["alia"] = list(alia)
    return obj


def _wiki(styles=(), tags=(), language=None, bpm=None):
    return {
        "styles": list(styles),
        "tags": list(tags),
        "language": language,
        "bpm": bpm,
        "awards": [],
    }


class DecisionInfrastructureTest(unittest.TestCase):
    def setUp(self):
        self.s = server
        self.tmpdir = tempfile.TemporaryDirectory()
        self.state_path = os.path.join(self.tmpdir.name, "music-agent.sqlite")
        self.orig = {
            "MUSIC_STATE": self.s.MUSIC_STATE,
            "MUSIC_METADATA": self.s.MUSIC_METADATA,
            "READ_ONLY": self.s.READ_ONLY,
            "PRIVATE_RADAR_ID": self.s.PRIVATE_RADAR_ID,
            "current_cookie": self.s.current_cookie,
            "get_uid": self.s.get_uid,
            "_verified_playback_uid": self.s._verified_playback_uid,
            "netease_weapi": self.s.netease_weapi,
            "netease_request": self.s.netease_request,
            "read_call": self.s.read_call,
            "_liked_songs_result": self.s._liked_songs_result,
            "_recent_plays": self.s._recent_plays,
            "_similar_songs": self.s._similar_songs,
            "_category_songs": self.s._category_songs,
            "_song_details": self.s._song_details,
            "_playlist_details": self.s._playlist_details,
            "get_artist_similar": self.s.get_artist_similar,
            "get_artist_albums": self.s.get_artist_albums,
            "_get_album_response": self.s._get_album_response,
            "_search_results": self.s._search_results,
            "_account_cache_generation": self.s._account_cache_generation,
        }
        self.s.MUSIC_STATE = MusicState(self.state_path)
        self.s.READ_ONLY = False
        self.s.PRIVATE_RADAR_ID = "777001"
        self.uid = 1001
        self.gen = 1
        self.weekly = []
        self.all_time = []
        self.liked = []
        self.recent = []
        self.daily_songs = []
        self.radar_songs = []
        self.fm_songs = []
        self.similar_map = {}
        self.category_map = {}
        self.details_map = {}
        self.wiki_map = {}
        self.owned_playlists = []
        self.playlist_details_map = {}

        class _FakeMeta:
            def __init__(self, outer):
                self.outer = outer
                self.lock = __import__("threading").Lock()
                self.cache = {}

            def get_many(self, _core, ids):
                return {sid: dict(self.outer.wiki_map[sid]) for sid in ids if sid in self.outer.wiki_map}

        self.s.MUSIC_METADATA = _FakeMeta(self)
        self.s.current_cookie = lambda: "MUSIC_U=testtoken"
        self.s.get_uid = lambda: self.uid
        self.s._verified_playback_uid = lambda: self.uid
        self.s._account_cache_generation = lambda: self.gen

        def fake_weapi(path, payload):
            if path == "/v1/play/record":
                if payload.get("type") == 1:
                    return {"code": 200, "weekData": list(self.weekly)}
                return {"code": 200, "allData": list(self.all_time)}
            if path == "/user/playlist":
                return {"code": 200, "playlist": list(self.owned_playlists)}
            return {"code": 404}

        def fake_request(path, method="GET", **kwargs):
            if "/v3/discovery/recommend/songs" in path:
                return {"code": 200, "data": {"dailySongs": list(self.daily_songs)}}
            return {"code": 200}

        def fake_read_call(path, payload=None, legacy_get=None):
            if path == "/v1/radio/get":
                return {"code": 200, "data": list(self.fm_songs)}
            return {"code": 404}

        def fake_playlist_details(pid):
            if str(pid) == "777001" and self.radar_songs:
                return {"id": 777001, "name": "私人雷达", "tracks": list(self.radar_songs)}, None
            if pid in self.playlist_details_map:
                return self.playlist_details_map[pid], None
            return None, "not found"

        self.s.netease_weapi = fake_weapi
        self.s.netease_request = fake_request
        self.s.read_call = fake_read_call
        self.s._liked_songs_result = lambda uid: {"code": 200, "ids": list(self.liked)}
        self.s._recent_plays = lambda limit=100: {"code": 200, "data": {"list": list(self.recent)}}
        self.s._similar_songs = lambda sid: (list(self.similar_map.get(sid, [])), None)
        self.s._category_songs = lambda genre: list(self.category_map[genre]) if genre in self.category_map else None
        self.s._song_details = lambda ids: [self.details_map[sid] for sid in ids if sid in self.details_map]
        self.s._playlist_details = fake_playlist_details
        self.s.get_artist_similar = lambda p: {"similar": []}
        self.s.get_artist_albums = lambda p: {"albums": []}
        self.s._get_album_response = lambda aid, require_songs=True: {}
        self.s._search_results = lambda *a, **k: ([], 0, None)
        self.s._invalidate_owned_library_cache()

    def tearDown(self):
        for k, v in self.orig.items():
            setattr(self.s, k, v)
        self.s._invalidate_owned_library_cache()
        self.tmpdir.cleanup()

    def _register(self, *songs):
        for s in songs:
            self.details_map[s["id"]] = s

    # --- Test 1: Multi-channel retrieval evidence completeness ---
    def test_01_retrieval_evidence_completeness_across_channels(self):
        seed = _song(10, "Hit the Rhyme", "蛋堡", "月光", 2010)
        c_multi = _song(101, "Multi Channel Hit", "国蛋", "GDNA", 2018)
        c_cat = _song(102, "Category Discovery", "New Indie", "Fresh", 2023)
        c_radar = _song(103, "Radar Track", "Radar Art", "RadAlb", 2021)
        c_fm = _song(104, "FM Track", "FM Art", "FMAlb", 2022)
        c_llm = _song(105, "LLM Proposed", "Soul Singer", "Groove", 2020)
        self._register(seed, c_multi, c_cat, c_radar, c_fm, c_llm)

        self.weekly = [{"playCount": 12, "song": seed}]
        self.similar_map[10] = [c_multi]
        self.daily_songs = [c_multi]
        self.radar_songs = [c_radar]
        self.fm_songs = [c_fm]
        self.category_map["爵士"] = [(c_cat, "深夜爵士精选", 8899001)]
        self.wiki_map = {
            10: _wiki(styles=["嘻哈说唱-爵士说唱"], tags=["放松"], language="国语", bpm=92),
            101: _wiki(styles=["嘻哈说唱-爵士说唱"], tags=["放松", "夜晚"], language="国语", bpm=94),
            102: _wiki(styles=["爵士"], tags=["夜晚", "治愈"], language="英语", bpm=88),
            103: _wiki(styles=["流行"], tags=["清新"], language="英语", bpm=110),
            104: _wiki(styles=["R&B"], tags=["浪漫"], language="英语", bpm=96),
            105: _wiki(styles=["R&B-另类R&B"], tags=["放松"], language="英语", bpm=90),
        }

        out = self.s.recommend_music({
            "limit": 10,
            "evidence_level": "standard",
            "wildcard_slots": 1,
            "llm_candidates": [{"song_id": 105, "reason": "Warm jazz-rap adjacent soul groove", "confidence": 1.2}],
            "source_agent": "gemini",
        })
        self.assertEqual(out["algorithm"], "adaptive-mmr-bandit-v4.2")
        self.assertEqual(out["server_version"], "5.2.1")
        self.assertTrue(out["request_id"].startswith("req_"))
        self.assertTrue(out["recommendation_batch_id"].startswith("batch_"))
        self.assertEqual(out["strategy_variant"], "llm_curated")

        by_id = {item["id"]: item for item in out["recommendations"]}
        self.assertIn(101, by_id)
        ev101 = by_id[101]["evidence"]
        # Multi-channel co-occurrence preserved individually with exact seed & raw_score!
        channels = {r["channel"] for r in ev101["retrieval_evidence"]}
        self.assertEqual(channels, {"similar", "daily"})
        sim_ev = next(r for r in ev101["retrieval_evidence"] if r["channel"] == "similar")
        self.assertEqual(sim_ev["source_song_id"], 10)
        self.assertEqual(sim_ev["source_song_title"], "Hit the Rhyme")
        self.assertEqual(sim_ev["rank"], 1)
        self.assertGreater(sim_ev["raw_score"], 0)
        self.assertEqual(sim_ev["co_occurrence_count"], 1)
        self.assertIn("preference_evidence", ev101)
        self.assertIn("ranking", ev101)
        self.assertIn("inclusion_reason", ev101)

        # Category track retains exact source_playlist_id and source_playlist_name!
        if 102 in by_id:
            cat_ev = by_id[102]["evidence"]["retrieval_evidence"][0]
            self.assertEqual(cat_ev["channel"], "category")
            self.assertEqual(cat_ev["source_playlist_id"], 8899001)
            self.assertEqual(cat_ev["source_playlist_name"], "深夜爵士精选")

        # Radar track retains private radar playlist ID!
        self.assertIn(103, by_id)
        rad_ev = by_id[103]["evidence"]["retrieval_evidence"][0]
        self.assertEqual(rad_ev["source_playlist_id"], 777001)

        # LLM candidate retains llm_candidate provenance!
        self.assertIn(105, by_id)
        llm_ev = by_id[105]["evidence"]["retrieval_evidence"][0]
        self.assertEqual(llm_ev["channel"], "llm_candidate")
        self.assertEqual(llm_ev["relation"], "llm_suggested_candidate")

    # --- Test 2 & 3: Exact-ID, cross-ID, version distinction, and NO false title-only match ---
    def test_02_and_03_listening_evidence_matching_and_version_distinction(self):
        heard_studio = _song(201, "Better Half", "The Get Up Kids", "Guilt Show", 2004, alia=["另一半"])
        cand_exact = _song(201, "Better Half", "The Get Up Kids", "Guilt Show", 2004)
        cand_cross_id = _song(202, "Better Half", "The Get Up Kids", "Best Of", 2010)
        cand_live = _song(203, "Better Half (Live at Chicago)", "The Get Up Kids", "Live LP", 2012)
        cand_remaster = _song(204, "Better Half - 2020 Remastered", "The Get Up Kids", "Remaster", 2020)
        cand_same_title_diff_artist = _song(205, "Better Half", "Totally Different Singer", "Other Album", 2023)
        cand_alias = _song(206, "另一半", "The Get Up Kids", "JP Edition", 2005)
        self._register(heard_studio, cand_cross_id, cand_live, cand_remaster, cand_same_title_diff_artist, cand_alias)

        self.owned_playlists = [{"id": 55501, "userId": self.uid, "specialType": 0, "name": "全世界最后一个情绪男孩"}]
        self.playlist_details_map[55501] = {"id": 55501, "name": "全世界最后一个情绪男孩", "tracks": [heard_studio]}
        self.liked = [201]

        res = self.s.get_listening_evidence({"song_ids": [201, 202, 203, 204, 205, 206]})
        ev_by_id = {it["song"]["id"]: it["listening_evidence"] for it in res["items"]}

        # Exact catalog ID match includes owned playlist membership & liked!
        self.assertEqual(ev_by_id[201]["match_status"], "exact_id")
        self.assertEqual(ev_by_id[201]["match_confidence"], 1.0)
        self.assertTrue(ev_by_id[201]["liked"])
        self.assertTrue(ev_by_id[201]["version_consistent"])
        self.assertEqual(ev_by_id[201]["in_user_playlists"], [{"playlist_id": 55501, "name": "全世界最后一个情绪男孩"}])

        # Cross-ID same title+artist studio match
        self.assertEqual(ev_by_id[202]["match_status"], "title_artist_match")
        self.assertEqual(ev_by_id[202]["matched_song_id"], 201)
        self.assertTrue(ev_by_id[202]["version_consistent"])

        # Live & Remaster are distinguished as version_match with version_consistent=False!
        self.assertEqual(ev_by_id[203]["match_status"], "version_match")
        self.assertFalse(ev_by_id[203]["version_consistent"])
        self.assertIn("studio_vs_live", ev_by_id[203]["match_method"])

        self.assertEqual(ev_by_id[204]["match_status"], "version_match")
        self.assertFalse(ev_by_id[204]["version_consistent"])
        self.assertIn("studio_vs_remaster", ev_by_id[204]["match_method"])

        # CRITICAL: Same title by a DIFFERENT artist MUST stay unheard!
        self.assertEqual(ev_by_id[205]["match_status"], "unheard")
        self.assertIsNone(ev_by_id[205]["matched_song_id"])

        # Alias match with same artist -> probable_match
        self.assertEqual(ev_by_id[206]["match_status"], "probable_match")
        self.assertEqual(ev_by_id[206]["matched_song_id"], 201)

        # No-history fallback -> unknown (match_confidence=None, negative_match_confidence=0.0)
        unk = evaluate_listening_evidence(self.s._CORE_REF, cand_exact, history_index={}, has_history=False)
        self.assertEqual(unk["match_status"], "unknown")
        self.assertIsNone(unk["match_confidence"])
        self.assertEqual(unk["negative_match_confidence"], 0.0)

    # --- Test 4: Playlist removal / rotation never generates negative preference feedback ---
    def test_04_playlist_removal_and_rotation_never_negative(self):
        s1 = _song(301, "Kept Good Song", "Good Artist", "Good Alb")
        self._register(s1)
        self.s.MUSIC_STATE.record_impressions(self.uid, [{"id": 301, "artist_list": ["Good Artist"], "styles": ["爵士"]}])

        # Calling legacy implicit 'removed' hook must be a strict no-op.
        self.s._record_implicit_action(self.s._CORE_REF, "removed", [301])
        hist = self.s.get_feedback_history({"song_id": 301})
        self.assertEqual(hist["total"], 0)

        # Even if an external caller passes event_origin='playlist_rotation' with action='dislike',
        # weight is neutralized to 0.0 and bandit is never negatively poisoned!
        res = self.s.record_recommendation_feedback({
            "song_id": 301, "action": "dislike", "event_origin": "playlist_rotation",
            "note": "Daily playlist rotation",
        })
        self.assertEqual(res["weight"], 0.0)
        mem = self.s.MUSIC_STATE.recommendation_memory(self.uid)
        self.assertEqual(mem["bandit"]["artist"], {})
        self.assertEqual(mem["bandit"]["song"], {})

    # --- Test 5 & 11: Idempotency, revision, full audit traceability & historical correction ---
    def test_05_and_11_feedback_idempotency_traceability_and_correction(self):
        s1 = _song(401, "Melodic Track", "Artist M", "Alb M")
        self._register(s1)
        self.wiki_map[401] = _wiki(styles=["嘻哈说唱-旋律说唱"], tags=["抓耳"], language="国语", bpm=96)

        first = self.s.record_recommendation_feedback({
            "song_id": 401, "rating": 5, "reason_tags": ["抓耳", "旋律说唱"],
            "scope": "full", "note": "Instant repeat",
            "batch_id": "2026-12-04-b1", "request_id": "req_abc123", "impression_id": "imp_xyz789",
            "source_agent": "chatgpt", "source_channel": "similar",
        })
        self.assertEqual(first["status"], "recorded")
        fb_id = first["feedback_id"]
        self.assertIsInstance(fb_id, int)

        # Replaying identical batch_id -> duplicate_skipped, zero double-counting!
        dup = self.s.record_recommendation_feedback({
            "song_id": 401, "rating": 5, "reason_tags": ["抓耳", "旋律说唱"],
            "batch_id": "2026-12-04-b1",
        })
        self.assertEqual(dup["status"], "duplicate_skipped")
        self.assertEqual(dup["feedback_id"], fb_id)

        # Traceable via get_feedback_history with full audit columns!
        fh = self.s.get_feedback_history({"source_agent": "chatgpt", "request_id": "req_abc123"})
        self.assertEqual(fh["total"], 1)
        row = fh["items"][0]
        self.assertEqual(row["feedback_id"], fb_id)
        self.assertEqual(row["request_id"], "req_abc123")
        self.assertEqual(row["impression_id"], "imp_xyz789")
        self.assertEqual(row["source_agent"], "chatgpt")
        self.assertEqual(row["source_channel"], "similar")
        self.assertEqual(row["event_origin"], "user_explicit")

        # Historical correction reverses weight & rebuilds bandit deterministically!
        corr = self.s.record_recommendation_feedback({
            "correct_feedback_id": fb_id, "rating": 2, "scope": "song", "note": "Actually mistyped rating",
        })
        self.assertEqual(corr["status"], "corrected")
        self.assertEqual(corr["action"], "dislike")
        mem = self.s.MUSIC_STATE.recommendation_memory(self.uid)
        self.assertLess(mem["bandit"]["song"]["401"]["affinity"], 0.0)
        # Because scope was corrected to 'song', artist affinity must be reset to clean neutral (not positive)!
        self.assertNotIn("artist m", mem["bandit"]["artist"])

        # Historical deletion cleanly removes row & zeroes bandit!
        deleted = self.s.record_recommendation_feedback({"correct_feedback_id": fb_id, "delete": True})
        self.assertEqual(deleted["status"], "deleted")
        self.assertEqual(self.s.get_feedback_history({"song_id": 401})["total"], 0)
        self.assertEqual(self.s.MUSIC_STATE.recommendation_memory(self.uid)["bandit"]["song"], {})

    # --- Test 6 & 7: Dry-run isolation AND 6-stage exposure lifecycle linkage ---
    def test_06_and_07_dry_run_isolation_and_full_exposure_lifecycle(self):
        songs = [_song(500 + i, f"Track {i}", f"Art {i}", f"Alb {i}") for i in range(6)]
        self._register(*songs)
        self.daily_songs = songs

        # 1. Dry run (track_impressions=False): ZERO rows written to batches, exposure_events, impressions, entities!
        dry = self.s.recommend_music({"limit": 3, "track_impressions": False, "wildcard_slots": 0})
        self.assertEqual(dry["impressions_recorded"], 0)
        self.assertFalse(os.path.exists(self.state_path))

        # 2. Live run (track_impressions=True): records delivered + candidate stages with unique IDs!
        live = self.s.recommend_music({
            "limit": 3, "candidate_pool_size": 2, "wildcard_slots": 0,
            "track_impressions": True, "source_agent": "muse",
        })
        self.assertEqual(live["impressions_recorded"], 3)
        req_id = live["request_id"]
        first_rec = live["recommendations"][0]
        imp_id = first_rec["impression_id"]
        sid = first_rec["id"]

        # Verify delivered vs candidate stage separation in ledger
        hist_delivered = self.s.get_recommendation_history({"request_id": req_id})
        self.assertEqual(hist_delivered["total"], 3)
        self.assertTrue(all(e["stage"] == "delivered" for e in hist_delivered["exposures"]))
        hist_all = self.s.get_recommendation_history({"request_id": req_id, "include_candidates": True})
        self.assertEqual(hist_all["total"], 5)
        stages = {e["stage"] for e in hist_all["exposures"]}
        self.assertEqual(stages, {"delivered", "candidate"})

        # Advance lifecycle: delivered -> impression -> played -> feedback!
        self.s.record_recommendation_feedback({
            "song_id": sid, "action": "impression", "request_id": req_id, "impression_id": imp_id,
        })
        h_imp = self.s.get_recommendation_history({"request_id": req_id, "song_id": sid})
        self.assertEqual(h_imp["exposures"][0]["stage"], "impression")

        self.s.record_recommendation_feedback({
            "song_id": sid, "action": "audition", "request_id": req_id, "impression_id": imp_id,
        })
        h_play = self.s.get_recommendation_history({"request_id": req_id, "song_id": sid})
        self.assertEqual(h_play["exposures"][0]["stage"], "played")
        self.assertTrue(h_play["exposures"][0]["played"])

        # Unrated filter still finds it before explicit feedback!
        unrated = self.s.get_recommendation_history({"request_id": req_id, "unrated_only": True})
        self.assertEqual(unrated["total"], 3)

        # Submit explicit feedback linked to impression_id -> stage advances to 'feedback' & drops from unrated!
        self.s.record_recommendation_feedback({
            "song_id": sid, "rating": 4, "request_id": req_id, "impression_id": imp_id, "source_agent": "muse",
        })
        h_fb = self.s.get_recommendation_history({"request_id": req_id, "song_id": sid})
        self.assertEqual(h_fb["exposures"][0]["stage"], "feedback")
        self.assertEqual(len(h_fb["exposures"][0]["feedback"]), 1)
        unrated_after = self.s.get_recommendation_history({"request_id": req_id, "unrated_only": True})
        self.assertEqual(unrated_after["total"], 2)

        # get_candidate_evidence retrieves stored retrieval_evidence for that request_id!
        ce = self.s.get_candidate_evidence({"song_id": sid, "request_id": req_id})
        self.assertEqual(len(ce["items"]), 1)
        self.assertGreater(len(ce["items"][0]["retrieval_evidence"]), 0)

    # --- Test 8: Playback vs explicit separation + honest session analysis ---
    def test_08_playback_vs_explicit_separation_and_listening_sessions(self):
        now = time.time()
        s_rnb1 = _song(601, "R&B 1", "R1", "A1", dt=200000)
        s_rnb2 = _song(602, "R&B 2", "R2", "A2", dt=210000)
        s_emo1 = _song(603, "Emo 1", "E1", "A3", dt=195000)
        s_emo2 = _song(604, "Emo 2", "E2", "A4", dt=185000)
        s_unplayed = _song(605, "Never Played", "U1", "A5", dt=200000)
        self._register(s_rnb1, s_rnb2, s_emo1, s_emo2, s_unplayed)
        self.wiki_map = {
            601: _wiki(styles=["R&B"], tags=["夜晚"]),
            602: _wiki(styles=["R&B"], tags=["放松"]),
            603: _wiki(styles=["摇滚-情绪摇滚"], tags=["伤感"]),
            604: _wiki(styles=["摇滚-情绪摇滚"], tags=["伤感"]),
        }

        # NetEase recent_plays snapshots (no real play duration!) + one measured local skip event!
        self.recent = [
            {"playTime": int((now - 900) * 1000), "data": s_rnb1},
            {"playTime": int((now - 700) * 1000), "data": s_rnb2},
            {"playTime": int((now - 500) * 1000), "data": s_emo1},
            {"playTime": int((now - 300) * 1000), "data": s_emo2},
        ]
        # Measured local playback for 601 (completed 180s) & 602 (early skip 8s)
        self.s.MUSIC_STATE.record_play(self.uid, "ev1", 601, now - 890, 180.0)
        self.s.MUSIC_STATE.record_play(self.uid, "ev2", 602, now - 695, 8.0)

        sess_res = self.s.get_listening_sessions({"limit": 5})
        self.assertEqual(sess_res["total"], 1)
        sess = sess_res["sessions"][0]
        self.assertEqual(sess["track_count"], 4)
        self.assertEqual(sess["measured_count"], 2)
        # Detects in-session style shift from R&B -> 摇滚!
        self.assertIsNotNone(sess["style_transition"])
        self.assertTrue(sess["style_transition"]["detected"])
        self.assertEqual(sess["style_transition"]["from_style"], "R&B")
        self.assertEqual(sess["style_transition"]["to_style"], "摇滚")

        ev_by_sid = {e["song_id"]: e for e in sess["events"]}
        # Measured events have real actual_play_duration & skip_status:
        self.assertEqual(ev_by_sid[601]["actual_play_duration"], 180.0)
        self.assertEqual(ev_by_sid[601]["skip_status"], "completed")
        self.assertEqual(ev_by_sid[602]["actual_play_duration"], 8.0)
        self.assertEqual(ev_by_sid[602]["skip_status"], "early_skip")
        # NetEase snapshots NEVER fabricate duration or skip status!
        self.assertIsNone(ev_by_sid[603]["actual_play_duration"])
        self.assertIsNone(ev_by_sid[603]["completion_ratio"])
        self.assertEqual(ev_by_sid[603]["skip_status"], "unknown")

        # Unplayed track shown 5 times 5 days ago MUST NEVER generate negative bandit weight!
        self.s.MUSIC_STATE.record_impressions(self.uid, [{"id": 605, "artist_list": ["U1"], "styles": ["爵士"]}], now=now - 5 * 86400)
        with self.s.MUSIC_STATE.connect() as conn:
            conn.execute("UPDATE rec_impressions SET shown_count = 5 WHERE owner = ? AND song_id = '605'", (str(self.uid),))
        upd = self.s.MUSIC_STATE.reconcile_implicit_conversions(self.uid, set(), now=now)
        self.assertEqual(upd["ignored_songs"], [])
        self.assertNotIn("605", self.s.MUSIC_STATE.recommendation_memory(self.uid)["bandit"]["song"])

    # --- Test 9: Never fabricate missing audio features or ISRC ---
    def test_09_no_fabricated_audio_features_or_isrc(self):
        bare_song = _song(701, "Mystery Track", "Unknown Art", "Unknown Alb")
        feats_empty = extract_music_features({}, bare_song, now=1700000000.0)
        for key in ("tempo", "energy", "valence", "danceability", "acousticness", "instrumentalness",
                    "loudness", "mood", "genre", "subgenre", "language", "instrumentation"):
            self.assertIsNone(feats_empty[key], f"Expected {key} to be None when metadata is absent")

        # With NetEase wiki tags + BPM: provider fields marked netease_wiki, heuristics explicitly marked inferred_from_tags*!
        feats_rich = extract_music_features(
            _wiki(styles=["民谣-城市民谣"], tags=["安静", "治愈"], language="华语", bpm=82),
            bare_song, now=1700000000.0,
        )
        self.assertEqual(feats_rich["tempo"]["source"], "netease_wiki")
        self.assertEqual(feats_rich["tempo"]["value"], 82)
        self.assertIsNone(feats_rich["loudness"])
        self.assertTrue(feats_rich["energy"]["source"].startswith("inferred_from_"))
        self.assertLess(feats_rich["energy"]["confidence"], 0.5)
        self.assertTrue(feats_rich["valence"]["source"].startswith("inferred_from_"))

        self._register(bare_song)
        ce = self.s.get_candidate_evidence({"song_id": 701})
        self.assertIsNone(ce["items"][0]["song"]["isrc"])

    # --- Test 10: Top-K & full-matrix candidate relations ---
    def test_10_candidate_relations_topk_and_full_matrix(self):
        s1 = _song(801, "Anchor Song", "Band X", "Album One", 2020)
        s2 = _song(802, "Same Album Cut", "Band X", "Album One", 2020)
        s3 = _song(803, "Adjacent Genre", "Band Y", "Album Two", 2021)
        s4 = _song(804, "Different Vibe", "DJ Z", "Club Mix", 2022)
        s5 = _song(805, "Anchor Song (Live)", "Band X", "Live Album", 2023)
        self._register(s1, s2, s3, s4, s5)
        self.wiki_map = {
            801: _wiki(styles=["摇滚-独立摇滚"], tags=["伤感"], language="英语", bpm=118),
            802: _wiki(styles=["摇滚-独立摇滚"], tags=["伤感"], language="英语", bpm=120),
            803: _wiki(styles=["摇滚-后摇"], tags=["伤感"], language="英语", bpm=115),
            804: _wiki(styles=["电子-House"], tags=["兴奋"], language="英语", bpm=128),
            805: _wiki(styles=["摇滚-独立摇滚"], tags=["伤感"], language="英语", bpm=118),
        }

        topk = self.s.get_candidate_relations({"song_ids": [801, 802, 803, 804, 805], "top_k": 2})
        self.assertEqual(topk["song_count"], 5)
        self.assertLessEqual(len(topk["relations_by_song"]["801"]), 2)
        top_rels_801 = {r["song_id"]: set(r["relations"]) for r in topk["relations_by_song"]["801"]}
        # 805 shares canonical_id with 801 -> recording_version detected; 802 shares artist+album!
        self.assertIn(805, top_rels_801)
        self.assertIn("recording_version", top_rels_801[805])
        self.assertIn(802, top_rels_801)
        self.assertTrue({"same_artist", "same_album", "same_subgenre"}.issubset(top_rels_801[802]))

        full = self.s.get_candidate_relations({"song_ids": [801, 802, 803, 804, 805], "full_matrix": True})
        self.assertGreaterEqual(len(full["relations_by_song"]["801"]), 3)
        self.assertIn("intra_list_diversity", full["summary"])
        self.assertIn("Band X", full["summary"]["repeated_artists"])

    # --- Test 12: Legacy compatibility, permissions, and legacy SQLite migration ---
    def test_12_legacy_compatibility_permissions_and_sqlite_migration(self):
        # 1. All 7 new tools registered, read-only, and TOOLS == TOOL_DISPATCH (83 tools).
        new_tools = {
            "get_candidate_evidence", "get_listening_evidence", "get_recommendation_history",
            "get_feedback_history", "get_listening_sessions", "get_candidate_relations",
            "get_user_taste_profile",
        }
        tool_names = {t["name"] for t in self.s.TOOLS}
        self.assertEqual(tool_names, set(self.s.TOOL_DISPATCH))
        self.assertTrue(new_tools.issubset(tool_names))
        self.assertEqual(len(self.s.TOOLS), 83)
        self.assertTrue(new_tools.isdisjoint(self.s.WRITE_TOOLS))

        read_scope = {"kind": "oauth", "scopes": ["netease.read"]}
        for name in new_tools:
            self.assertTrue(self.s.tool_allowed(name, read_scope), f"{name} must be allowed in read-only scope")

        # 2. Legacy v4.5.1 database (without new columns or new tables) migrates cleanly preserving all rows!
        legacy_path = os.path.join(self.tmpdir.name, "legacy-v45.sqlite")
        with closing(sqlite3.connect(legacy_path)) as conn, conn:
            conn.executescript("""
                CREATE TABLE rec_feedback (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    owner TEXT NOT NULL, created_at REAL NOT NULL, action TEXT NOT NULL,
                    song_id TEXT, artist TEXT, style TEXT, mood TEXT, language TEXT, decade TEXT,
                    source TEXT, weight REAL NOT NULL, note TEXT, rating INTEGER, reason_tags TEXT,
                    scope TEXT, origin TEXT NOT NULL DEFAULT 'explicit',
                    artists_json TEXT, styles_json TEXT, moods_json TEXT, sources_json TEXT,
                    explicit_dims_json TEXT, idempotency_key TEXT
                );
                CREATE TABLE rec_impressions (
                    owner TEXT NOT NULL, song_id TEXT NOT NULL, last_shown_at REAL NOT NULL,
                    shown_count INTEGER NOT NULL DEFAULT 1, sources TEXT NOT NULL DEFAULT '[]',
                    artists TEXT NOT NULL DEFAULT '[]', styles TEXT NOT NULL DEFAULT '[]',
                    moods TEXT NOT NULL DEFAULT '[]', language TEXT, decade TEXT,
                    converted INTEGER NOT NULL DEFAULT 0, exposure_kind TEXT NOT NULL DEFAULT 'primary',
                    PRIMARY KEY (owner, song_id)
                );
                INSERT INTO rec_feedback (owner, created_at, action, song_id, artist, weight, origin)
                VALUES ('1001', 1700000000.0, 'love', '999', 'Legacy Artist', 1.6, 'explicit');
                INSERT INTO rec_impressions (owner, song_id, last_shown_at, shown_count, converted)
                VALUES ('1001', '999', 1700000000.0, 2, 1);
            """)
        migrated = MusicState(legacy_path)
        with migrated.connect() as conn:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            self.assertTrue({"rec_batches", "rec_exposure_events", "song_entities", "listening_sessions"}.issubset(tables))
            fb_cols = {r[1] for r in conn.execute("PRAGMA table_info(rec_feedback)").fetchall()}
            self.assertTrue({"request_id", "impression_id", "source_agent", "source_channel", "event_origin"}.issubset(fb_cols))
        # Legacy data fully preserved & queryable!
        fh = migrated.get_feedback_history(1001)
        self.assertEqual(fh["total"], 1)
        self.assertEqual(fh["items"][0]["song_id"], 999)
        self.assertEqual(fh["items"][0]["event_origin"], "user_explicit")

    # --- Test 13: Offline 11-metric eval, variant comparison, and deterministic v3 vs v4 A/B benchmark ---
    def test_13_offline_eval_variant_comparison_and_ab_benchmark(self):
        songs = [_song(900 + i, f"Bench {i}", f"Artist {i % 4}", f"Album {i}") for i in range(12)]
        self._register(*songs)
        self.wiki_map = {
            900 + i: _wiki(
                styles=(["嘻哈说唱-旋律说唱"] if i < 6 else ["摇滚-独立摇滚"]),
                tags=(["放松"] if i % 2 == 0 else ["伤感"]),
                language="国语" if i < 6 else "英语",
                bpm=88 + i * 5,
            )
            for i in range(12)
        }
        self.daily_songs = songs

        # Record two real strategy-variant batches (mcp_raw vs llm_curated) + explicit & implicit feedback!
        raw_batch = self.s.recommend_music({"limit": 5, "wildcard_slots": 0, "strategy_variant": "mcp_raw"})
        llm_batch = self.s.recommend_music({
            "limit": 5, "wildcard_slots": 0, "strategy_variant": "llm_curated",
            "styles": ["嘻哈说唱-旋律说唱"], "tempo_range": [85, 110],
            "exclude_recent_exposures": True,
        })
        self.s.record_recommendation_feedback({
            "request_id": raw_batch["request_id"],
            "items": [
                {"song_id": raw_batch["song_ids"][0], "rating": 2},
                {"song_id": raw_batch["song_ids"][1], "rating": 4},
            ],
        })
        if llm_batch["song_ids"]:
            self.s.record_recommendation_feedback({
                "request_id": llm_batch["request_id"],
                "items": [{"song_id": llm_batch["song_ids"][0], "rating": 5}],
            })

        report = evaluate_offline_history(self.s.MUSIC_STATE, self.uid)
        required_metrics = {
            "precision_at_10", "ndcg_at_10", "recall_at_k", "novelty", "catalog_coverage",
            "intra_list_diversity", "duplicate_rate", "repeat_exposure_rate",
            "negative_feedback_rate", "skip_rate", "save_rate",
        }
        self.assertEqual(set(report["metrics"].keys()), required_metrics)
        self.assertIn("mcp_raw", report["strategy_variant_comparison"])
        self.assertEqual(report["strategy_variant_comparison"]["mcp_raw"]["positive_rate"], 0.5)
        if llm_batch["song_ids"]:
            self.assertIn("llm_curated", report["strategy_variant_comparison"])
            self.assertEqual(report["strategy_variant_comparison"]["llm_curated"]["positive_rate"], 1.0)

        # Deterministic A/B benchmark on clean state (no contradictory feedback from variant test above):
        saved_state = self.s.MUSIC_STATE
        self.s.MUSIC_STATE = MusicState(os.path.join(self.tmpdir.name, "clean-ab.sqlite"))
        try:
            target_positives = {900, 901, 902, 903, 904}
            target_negatives = {908, 909, 910, 911}
            baseline_list = self.s.recommend_music({"limit": 6, "wildcard_slots": 0, "track_impressions": False})["recommendations"]
            v4_list = self.s.recommend_music({
                "limit": 6, "wildcard_slots": 0, "track_impressions": False,
                "styles": ["嘻哈说唱-旋律说唱"], "tempo_range": [85, 112],
            })["recommendations"]
        finally:
            self.s.MUSIC_STATE = saved_state
        ab = compare_ab_runs(
            baseline_name="v3_unconstrained", baseline_items=baseline_list,
            candidate_name="v4_steered_constraints", candidate_items=v4_list,
            positive_ids=target_positives, negative_ids=target_negatives,
            catalog_size=len(songs), k=6,
        )
        self.assertGreaterEqual(ab["candidate"]["metrics"]["precision_at_10"], ab["baseline"]["metrics"]["precision_at_10"])
        self.assertLessEqual(ab["candidate"]["metrics"]["negative_feedback_rate"], ab["baseline"]["metrics"]["negative_feedback_rate"])
        self.assertEqual(ab["candidate"]["metrics"]["duplicate_rate"], 0.0)

        # get_user_taste_profile exposes offline_evaluation cleanly!
        prof = self.s.get_user_taste_profile({"include_offline_eval": True})
        self.assertIn("offline_evaluation", prof)
        self.assertEqual(set(prof["offline_evaluation"]["metrics"].keys()), required_metrics)

    # --- Test 14: Pagination, payload size budgets (compact < standard < verbose), and performance ---
    def test_14_pagination_payload_budgets_and_latency(self):
        songs = [_song(1000 + i, f"Perf Track {i}", f"Perf Art {i}", f"Perf Alb {i}") for i in range(25)]
        self._register(*songs)
        self.daily_songs = songs
        self.wiki_map = {
            1000 + i: _wiki(styles=["流行" if i % 2 == 0 else "爵士"], tags=["夜晚", "治愈"], language="华语", bpm=90 + i)
            for i in range(25)
        }

        t0 = time.perf_counter()
        c_out = self.s.recommend_music({"limit": 10, "evidence_level": "compact", "wildcard_slots": 0, "track_impressions": False})
        t_compact = (time.perf_counter() - t0) * 1000.0

        t1 = time.perf_counter()
        s_out = self.s.recommend_music({"limit": 10, "evidence_level": "standard", "wildcard_slots": 0, "track_impressions": False})
        t_standard = (time.perf_counter() - t1) * 1000.0

        t2 = time.perf_counter()
        v_out = self.s.recommend_music({"limit": 10, "evidence_level": "verbose", "wildcard_slots": 0, "track_impressions": False})
        t_verbose = (time.perf_counter() - t2) * 1000.0

        size_c = len(json.dumps(c_out, ensure_ascii=False).encode("utf-8"))
        size_s = len(json.dumps(s_out, ensure_ascii=False).encode("utf-8"))
        size_v = len(json.dumps(v_out, ensure_ascii=False).encode("utf-8"))

        # Strict payload layering: compact < standard < verbose!
        self.assertLess(size_c, size_s)
        self.assertLess(size_s, size_v)
        # Compact omits relations & full candidate_pool evidence; verbose includes full_candidate_relations!
        self.assertNotIn("candidate_relations_summary", c_out)
        self.assertIn("candidate_relations_summary", s_out)
        self.assertNotIn("full_candidate_relations", s_out)
        self.assertIn("full_candidate_relations", v_out)
        # Local in-memory scoring latency must stay well below 250ms!
        self.assertLess(t_compact, 250.0)
        self.assertLess(t_standard, 250.0)
        self.assertLess(t_verbose, 300.0)

        # Pagination test on get_feedback_history & get_recommendation_history!
        for i in range(5):
            self.s.record_recommendation_feedback({"song_id": 1000 + i, "rating": 4, "idempotency_key": f"pg-{i}"})
        p1 = self.s.get_feedback_history({"limit": 2, "offset": 0})
        self.assertEqual(len(p1["items"]), 2)
        self.assertEqual(p1["total"], 5)
        self.assertTrue(p1["has_more"])
        self.assertEqual(p1["next_offset"], 2)
        p2 = self.s.get_feedback_history({"limit": 2, "offset": p1["next_offset"]})
        self.assertEqual(len(p2["items"]), 2)
        self.assertTrue(p2["has_more"])
        self.assertEqual(p2["next_offset"], 4)
        p3 = self.s.get_feedback_history({"limit": 2, "offset": p2["next_offset"]})
        self.assertEqual(len(p3["items"]), 1)
        self.assertFalse(p3["has_more"])
        self.assertIsNone(p3["next_offset"])
        seen_ids = {r["feedback_id"] for r in (p1["items"] + p2["items"] + p3["items"])}
        self.assertEqual(len(seen_ids), 5)

    # --- Test 15 (P0): Rigorous unheard negative confidence, ISRC, instrumental, incomplete coverage & external visibility ---
    def test_15_p0_listening_confidence_semantics_all_8_scenarios(self):
        heard_studio = _song(1201, "Better Half", "The Get Up Kids", "Guilt Show", 2004)
        heard_studio["isrc"] = "USVGR0400101"
        cand_same_isrc = _song(1202, "Different Title Same Recording", "Other Credit", "Comp", 2008)
        cand_same_isrc["isrc"] = "USVGR0400101"
        cand_live = _song(1203, "Better Half (Live)", "The Get Up Kids", "Live LP", 2012)
        cand_inst = _song(1204, "Better Half (Instrumental)", "The Get Up Kids", "Singles", 2004)
        cand_same_title_diff_art = _song(1205, "Better Half", "Totally Other Band", "Other LP", 2023)
        cand_clean_unheard = _song(1206, "Brand New Unique Song", "Fresh Artist", "Fresh LP", 2024)

        idx = build_history_index(
            self.s._CORE_REF,
            weekly_songs={1201: heard_studio}, weekly_counts={1201: 4},
            all_songs={}, all_counts={}, recent_records=[], liked_ids=[], liked_details={},
            owned_songs={}, owned_song_playlists={},
        )
        full_cov = {
            "netease_weekly": True, "netease_all_time": True, "liked_songs": True,
            "recent_plays": True, "owned_playlists": True, "local_host_history": True,
        }
        partial_cov = {
            "netease_weekly": True, "netease_all_time": False, "liked_songs": False,
            "recent_plays": False, "owned_playlists": False, "local_host_history": False,
        }

        # 1. Exact ID
        e_exact = evaluate_listening_evidence(self.s._CORE_REF, heard_studio, history_index=idx, search_coverage=full_cov)
        self.assertEqual(e_exact["match_status"], "exact_id")
        self.assertEqual(e_exact["match_confidence"], 1.0)
        self.assertIsNone(e_exact["negative_match_confidence"])

        # 2. Different ID, same ISRC
        e_isrc = evaluate_listening_evidence(self.s._CORE_REF, cand_same_isrc, history_index=idx, search_coverage=full_cov)
        self.assertEqual(e_isrc["match_status"], "isrc_match")
        self.assertEqual(e_isrc["match_confidence"], 0.99)
        self.assertEqual(e_isrc["matched_song_id"], 1201)

        # 3 & 5. Live vs Studio
        e_live = evaluate_listening_evidence(self.s._CORE_REF, cand_live, history_index=idx, search_coverage=full_cov)
        self.assertEqual(e_live["match_status"], "version_match")
        self.assertFalse(e_live["version_consistent"])

        # 6. Original vs Instrumental
        e_inst = evaluate_listening_evidence(self.s._CORE_REF, cand_inst, history_index=idx, search_coverage=full_cov)
        self.assertEqual(e_inst["match_status"], "version_match")
        self.assertFalse(e_inst["version_consistent"])
        self.assertIn("studio_vs_instrumental", e_inst["match_method"])

        # 4. Same title, different artist -> unheard, match_confidence=None, surfaces unresolved_match_candidates!
        e_diff = evaluate_listening_evidence(self.s._CORE_REF, cand_same_title_diff_art, history_index=idx, search_coverage=full_cov)
        self.assertEqual(e_diff["match_status"], "unheard")
        self.assertIsNone(e_diff["match_confidence"])
        self.assertEqual(len(e_diff["unresolved_match_candidates"]), 1)
        self.assertEqual(e_diff["unresolved_match_candidates"][0]["song_id"], 1201)
        self.assertEqual(e_diff["unresolved_match_candidates"][0]["reason"], "same_title_different_artist")

        # 7 & 8. External players invisible (negative_match_confidence NEVER 1.0!) + incomplete coverage lowers confidence!
        e_full_unheard = evaluate_listening_evidence(self.s._CORE_REF, cand_clean_unheard, history_index=idx, search_coverage=full_cov)
        e_part_unheard = evaluate_listening_evidence(self.s._CORE_REF, cand_clean_unheard, history_index=idx, search_coverage=partial_cov)
        self.assertIsNone(e_full_unheard["match_confidence"])
        self.assertFalse(e_full_unheard["search_coverage"]["external_players_visible"])
        self.assertLessEqual(e_full_unheard["negative_match_confidence"], 0.92)
        self.assertLess(e_part_unheard["negative_match_confidence"], e_full_unheard["negative_match_confidence"])
        self.assertLess(e_diff["negative_match_confidence"], e_full_unheard["negative_match_confidence"])
        self.assertEqual(e_part_unheard["searched_sources"], ["netease_weekly"])

    # --- Test 16: Version tag classification regression (Album Version != edit!) ---
    def test_16_version_tag_album_version_is_studio_not_edit(self):
        self.assertEqual(detect_version_tag("Put A Little Umph In It (Album Version)"), "studio")
        self.assertEqual(detect_version_tag("Hit Song (Single Version)"), "studio")
        self.assertEqual(detect_version_tag("某首歌 (完整版)"), "studio")
        self.assertEqual(detect_version_tag("Put A Little Umph In It (Radio Edit)"), "edit")
        self.assertEqual(detect_version_tag("Track (Single Edit)"), "edit")
        self.assertEqual(detect_version_tag("Track (Live at Budokan)"), "live")
        self.assertEqual(detect_version_tag("Track - 2020 Remastered"), "remaster")
        self.assertEqual(detect_version_tag("Track (伴奏)"), "instrumental")

    # --- Test 17 (P1): Music features trust tiers & reserved null perceptual acoustic slots ---
    def test_17_music_features_trust_tiers_and_perceptual_slots(self):
        song = _song(1301, "Fast Clean Track", "Art", "Alb")
        feats = extract_music_features(_wiki(styles=["R&B"], tags=["活力", "浪漫"], language="英语", bpm=118), song)
        self.assertEqual(feats["tempo"]["trust_tier"], "medium")
        self.assertEqual(feats["genre"]["trust_tier"], "medium")
        self.assertEqual(feats["energy"]["trust_tier"], "low")
        self.assertEqual(feats["valence"]["trust_tier"], "low")
        self.assertEqual(feats["danceability"]["trust_tier"], "low")
        # Perceptual loudness/harshness slots MUST remain None when no real DSP exists!
        for slot in ("loudness", "perceived_loudness", "arrangement_density", "dynamic_range", "timbral_intensity"):
            self.assertIn(slot, feats)
            self.assertIsNone(feats[slot])

    # --- Test 18 (P1): 6-state fatigue differentiation, cross-batch exclude_recent_exposures, repeat breakdown ---
    def test_18_fatigue_states_cross_batch_dedupe_and_repeat_breakdown(self):
        now = time.time()
        f_unrated = _fatigue_penalty({"last_shown_at": now - 3600, "shown_count": 2, "converted": 0}, now)
        f_audited = _fatigue_penalty({"last_shown_at": now - 3600, "shown_count": 2, "converted": 2}, now)
        f_liked_recent = _fatigue_penalty({"last_shown_at": now - 3600, "shown_count": 2, "converted": 1}, now)
        f_liked_old = _fatigue_penalty({"last_shown_at": now - 24 * 3600, "shown_count": 2, "converted": 1}, now)
        f_disliked = _fatigue_penalty({"last_shown_at": now - 3600, "shown_count": 2, "converted": -1}, now)

        self.assertGreater(f_unrated, f_audited)
        self.assertGreater(f_audited, f_liked_recent)
        self.assertEqual(f_liked_old, 0.0)
        self.assertGreater(f_disliked, f_unrated)

        # Cross-batch exclude_recent_exposures removes recently delivered unrated songs cleanly!
        songs = [_song(1400 + i, f"Batch Song {i}", f"BArt {i}", f"BAlb {i}") for i in range(8)]
        self._register(*songs)
        self.daily_songs = songs
        b1 = self.s.recommend_music({"limit": 3, "wildcard_slots": 0, "track_impressions": True})
        b2 = self.s.recommend_music({
            "limit": 3, "wildcard_slots": 0, "track_impressions": False,
            "exclude_recent_exposures": True,
        })
        self.assertTrue(set(b1["song_ids"]).isdisjoint(set(b2["song_ids"])))
        self.assertEqual(b2["filtered"]["recent_exposures"], 3)

        # Check recommendation_batch_id lookup on get_candidate_evidence & get_candidate_relations!
        batch_id = b1["recommendation_batch_id"]
        ce_b = self.s.get_candidate_evidence({"recommendation_batch_id": batch_id})
        self.assertEqual(len(ce_b["items"]), len(b1["recommendations"]) + len(b1["candidate_pool"]))
        cr_b = self.s.get_candidate_relations({"recommendation_batch_id": batch_id, "top_k": 2})
        self.assertGreaterEqual(cr_b["song_count"], 3)

        # Repeat exposure breakdown + explicit denominator definitions in offline eval!
        self.s.record_recommendation_feedback({"song_id": b1["song_ids"][0], "rating": 3})  # neutral 'okay'
        self.s.record_recommendation_feedback({"song_id": b1["song_ids"][1], "rating": 5})  # positive
        report = evaluate_offline_history(self.s.MUSIC_STATE, self.uid)
        self.assertIn("repeat_exposure_breakdown", report)
        self.assertIn("stage_distribution", report)
        self.assertIn("definitions", report["explicit_summary"])
        self.assertEqual(report["explicit_summary"]["hit_rate"], 1.0)  # 1/(1+0)
        self.assertEqual(report["explicit_summary"]["hit_rate_of_all_explicit"], 0.5)  # 1/2 including neutral

    # --- Test 19 (P1): 4-arm controlled experiment evaluator & insufficient_samples guard ---
    def test_19_four_arm_experiment_and_insufficient_sample_guard(self):
        items_a = [{"id": i, "artist_list": [f"A{i}"], "metadata": {"styles": ["流行"]}} for i in (1, 2, 3, 4)]
        items_b = [{"id": i, "artist_list": [f"A{i}"], "metadata": {"styles": ["R&B"]}} for i in (3, 1, 2, 4)]
        res = evaluate_four_arm_experiment(
            {
                "A_v3_raw": {"items": items_a},
                "B_v4_raw": {"items": items_b},
                # C & D intentionally omitted (no fake LLM simulation!)
            },
            positive_ids={3, 1}, negative_ids={4}, catalog_size=10, k=4, min_rated_per_arm=20,
        )
        self.assertEqual(res["arms"]["A_v3_raw"]["sample_sufficiency"], "insufficient_samples")
        self.assertEqual(res["arms"]["B_v4_raw"]["sample_sufficiency"], "insufficient_samples")
        self.assertEqual(res["arms"]["C_v4_llm_reranked"]["status"], "pending_real_agent_output")
        self.assertEqual(res["arms"]["D_v4_llm_curated"]["status"], "pending_real_agent_output")
        self.assertGreater(res["comparisons"]["B_vs_A_pure_algorithm_delta"]["ndcg_at_10"], 0.0)
        self.assertIsNone(res["comparisons"]["C_vs_B_llm_rerank_delta"])

        # Experiment arm persistence works cleanly in SQLite!
        self.s.MUSIC_STATE.record_experiment_arm(
            self.uid, arm_id="arm_test_1", arm_type="llm_curated",
            final_song_ids=[3, 1], candidate_pool_ids=[1, 2, 3, 4],
            rejected=[{"song_id": 4, "reason": "Too nostalgic"}], source_agent="chatgpt",
        )
        saved_arms = self.s.MUSIC_STATE.list_experiment_arms(self.uid)
        self.assertEqual(len(saved_arms), 1)
        self.assertEqual(saved_arms[0]["source_agent"], "chatgpt")

    # --- Test 20 (P2): readOnlyHint truthfulness & compact 25-song triage budget ---
    def test_20_readonly_hint_truthfulness_and_compact_25_triage_budget(self):
        tools_by_name = {t["name"]: t for t in self.s.TOOLS}
        # recommend_music has default track_impressions=True (writes exposure ledger), so readOnlyHint must be False!
        self.assertFalse(tools_by_name["recommend_music"]["annotations"]["readOnlyHint"])
        # Yet it stays callable under netease.read (not in WRITE_TOOLS)!
        self.assertNotIn("recommend_music", self.s.WRITE_TOOLS)
        self.assertTrue(self.s.tool_allowed("recommend_music", {"kind": "oauth", "scopes": ["netease.read"]}))
        # All 7 pure query tools remain strictly readOnlyHint=True!
        for qtool in ("get_candidate_evidence", "get_listening_evidence", "get_recommendation_history",
                      "get_feedback_history", "get_listening_sessions", "get_candidate_relations",
                      "get_user_taste_profile"):
            self.assertTrue(tools_by_name[qtool]["annotations"]["readOnlyHint"])

        # Stage-1 compact triage with 25 songs stays compact (< 22 KB serialized)!
        songs = [_song(1500 + i, f"Triage {i}", f"TArt {i}", f"TAlb {i}") for i in range(28)]
        self._register(*songs)
        self.daily_songs = songs
        out25 = self.s.recommend_music({"limit": 25, "evidence_level": "compact", "wildcard_slots": 0, "track_impressions": False})
        self.assertEqual(len(out25["recommendations"]), 25)
        self.assertEqual(out25["candidate_pool"], [])
        size25 = len(json.dumps(out25, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        self.assertLess(size25, 22000)


if __name__ == "__main__":
    unittest.main()
