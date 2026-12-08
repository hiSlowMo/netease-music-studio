"""Tests for the Spotify-inspired, LLM-collaborative, self-evolving recommendation engine."""

import json
import os
import tempfile
import time
import unittest
from unittest.mock import patch

from helpers import load_server


def _song(song_id, name, artist, album="Alb", *, year=None, artist_id=None):
    ar = {"name": artist}
    if artist_id is not None:
        ar["id"] = artist_id
    al = {"name": album}
    if year is not None:
        al["publishTime"] = int(time.mktime((year, 6, 15, 0, 0, 0, 0, 0, 0)) * 1000)
    return {"id": song_id, "name": name, "ar": [ar], "al": al}


def _history_row(song_id, name, artist, plays):
    return {"playCount": plays, "song": _song(song_id, name, artist)}


def _wiki(styles=(), tags=(), language=None, bpm=None):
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


class AdaptiveRecommenderTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db_path = os.path.join(self.temp.name, "state.sqlite")
        self.s = load_server({"MCP_MUSIC_DB": self.db_path})
        self.s.get_uid = lambda: "1"
        self.s._lookup_uid = lambda: 1
        self.wiki_map = {}
        self.daily_songs = []
        self.similar_map = {}
        self.radar_songs = []
        self.fm_songs = []
        self.catalog = {}
        self.weekly = [_history_row(10, "Seed Song", "Anchor", 15)]
        self.all_time = [_history_row(10, "Seed Song", "Anchor", 40)]
        self.liked = [12]
        self.recent = []

        self.s.netease_eapi = lambda path, payload: self.wiki_map.get(int(payload["songId"]), {"code": 404})
        self.s.netease_weapi = lambda path, payload=None: {
            "code": 200, "weekData": self.weekly, "allData": self.all_time,
        }

        def fake_read_call(path, payload=None, **kwargs):
            if "play-record/song/list" in path or "recent/song" in path:
                return {"code": 200, "data": {"list": self.recent}}
            if "radio/get" in path:
                return {"code": 200, "data": self.fm_songs} if self.fm_songs else {"code": 404}
            return {"code": 404}

        def fake_request(path, data=None, method="POST"):
            if "song/like/get" in path:
                return {"code": 200, "ids": list(self.liked)}
            if "recommend/songs" in path:
                return {"code": 200, "data": {"dailySongs": list(self.daily_songs)}}
            if "simiSong" in path:
                sid = int(path.split("songid=")[1].split("&")[0])
                return {"code": 200, "songs": list(self.similar_map.get(sid, []))}
            if "v3/song/detail" in path:
                ids = [int(x["id"]) for x in json.loads(data["c"])]
                return {"code": 200, "songs": [self.catalog[i] for i in ids if i in self.catalog]}
            if "playlist/detail" in path and self.radar_songs:
                return {"code": 200, "playlist": {"id": int(self.s.PRIVATE_RADAR_ID), "tracks": list(self.radar_songs)}}
            if "song/like?" in path:
                return {"code": 200}
            return {"code": 404}

        self.s.read_call = fake_read_call
        self.s.netease_request = fake_request

    def test_multi_source_co_occurrence_beats_single_channel(self):
        shared = _song(101, "Multi Hit", "FreshA", "AlbumA")
        single_sim = _song(102, "Single Sim", "FreshB", "AlbumB")
        single_daily = _song(103, "Single Daily", "FreshC", "AlbumC")
        self.daily_songs = [single_daily, shared]
        self.similar_map[10] = [single_sim, shared]
        self.radar_songs = [shared]
        self.fm_songs = [shared]

        out = self.s.recommend_music({"limit": 5})
        self.assertEqual(out["algorithm"], "adaptive-mmr-bandit-v4.3")
        self.assertEqual(out["server_version"], "5.2.2")
        self.assertEqual(out["song_ids"][0], 101)
        top = out["recommendations"][0]
        self.assertEqual(set(top["sources"]), {"daily", "similar", "private_radar", "personal_fm"})
        self.assertGreater(top["score_breakdown"]["co_occurrence"], 0.5)
        self.assertIn("多路共现", top["reason"])

    def test_steering_and_profile_metadata_rank_matching_tracks_first(self):
        match_track = _song(201, "Tokyo Rain", "Lamp", "For Lovers", year=1998)
        mismatch_track = _song(202, "Arena Anthem", "LoudBand", "Noise", year=2023)
        avoid_track = _song(203, "Avoided Song", "SkipMe", "SkipAlb", year=1998)
        self.daily_songs = [mismatch_track, avoid_track, match_track]
        self.wiki_map = {
            201: _wiki(styles=["爵士"], tags=["安静", "治愈"], language="日语", bpm=82),
            202: _wiki(styles=["摇滚"], tags=["激昂"], language="英语", bpm=150),
            203: _wiki(styles=["爵士"], tags=["安静"], language="日语", bpm=80),
        }

        out = self.s.recommend_music({
            "limit": 5,
            "moods": ["安静", "治愈"],
            "languages": ["日语"],
            "decades": ["1990s"],
            "tempo": "slow",
            "avoid_artists": ["SkipMe"],
        })
        # Matching slow 1990s Japanese track ranks #1; 150 BPM "激昂" English track is dropped by the quality floor!
        self.assertEqual(out["song_ids"], [201])
        self.assertEqual(out["filtered"]["avoided_artist"], 1)
        self.assertEqual(out["filtered"]["below_quality_floor"], 1)
        top = out["recommendations"][0]
        self.assertGreater(top["score_breakdown"]["profile_match"], 1.5)
        self.assertEqual(top["metadata"]["language"], "日语")
        self.assertEqual(top["metadata"]["bpm"], 82)
        self.assertEqual(top["metadata"]["decade"], "1990s")

    def test_mmr_diversity_prevents_artist_and_album_clumping(self):
        # 4 songs from the same artist/album at the top of similar, plus 2 diverse artists.
        self.similar_map[10] = [
            _song(301, "Track 1", "SameArtist", "SameAlbum"),
            _song(302, "Track 2", "SameArtist", "SameAlbum"),
            _song(303, "Track 3", "SameArtist", "SameAlbum"),
            _song(304, "Track 4", "SameArtist", "SameAlbum"),
            _song(305, "Diverse 1", "ArtistB", "AlbumB"),
            _song(306, "Diverse 2", "ArtistC", "AlbumC"),
        ]

        out = self.s.recommend_music({"limit": 4})
        artists = [item["artists"] for item in out["recommendations"]]
        # The top 3 slots should NOT be dominated by SameArtist consecutively.
        self.assertEqual(artists[:3].count("SameArtist"), 1)
        self.assertIn("ArtistB", artists[:3])
        self.assertIn("ArtistC", artists[:3])

    def test_llm_co_reasoning_candidates_pool_and_multi_seed(self):
        llm_new = _song(401, "Aruarian Dance", "Nujabes", "Samurai", year=2004)
        llm_heard = _song(10, "Seed Song", "Anchor", "Alb")
        self.catalog = {401: llm_new, 10: llm_heard, 50: _song(50, "Seed2", "B")}
        self.daily_songs = [_song(410 + i, f"Daily {i}", f"Art{i}", f"Alb{i}") for i in range(6)]
        self.similar_map[50] = [_song(420, "From Seed2", "ArtS2", "AlbS2")]
        self.wiki_map[401] = _wiki(styles=["爵士说唱"], tags=["放松", "治愈"], language="纯音乐", bpm=92)

        out = self.s.recommend_music({
            "limit": 3,
            "seed_song_ids": [50],
            "llm_candidates": [
                {"song_id": 401, "reason": "与 Nujabes 深夜氛围高度契合。", "confidence": 1.35},
                {"song_id": 10, "reason": "已听过应该被过滤。"},
            ],
            "candidate_pool_size": 4,
        })
        self.assertIn(401, out["song_ids"])
        self.assertNotIn(10, out["song_ids"])
        picked = next(item for item in out["recommendations"] if item["id"] == 401)
        self.assertEqual(picked["sources"], ["llm_candidate"])
        self.assertIn("Nujabes", picked["reason"])
        self.assertEqual(len(out["candidate_pool"]), 4)
        self.assertTrue(set(out["song_ids"]).isdisjoint({c["id"] for c in out["candidate_pool"]}))
        self.assertIn("co_reasoning_guide", out)
        self.assertIn("short_term_artists", out["taste_snapshot"])

    def test_evolving_feedback_bandit_blocks_and_time_decay(self):
        jazz_song = _song(501, "Midnight Sax", "JazzHero", "Blue")
        metal_song = _song(502, "Heavy Riff", "MetalGuy", "Iron")
        blocked_song = _song(503, "Blocked Artist Track", "NoThanks", "Skip")
        self.catalog = {501: jazz_song, 502: metal_song, 503: blocked_song}
        self.daily_songs = [metal_song, blocked_song, jazz_song]
        self.wiki_map = {
            501: _wiki(styles=["爵士"], tags=["安静"], language="纯音乐", bpm=85),
            502: _wiki(styles=["金属"], tags=["激昂"], language="英语", bpm=165),
            503: _wiki(styles=["流行"], tags=["快乐"]),
        }

        # Record positive feedback on jazz & negative on metal + block artist + freeform note.
        fb1 = self.s.record_recommendation_feedback({
            "action": "love", "styles": ["爵士"], "moods": ["安静"], "note": "深夜喜欢安静器乐爵士",
        })
        self.assertEqual(fb1["status"], "recorded")
        self.s.record_recommendation_feedback({"action": "dislike", "styles": ["金属"], "artist": "MetalGuy"})
        self.s.record_recommendation_feedback({"action": "block_artist", "artist": "NoThanks"})

        out = self.s.recommend_music({"limit": 5})
        self.assertEqual(out["song_ids"], [501, 502])
        self.assertEqual(out["filtered"]["blocked"], 1)
        self.assertGreater(out["recommendations"][0]["score_breakdown"]["learned_affinity"], 0)
        self.assertLess(out["recommendations"][1]["score_breakdown"]["learned_affinity"], 0)
        self.assertTrue(any("安静器乐爵士" in n["note"] for n in out["learned_preferences"]["recent_notes"]))

        # Inspect taste memory tool.
        mem = self.s.get_taste_memory({"top": 5})
        self.assertTrue(mem["owner_verified"])
        self.assertIn("nothanks", mem["blocked_artists"])
        self.assertTrue(any(row["name"] == "爵士" for row in mem["liked_styles"]))

        # Unblock restores the artist.
        self.s.record_recommendation_feedback({"action": "unblock", "artist": "NoThanks"})
        out_after = self.s.recommend_music({"limit": 5})
        self.assertIn(503, out_after["song_ids"])

        # Time decay: 180 days in the future, affinity should significantly decay toward 0.
        fresh_mem = self.s.MUSIC_STATE.recommendation_memory(1, now=time.time())
        future_mem = self.s.MUSIC_STATE.recommendation_memory(1, now=time.time() + 180 * 86400)
        self.assertLess(
            future_mem["bandit"]["style"]["爵士"]["affinity"],
            fresh_mem["bandit"]["style"]["爵士"]["affinity"] * 0.35,
        )

    def test_impression_fatigue_and_implicit_conversion_and_skip_learning(self):
        s1 = _song(601, "First Pick", "Artist1", "Alb1")
        s2 = _song(602, "Second Pick", "Artist2", "Alb2")
        s3 = _song(603, "Third Pick", "Artist3", "Alb3")
        self.daily_songs = [s1, s2, s3]
        self.wiki_map = {
            601: _wiki(styles=["民谣"]),
            602: _wiki(styles=["电子"]),
            603: _wiki(styles=["爵士"]),
        }

        # Run 1 surfaces 601 and 602 (limit=2).
        first = self.s.recommend_music({"limit": 2})
        self.assertEqual(len(first["song_ids"]), 2)
        shown_first = set(first["song_ids"])

        # Run 2 immediately after: previously shown unconverted songs suffer fatigue, so the unseen song rises!
        second = self.s.recommend_music({"limit": 2})
        unseen = ({601, 602, 603} - shown_first).pop()
        self.assertIn(unseen, second["song_ids"])
        shown_again = [c for c in second["recommendations"] + second["candidate_pool"] if c["id"] in shown_first]
        self.assertTrue(any(c["score_breakdown"]["fatigue_penalty"] < 0 for c in shown_again))

        # Now user likes 601 (conversion!) and briefly skips 602 locally (5s, >60s ago).
        self.liked.append(601)
        now = time.time()
        self.s.MUSIC_STATE.record_play(1, "skip-evt", 602, now - 120, 5.0)
        # Ensure 602's impression timestamp is older than the skip event.
        with self.s.MUSIC_STATE.connect() as conn:
            conn.execute("UPDATE rec_impressions SET last_shown_at = ? WHERE owner = '1' AND song_id = '602'",
                         (now - 240,))

        third = self.s.recommend_music({"limit": 3, "include_heard": True})
        updates = third["learned_preferences"]["implicit_updates"]
        self.assertIn(601, updates["converted_songs"])
        self.assertIn(602, updates["skipped_songs"])

    def test_permissions_and_account_isolation(self):
        self.assertIn("record_recommendation_feedback", self.s.WRITE_TOOLS)
        self.assertNotIn("get_taste_memory", self.s.WRITE_TOOLS)
        read_scope = {"kind": "oauth", "scopes": ["netease.read"]}
        write_scope = {"kind": "oauth", "scopes": ["netease.read", "netease.write"]}
        self.assertFalse(self.s.tool_allowed("record_recommendation_feedback", read_scope))
        self.assertTrue(self.s.tool_allowed("record_recommendation_feedback", write_scope))
        self.assertTrue(self.s.tool_allowed("get_taste_memory", read_scope))

        # Account 1 blocks Artist1; Account 2 (after cookie switch) must not inherit Account 1's blocks.
        self.s.record_recommendation_feedback({"action": "block_artist", "artist": "Artist1"})
        self.s._COOKIE_GENERATION += 1
        self.s._lookup_uid = lambda: 2
        self.s.get_uid = lambda: "2"
        self.daily_songs = [_song(701, "Song", "Artist1", "Alb1")]
        out_acct2 = self.s.recommend_music({"limit": 5})
        self.assertEqual(out_acct2["song_ids"], [701])
        self.assertEqual(out_acct2["filtered"]["blocked"], 0)

    def test_implicit_hooks_on_like_and_play_song(self):
        self.daily_songs = [_song(801, "Rec Track", "RecArt", "RecAlb")]
        self.s.recommend_music({"limit": 5})
        self.assertTrue(self.s.MUSIC_STATE.has_impression(1, 801))

        # Saving curated recommendations records neutral exposure (deduped) without falsely endorsing +0.6.
        self.s._playlist_details = lambda pid: (
            {"id": pid, "name": "Daily", "userId": 1, "trackCount": 0, "trackIds": []}, None,
        )
        self.s.write_call = lambda path, body: {"code": 200}
        saved_neutral = self.s.save_recommendations({"playlist_id": 10, "song_ids": [801]})
        self.assertEqual(saved_neutral.get("status"), "saved")
        mem0 = self.s.get_taste_memory({})
        self.assertEqual(mem0["feedback_events"]["positive"], 0)
        self.assertEqual(self.s.MUSIC_STATE.recommendation_memory(1)["impressions"][801]["shown_count"], 1)

        # Playing a recommended song marks neutral audition (converted=2) rather than premature positive reward.
        with patch.object(self.s, "play_song", return_value={"target": "macos", "track": {"song_id": 801}}), \
             patch.dict(self.s.TOOL_DISPATCH, {"play_song": lambda args: {"target": "macos", "track": {"song_id": 801}}}):
            self.s.call_tool("play_song", {"song_id": 801})
        mem = self.s.get_taste_memory({})
        self.assertEqual(mem["feedback_events"]["positive"], 0)
        self.assertEqual(self.s.MUSIC_STATE.recommendation_memory(1)["impressions"][801]["converted"], 2)

        # Liking a song triggers positive implicit like reward, and endorse=True triggers save reward.
        res = self.s.like_song({"song_id": 801, "like": True})
        self.assertNotIn("error", res)
        mem2 = self.s.get_taste_memory({})
        self.assertEqual(mem2["feedback_events"]["positive"], 1)

        saved_endorsed = self.s.save_recommendations({"playlist_id": 10, "song_ids": [801], "endorse": True})
        self.assertEqual(saved_endorsed.get("status"), "saved")
        mem3 = self.s.get_taste_memory({})
        self.assertEqual(mem3["feedback_events"]["positive"], 2)

    def test_explore_interleaving_workflow_options_and_validation(self):
        self.daily_songs = [_song(901 + i, f"Daily {i}", f"DA{i}", f"DAL{i}") for i in range(6)]
        self.s._category_songs = lambda genre: [
            (_song(950 + i, f"Cat {i}", f"CA{i}", f"CAL{i}"), f"{genre} Mix") for i in range(4)
        ]
        out = self.s.recommend_music({"limit": 6, "mode": "explore"})
        self.assertEqual(out["mode"], "explore")
        self.assertIsNotNone(out["discovery_category"])
        disc_count = sum(1 for item in out["recommendations"] if "category" in item["sources"])
        self.assertGreaterEqual(disc_count, 2)

        # Workflow validation accepts new discover options and rejects bad ones.
        self.assertIsNone(self.s._workflow_options("discover", {
            "mode": "familiar", "novelty": 0.2, "moods": ["安静"], "tempo": "slow",
            "languages": ["日语"], "decades": ["1990s"], "focus_artists": ["Lamp"], "avoid_artists": ["X"],
        }))
        self.assertIsNotNone(self.s._workflow_options("discover", {"novelty": 1.5}))
        self.assertIsNotNone(self.s._workflow_options("discover", {"tempo": "turbo"}))

        # Parameter validation on recommend_music and record_recommendation_feedback.
        self.assertIn("error", self.s.recommend_music({"mode": "invalid"}))
        self.assertIn("error", self.s.recommend_music({"novelty": 2}))
        self.assertIn("error", self.s.recommend_music({"wildcard_slots": 9}))
        self.assertIn("error", self.s.recommend_music({"tempo": "warp"}))
        self.assertIn("error", self.s.recommend_music({"decades": ["90s"]}))
        self.assertIn("error", self.s.recommend_music({"llm_candidates": [{"song_id": -1}]}))
        self.assertIn("error", self.s.record_recommendation_feedback({"action": "bogus"}))
        self.assertIn("error", self.s.record_recommendation_feedback({"action": "block_song"}))
        self.assertIn("error", self.s.record_recommendation_feedback({"action": "like"}))

    def test_batch_structured_feedback_scope_tags_and_inline_recommend_feedback(self):
        song_love = _song(1001, "Luxurious", "Gwen Stefani", "L.A.M.B.", year=2004)
        song_mature = _song(1002, "四方", "MatureSinger", "OldAlbum", year=1999)
        song_veto = _song(1003, "ExperimentalNoise", "NoiseAct", "Static", year=2022)
        song_similar_nostalgic = _song(1004, "Fresh Retro", "OtherArtist", "RetroPop", year=1998)
        song_similar_noise = _song(1005, "More Experimental", "NoiseAct2", "Static2", year=2022)
        self.catalog = {1001: song_love, 1002: song_mature, 1003: song_veto}
        self.wiki_map = {
            1001: _wiki(styles=["流行", "R&B"], tags=["抓耳", "放松"], language="英语", bpm=102),
            1002: _wiki(styles=["怀旧流行"], tags=["怀旧", "成熟"], language="国语", bpm=78),
            1003: _wiki(styles=["实验电子"], tags=["实验", "吵"], language="纯音乐", bpm=138),
            1004: _wiki(styles=["怀旧流行"], tags=["怀旧", "抓耳"], language="国语", bpm=96),
            1005: _wiki(styles=["实验电子"], tags=["实验", "吵"], language="纯音乐", bpm=136),
        }

        # Batch submit 3 ratings in one call: 5-star love, 2-star song-scoped dislike (must NOT nuke 怀旧流行!), 1-star veto.
        batch = self.s.record_recommendation_feedback({
            "items": [
                {"song_id": 1001, "rating": 5, "reason_tags": ["抓耳", "欧美流行"], "note": "本期最高评价"},
                {"song_id": 1002, "rating": 2, "reason_tags": ["太成熟"], "scope": "song",
                 "note": "气质偏成熟，但不否定整个怀旧流派"},
                {"song_id": 1003, "rating": 1, "reason_tags": ["实验", "吵"], "scope": "full",
                 "note": "不合口味的实验电子"},
            ],
        })
        self.assertEqual(batch["status"], "recorded")
        self.assertEqual(batch["recorded_count"], 3)
        mem = self.s.get_taste_memory({"top": 10})
        self.assertEqual(mem["feedback_events"]["explicit"], 3)
        # 怀旧流行 must NOT be penalized because song 1002 used scope="song"!
        disliked_style_names = {row["name"] for row in mem["disliked_styles"]}
        self.assertNotIn("怀旧流行", disliked_style_names)
        self.assertIn("实验电子", disliked_style_names)
        self.assertIn("太成熟", {row["name"] for row in mem["disliked_tags"]})
        self.assertIn("抓耳", {row["name"] for row in mem["liked_tags"]})

        # Inline feedback on recommend_music is gated for read-only OAuth scope and works with write scope.
        self.daily_songs = [song_similar_noise, song_similar_nostalgic]
        read_scope = {"kind": "oauth", "scopes": ["netease.read"]}
        write_scope = {"kind": "oauth", "scopes": ["netease.read", "netease.write"]}
        denied = self.s.call_tool("recommend_music", {"limit": 2, "feedback": [{"song_id": 1001, "rating": 5}]}, read_scope)
        self.assertTrue(denied["isError"])
        ok = self.s.call_tool("recommend_music", {
            "limit": 2,
            "feedback": [{"song_id": 1003, "rating": 1, "reason_tags": ["吵", "刺耳"]}],
        }, write_scope)
        self.assertFalse(ok.get("isError", False))
        payload = json.loads(ok["content"][0]["text"])
        self.assertEqual(payload["feedback_applied"]["recorded_count"], 1)
        self.assertTrue(payload["feedback_applied"]["results"][0].get("merged_with_existing"))
        self.assertEqual(payload["feedback_applied"]["results"][0]["reason_tags"], ["实验", "吵", "刺耳"])
        self.assertEqual(payload["song_ids"][0], 1004)

    def test_single_audition_play_does_not_inflate_bandit_and_playlist_remove_stays_neutral(self):
        s_audition = _song(1101, "Tried And Hated", "ArtA", "AlbA")
        s_hearted = _song(1102, "Tried And Loved", "ArtB", "AlbB")
        s_removed = _song(1103, "Removed Track", "ArtC", "AlbC")
        self.daily_songs = [s_audition, s_hearted, s_removed]
        self.wiki_map = {
            1101: _wiki(styles=["实验电子"]),
            1102: _wiki(styles=["欧美流行"]),
            1103: _wiki(styles=["重金属"]),
        }
        self.s.recommend_music({"limit": 3})

        # User auditions 1101 ONCE (appears in recent_plays, NOT liked) and hearts 1102!
        self.recent = [{"playTime": int(time.time() * 1000), "data": s_audition}]
        self.liked.append(1102)
        out = self.s.recommend_music({"limit": 3, "include_heard": True})
        updates = out["learned_preferences"]["implicit_updates"]
        self.assertIn(1102, updates["converted_songs"])
        self.assertNotIn(1101, updates["converted_songs"])
        self.assertIn(1101, updates["audited_songs"])
        # Bandits must NOT have rewarded 实验电子 from a single audition play!
        liked_styles = {row["name"] for row in out["learned_preferences"]["liked_styles"]}
        self.assertIn("欧美流行", liked_styles)
        self.assertNotIn("实验电子", liked_styles)

        # Removing a song during playlist cleanup/rotation MUST NOT pollute feedback with fake dislikes!
        self.s._write_playlist_tracks = lambda pid, ids, op: {"code": 200}
        res = self.s.remove_from_playlist({"playlist_id": 99, "song_ids": "1103"})
        self.assertNotIn("error", res)
        mem = self.s.get_taste_memory({"top": 10})
        self.assertEqual(mem["feedback_events"]["negative"], 0)

        # Legacy polluted 'Removed recommended track from playlist' rows can be purged & bandit rebuilt cleanly.
        self.s.MUSIC_STATE.record_feedback(
            1, "dislike", song_id=1102, styles=["欧美流行"], scope="vibe",
            origin="implicit", note="Removed recommended track from playlist",
        )
        self.assertEqual(self.s.get_taste_memory({})["feedback_events"]["negative"], 1)
        purged = self.s.MUSIC_STATE.purge_legacy_playlist_removals(1)
        self.assertEqual(purged["purged"], 1)
        mem_clean = self.s.get_taste_memory({})
        self.assertEqual(mem_clean["feedback_events"]["negative"], 0)
        self.assertEqual(self.s.MUSIC_STATE.recommendation_memory(1)["impressions"][1102]["converted"], 1)

    def test_balanced_mode_enforces_explicit_wildcard_quota_and_tiers(self):
        self.daily_songs = [_song(1200 + i, f"Safe {i}", "Anchor", f"SafeAlb{i}") for i in range(8)]
        self.s._category_songs = lambda genre: [
            (_song(1300 + i, f"Wild {i}", f"WildArt{i}", f"WildAlb{i}"), f"{genre} Mix") for i in range(4)
        ]
        out = self.s.recommend_music({"limit": 10, "mode": "balanced", "wildcard_slots": 2})
        self.assertEqual(out["portfolio_mix"]["target_wildcard_slots"], 2)
        self.assertGreaterEqual(out["portfolio_mix"]["wildcard"], 2)
        tiers = [item["tier"] for item in out["recommendations"]]
        self.assertIn("wildcard", tiers)
        self.assertIn("verified", tiers)

    def test_legacy_sqlite_schema_migrates_cleanly(self):
        import sqlite3
        legacy_path = os.path.join(self.temp.name, "legacy.sqlite")
        conn = sqlite3.connect(legacy_path)
        conn.execute("""
            CREATE TABLE rec_feedback (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                owner TEXT NOT NULL, created_at REAL NOT NULL, action TEXT NOT NULL,
                song_id TEXT, artist TEXT, style TEXT, mood TEXT, language TEXT,
                decade TEXT, source TEXT, weight REAL NOT NULL, note TEXT
            )
        """)
        conn.commit()
        conn.close()
        state = self.s.MusicState(legacy_path)
        res = state.record_feedback(1, "love", song_id=99, rating=5, reason_tags=["抓耳"], scope="full", note="ok")
        self.assertEqual(res["rating"], 5)
        self.assertEqual(res["reason_tags"], ["抓耳"])

    def test_missing_seed_metadata_keeps_adjacent_and_enforces_wildcard_ceiling(self):
        # Simulate seed song with NO wiki metadata (coincidencia case) + 12 similar songs + 10 category wildcards!
        self.catalog = {}
        self.daily_songs = [_song(2000 + i, f"Daily {i}", "Anchor", f"DAlb{i}") for i in range(4)]
        self.similar_map[999] = [
            _song(2100 + i, f"Sim {i}", ("Anchor" if i < 2 else f"NewArt{i}"), f"SAlb{i}") for i in range(10)
        ]
        self.s._category_songs = lambda genre: [
            (_song(2200 + i, f"Wild {i}", f"WildArt{i}", f"WAlb{i}"), f"{genre} Mix") for i in range(10)
        ]
        # Only candidate songs have wiki styles; seed 999 has NO wiki entry!
        for i in range(10):
            self.wiki_map[2100 + i] = _wiki(styles=["另类摇滚"])
            self.wiki_map[2200 + i] = _wiki(styles=["蓝调"])

        out = self.s.recommend_music({"limit": 12, "seed_song_id": 999, "mode": "balanced", "wildcard_slots": 2})
        mix = out["portfolio_mix"]
        self.assertEqual(mix["target_wildcard_slots"], 2)
        # Wildcards MUST NOT overflow past target ceiling when verified/adjacent candidates exist!
        self.assertLessEqual(mix["wildcard"], 2)
        # Adjacent tier MUST be populated (new-artist similar songs belong in adjacent, not wildcard!).
        self.assertGreater(mix["adjacent"], 0)
        self.assertGreater(mix["verified"], 0)

    def test_quiet_mood_avoids_classical_flood_and_negative_tags_penalize_1960s_folk(self):
        self.daily_songs = [
            _song(2301, "Sixties Folk", "Bob Dylan", "Highway 61", year=1965),
            _song(2302, "Modern Chill", "Lamp", "Tokyo", year=2018),
        ]
        self.wiki_map = {
            2301: _wiki(styles=["民谣"], tags=["怀旧", "民谣"], language="英语", bpm=90),
            2302: _wiki(styles=["流行"], tags=["安静", "放松"], language="日语", bpm=88),
        }
        self.s._category_songs = lambda genre: [
            (_song(2401, "Goldberg Variations BWV 988", "Glenn Gould", "Bach"), "安静古典钢琴曲"),
            (_song(2402, "Piano Sonata No.11", "Mozart", "Classical"), "莫扎特奏鸣曲"),
            (_song(2403, "Lo-Fi Night Walk", "QuietIndie", "Midnight"), "安静独立夜曲"),
        ]
        self.s.record_recommendation_feedback({
            "action": "dislike", "reason_tags": ["过于怀旧", "太成熟", "偏怀旧民谣"],
        })
        out = self.s.recommend_music({"limit": 5, "moods": ["安静"]})
        # Glenn Gould & Mozart MUST be filtered out of implicit "安静" category recall!
        self.assertNotIn(2401, out["song_ids"])
        self.assertNotIn(2402, out["song_ids"])
        # Modern Chill (2302) MUST clearly outrank 1965 Sixties Folk (2301) due to negative retro/folk tags!
        self.assertLess(out["song_ids"].index(2302), out["song_ids"].index(2301))
        folk = next(item for item in out["recommendations"] if item["id"] == 2301)
        self.assertLess(folk["score_breakdown"]["learned_affinity"], -0.3)

    def test_delete_playlist_eapi_fallback_and_update_playlist_privacy(self):
        playlist_state = {"id": 88, "name": "My Mix", "userId": 1, "privacy": 10, "specialType": 0}
        self.s._playlist_details = lambda pid: (dict(playlist_state), None)
        eapi_calls = []

        def fake_eapi(path, payload=None):
            eapi_calls.append((path, payload))
            if path == "/api/playlist/update/privacy":
                return {"code": 200}
            if path == "/api/playlist/remove":
                return {"code": 200}
            return {"code": 404}

        self.s.netease_eapi = fake_eapi
        self.s.write_call = lambda path, payload: {"code": 405, "msg": "weapi blocked"}

        # 1. update_playlist_privacy switches private (10) -> public (0) via eapi.
        res = self.s.update_playlist_privacy({"playlist_id": 88, "public": True})
        self.assertEqual(res["status"], "updated")
        self.assertEqual(res["privacy"], 0)
        self.assertEqual(res["visibility"], "public")
        self.assertEqual(eapi_calls[0], ("/api/playlist/update/privacy", {"id": "88", "privacy": 0}))

        # 2. Already private returns unchanged without calling NetEase.
        unchanged = self.s.update_playlist_privacy({"playlist_id": 88, "privacy": 10})
        self.assertEqual(unchanged["status"], "unchanged")

        # 3. delete_playlist falls back to eapi when weapi fails!
        deleted = self.s.delete_playlist({"playlist_id": 88, "confirm": True})
        self.assertEqual(deleted, {"playlist_id": 88, "status": "deleted"})
        self.assertIn(("/api/playlist/remove", {"ids": "[88]"}), eapi_calls)

        # 4. Special Liked Songs playlist refuses delete & privacy update; write-gating enforced.
        playlist_state["specialType"] = 5
        self.assertIn("error", self.s.delete_playlist({"playlist_id": 88, "confirm": True}))
        self.assertIn("error", self.s.update_playlist_privacy({"playlist_id": 88, "privacy": 0}))
        self.assertIn("update_playlist_privacy", self.s.WRITE_TOOLS)

    def test_progressive_fatigue_rotates_repeat_and_separates_stages_and_cloud_stub(self):
        # 1. track_impressions=False allows repeated candidate/test pulls without inflating fatigue!
        hot = _song(3001, "Hot Repeat", "Anchor", "AlbH")
        fresh_list = [_song(3002 + i, f"Fresh {i}", f"FreshArt{i}", f"AlbF{i}") for i in range(6)]
        self.daily_songs = [hot] + fresh_list
        self.similar_map[1] = [hot]

        dry = self.s.recommend_music({"limit": 5, "track_impressions": False, "wildcard_slots": 0})
        self.assertFalse(dry["track_impressions"])
        self.assertEqual(dry["impressions_recorded"], 0)
        self.assertEqual(dry["learned_preferences"]["tracked_impressions"], 0)

        # 2. After 4 unconverted exposures (shown_count=4), escalating fatigue (-3.90 > old -2.2 cap) rotates Hot Repeat out!
        now = time.time()
        with self.s.MUSIC_STATE.connect() as conn:
            conn.execute("""
                INSERT INTO rec_impressions (owner, song_id, last_shown_at, shown_count, converted)
                VALUES ('1', '3001', ?, 4, 0)
            """, (now - 30,))

        rotated = self.s.recommend_music({"limit": 3, "track_impressions": False, "wildcard_slots": 0})
        self.assertNotIn(3001, rotated["song_ids"])
        hot_pool = next(c for c in rotated["candidate_pool"] if c["id"] == 3001)
        self.assertLess(hot_pool["score_breakdown"]["fatigue_penalty"], -3.5)

        # At shown_count=6, fatigue reaches -6.40 so Hot Repeat stays completely excluded from recommendations!
        with self.s.MUSIC_STATE.connect() as conn:
            conn.execute("UPDATE rec_impressions SET shown_count = 6 WHERE owner = '1' AND song_id = '3001'")
        rotated6 = self.s.recommend_music({"limit": 3, "track_impressions": False, "wildcard_slots": 0})
        self.assertNotIn(3001, rotated6["song_ids"])

        # 3. Explicit 'impression' & 'audition' actions separate delivered exposure & trial from ratings.
        self.catalog[3010] = _song(3010, "Curated Pick", "NewArt", "NewAlb")
        self.wiki_map[3010] = _wiki(styles=["另类摇滚"], tags=["放松"])
        res_imp = self.s.record_recommendation_feedback({
            "items": [
                {"song_id": 3010, "action": "impression"},
                {"song_id": 3010, "action": "audition"},
            ]
        })
        self.assertEqual(res_imp["status"], "recorded")
        mem = self.s.MUSIC_STATE.recommendation_memory(1)
        self.assertEqual(mem["impressions"][3010]["converted"], 2)
        self.assertEqual(mem["feedback_stats"]["total"], 0)

        # 4. Unlinked NetEase cloud stub (t=1, name=None) reports an actionable catalog hint warning.
        self.catalog[2660873711] = {"id": 2660873711, "name": None, "t": 1, "ar": [{"id": 0, "name": None}]}
        stub_out = self.s.recommend_music({"limit": 3, "seed_song_ids": [2660873711], "track_impressions": False})
        self.assertTrue(any("cloud/removed track stub" in w for w in stub_out.get("warnings", [])))

    def test_canonical_work_dedupe_cross_id_heard_and_instrumental_variants(self):
        # User already has Japanese Football - Locked Out (2032433226) in Liked Songs.
        self.liked = [2032433226]
        self.catalog[2032433226] = _song(2032433226, "Locked Out", "Japanese Football", "JF LP")
        # Candidate channels return alternate IDs + studio/伴奏/Live duplicates of another song!
        self.daily_songs = [
            _song(1906062654, "locked out", "Japanese Football", "Single"),
            _song(1906062655, "Locked Out (Remastered 2023)", "Japanese Football", "Deluxe"),
            _song(4002, "提笔（伴奏）", "周笔畅", "OST"),
            _song(4003, "提笔 (Live)", "周笔畅", "Concert"),
            _song(4001, "提笔", "周笔畅", "OST"),
            _song(4005, "[已售断]rainy night", "BeatSeller", "Beats"),
            _song(4006, "NAVxPostMaloneTypeBeat-Leaving", "BeatMaker", "Beats"),
            _song(4004, "全新原创", "FreshAct", "FreshAlb"),
        ]
        out = self.s.recommend_music({"limit": 10, "wildcard_slots": 0, "track_impressions": False})
        ids = out["song_ids"]
        # Both cross-ID variants of Locked Out MUST be filtered as already heard!
        self.assertNotIn(1906062654, ids)
        self.assertNotIn(1906062655, ids)
        self.assertEqual(out["filtered"]["already_heard_variants"], 2)
        # Instrumental 伴奏 & commercial Type Beat / 已售断 spam must be dropped and Live merged into studio 4001!
        self.assertIn(4001, ids)
        self.assertNotIn(4002, ids)
        self.assertNotIn(4003, ids)
        self.assertNotIn(4005, ids)
        self.assertNotIn(4006, ids)
        self.assertGreaterEqual(out["filtered"]["duplicate_or_instrumental_versions"], 4)

    def test_stratified_profile_and_multilanguage_seed_coverage(self):
        # Weekly plays are English; Liked library has strong Chinese (华语) presence!
        self.weekly = [
            _history_row(5001, "Emo One", "BandA", 100),
            _history_row(5002, "Emo Two", "BandB", 90),
            _history_row(5003, "Emo Three", "BandC", 80),
        ]
        self.liked = [5101, 5102, 5103, 5104]
        for idx, sid in enumerate(self.liked):
            self.catalog[sid] = _song(sid, f"华语歌{idx}", f"华语歌手{idx}", f"华语专辑{idx}")
            self.wiki_map[sid] = _wiki(styles=["嘻哈说唱-中文说唱"], tags=["放松"], language="华语", bpm=94)
        for sid in (5001, 5002, 5003):
            self.wiki_map[sid] = _wiki(styles=["朋克-Midwest Emo"], tags=["忧郁"], language="英语", bpm=122)

        # Similar songs for the Chinese seeds return taste-aligned Chinese tracks!
        self.similar_map[5101] = [_song(5201, "蛋堡同款1", "蛋堡系1", "ZH1")]
        self.similar_map[5102] = [_song(5202, "蛋堡同款2", "蛋堡系2", "ZH2")]
        self.similar_map[5001] = [_song(5301, "Emo Rec", "EmoBand", "EN1")]
        self.wiki_map[5201] = _wiki(styles=["嘻哈说唱-中文说唱"], language="华语", bpm=92)
        self.wiki_map[5202] = _wiki(styles=["嘻哈说唱-中文说唱"], language="华语", bpm=95)

        out = self.s.recommend_music({"limit": 8, "wildcard_slots": 0, "track_impressions": False})
        # Stratified profile MUST sample across multiple layers (>5 songs) and expose weighted_languages.
        self.assertGreaterEqual(out["profile"]["sampled_songs"], 7)
        self.assertIn("weighted_languages", out["profile"])
        self.assertIn("sample_layers", out["profile"])
        # Chinese seeds were auto-included so Chinese similar tracks entered recommendations naturally!
        self.assertTrue(5201 in out["song_ids"] or 5202 in out["song_ids"])

    def test_category_rotation_multi_wildcard_and_balanced_pool_rotation(self):
        self.daily_songs = [_song(6000 + i, f"Daily {i}", f"DArt{i}", f"DAlb{i}") for i in range(6)]
        self.similar_map[1] = [_song(6100 + i, f"Sim {i}", f"SArt{i}", f"SAlb{i}") for i in range(8)]
        for i in range(6):
            self.wiki_map[6000 + i] = _wiki(styles=["另类摇滚"], language="英语")
        for i in range(8):
            self.wiki_map[6100 + i] = _wiki(styles=["另类摇滚"], language="英语")

        def cat_songs(genre):
            base = abs(hash(genre)) % 100000 + 700000
            out = []
            for i in range(8):
                sid = base + i
                self.wiki_map[sid] = _wiki(styles=[genre], language="英语")
                out.append((_song(sid, f"{genre} Track {i}", f"{genre}Art{i}", f"{genre}Alb{i}"), f"{genre} Mix"))
            return out

        self.s._category_songs = cat_songs
        first = self.s.recommend_music({"limit": 10, "mode": "balanced", "wildcard_slots": 2, "candidate_pool_size": 10})
        cats1 = first["discovery_categories"]
        self.assertEqual(len(cats1), 2)
        self.assertEqual(len(set(cats1)), 2)
        # Wildcard picks in recommendations come from 2 distinct discovery categories!
        wild_cats_in_recs = {item.get("discovery_category") for item in first["recommendations"] if item["tier"] == "wildcard"}
        self.assertEqual(len(wild_cats_in_recs), 2)
        # Balanced candidate_pool MUST cap wildcards (no flooding!) and record soft pool impressions separately.
        wild_in_pool = sum(1 for item in first["candidate_pool"] if item["tier"] == "wildcard")
        self.assertLessEqual(wild_in_pool, 4)
        mem = self.s.MUSIC_STATE.recommendation_memory(1)
        self.assertEqual(len(mem["impressions"]), 10)
        self.assertGreater(len(mem["pool_impressions"]), 0)

        # Second call rotates away from previously explored categories!
        second = self.s.recommend_music({"limit": 10, "mode": "balanced", "wildcard_slots": 2, "track_impressions": False})
        self.assertTrue(set(second["discovery_categories"]).isdisjoint(set(cats1)))
        # Previously pooled songs receive soft rotation fatigue (< 0) on the next run!
        pooled_ids = {item["id"] for item in first["candidate_pool"]}
        seen_in_second = [
            c for c in second["recommendations"] + second["candidate_pool"] if c["id"] in pooled_ids
        ]
        if seen_in_second:
            self.assertTrue(any(c["score_breakdown"]["fatigue_penalty"] < 0 for c in seen_in_second))

    def test_idempotency_revision_wiki_damping_quality_floor_and_offline_eval(self):
        s_good = _song(8001, "Loved Track", "FavArt", "Alb1")
        s_bad = _song(8002, "Hated Track", "BadArt", "Alb2")
        s_good2 = _song(8003, "Loved Track 2", "FavArt", "Alb3")
        s_bad2 = _song(8004, "Hated Track 2", "BadArt", "Alb4")
        self.catalog.update({8001: s_good, 8002: s_bad, 8003: s_good2, 8004: s_bad2})
        self.wiki_map.update({
            8001: _wiki(styles=["另类R&B"], tags=["放松"], language="英语"),
            8002: _wiki(styles=["重金属"], tags=["怀旧"], language="英语"),
            8003: _wiki(styles=["另类R&B"], tags=["放松"], language="英语"),
            8004: _wiki(styles=["重金属"], tags=["怀旧"], language="英语"),
        })

        # 1. Batch idempotency: submitting the same batch twice deduplicates cleanly!
        batch_payload = {
            "batch_id": "2026-12-04-b3",
            "items": [
                {"song_id": 8001, "rating": 5, "reason_tags": ["丝滑"]},
                {"song_id": 8002, "rating": 1, "scope": "full", "reason_tags": ["太吵"]},
            ],
        }
        first_sub = self.s.record_recommendation_feedback(batch_payload)
        self.assertEqual(first_sub["recorded_count"], 2)
        self.assertEqual(first_sub["deduplicated_count"], 0)
        dup_sub = self.s.record_recommendation_feedback(batch_payload)
        self.assertEqual(dup_sub["recorded_count"], 0)
        self.assertEqual(dup_sub["deduplicated_count"], 2)
        self.assertEqual(self.s.get_taste_memory({})["feedback_events"]["explicit"], 2)

        # 2. Wiki damping: auto-inferred style from 8001 shifts less than an explicit style declaration!
        inferred_aff = self.s.MUSIC_STATE.recommendation_memory(1)["bandit"]["style"]["另类r&b"]["evidence"]
        self.s.record_recommendation_feedback({"action": "love", "styles": ["蒸汽波"]})
        explicit_aff = self.s.MUSIC_STATE.recommendation_memory(1)["bandit"]["style"]["蒸汽波"]["evidence"]
        self.assertLess(inferred_aff, explicit_aff * 0.65)

        # 3. Same-day rating revision replaces previous row and rebuilds bandit!
        rev = self.s.record_recommendation_feedback({"song_id": 8001, "rating": 4, "reason_tags": ["耐听"]})
        self.assertTrue(rev.get("revised"))
        self.assertEqual(self.s.get_taste_memory({})["feedback_events"]["explicit"], 3)

        # 4. Offline prequential evaluation computes hit rate & pairwise AUC cleanly.
        self.s.record_recommendation_feedback({
            "items": [
                {"song_id": 8003, "rating": 5, "reason_tags": ["丝滑"]},
                {"song_id": 8004, "rating": 1, "scope": "full", "reason_tags": ["太吵"]},
            ]
        })
        tm = self.s.get_taste_memory({})
        qm = tm["quality_metrics"]
        self.assertIsNotNone(qm["explicit_hit_rate"])
        self.assertGreaterEqual(qm["offline_eval"]["pairwise_auc"], 0.8)

        # 5. Quality floor: heavily disliked/low-score fillers do NOT pad the list when good picks exist!
        self.daily_songs = [
            _song(8101, "Good1", "FavArt", "G1"),
            _song(8102, "Good2", "GoodArt2", "G2"),
            _song(8103, "Good3", "GoodArt3", "G3"),
            _song(8104, "Terrible1", "BadArt", "B1", year=1962),
            _song(8105, "Terrible2", "BadArt", "B2", year=1963),
        ]
        for sid in (8101, 8102, 8103):
            self.wiki_map[sid] = _wiki(styles=["另类R&B"], tags=["放松"], language="英语")
        for sid in (8104, 8105):
            self.wiki_map[sid] = _wiki(styles=["重金属"], tags=["怀旧"], language="英语", bpm=150)
        self.s.record_recommendation_feedback({"action": "veto", "reason_tags": ["太吵", "过度怀旧"]})

        out = self.s.recommend_music({"limit": 5, "wildcard_slots": 0, "track_impressions": False})
        self.assertEqual(len(out["recommendations"]), 3)
        self.assertGreaterEqual(out["filtered"]["below_quality_floor"], 2)
        for rec in out["recommendations"]:
            self.assertIn("quality_score", rec)
            self.assertIn("confidence", rec)
            self.assertTrue(0.0 <= rec["quality_score"] <= 1.0)

    def test_owned_playlist_heard_filter_non_music_gate_seed_isolation_and_strict_verified(self):
        # 1. Owned playlist (userId=1) contains The Get Up Kids - Better Half (21869763); collected (userId=999) has 9001.
        self.s._invalidate_owned_library_cache()
        self.catalog[21869763] = _song(21869763, "Better Half", "The Get Up Kids", "STWHA")
        orig_weapi = self.s.netease_weapi

        def weapi_with_playlists(path, payload=None):
            if path == "/user/playlist":
                return {
                    "code": 200,
                    "playlist": [
                        {"id": 18502681968, "name": "全世界最后一个情绪男孩", "userId": 1, "specialType": 0},
                        {"id": 777777, "name": "Others Mix", "userId": 999, "specialType": 0},
                    ],
                }
            return orig_weapi(path, payload)

        self.s.netease_weapi = weapi_with_playlists
        self.s._playlist_details = lambda pid: (
            (
                {"id": pid, "userId": 1, "trackIds": [{"id": 21869763}], "tracks": [self.catalog[21869763]]},
                None,
            )
            if pid == 18502681968
            else ({"id": pid, "userId": 999, "trackIds": [{"id": 9001}], "tracks": []}, None)
        )

        # 2. Seed-driven emo run: Better Half (21869763) + cross-ID Remaster (9921869763) must be filtered;
        # Ed Sheeran (daily + private_radar, no emo tie) must NOT be verified; 2-hop similar must expand!
        self.catalog[9100] = _song(9100, "Never Meant", "American Football", "AF1", artist_id=501)
        self.wiki_map[9100] = _wiki(styles=["朋克-Midwest Emo"], tags=["忧郁"], language="英语", bpm=120)
        self.similar_map[9100] = [
            _song(21869763, "Better Half", "The Get Up Kids", "STWHA"),
            _song(9921869763, "better half (Remastered)", "The Get Up Kids", "Deluxe"),
            _song(9101, "Hop1 Track A", "EmoActA", "AlbA"),
            _song(9102, "Hop1 Track B", "EmoActB", "AlbB"),
        ]
        self.similar_map[9101] = [_song(9111, "Hop2 Deep Cut", "EmoActC", "AlbC")]
        self.similar_map[9102] = [_song(9112, "Hop2 Deep Cut 2", "EmoActD", "AlbD")]
        ed = _song(460043704, "Galway Girl", "Ed Sheeran", "Divide")
        collected_ok = _song(9001, "Unheard Collected Song", "OtherIndie", "AlbO")
        self.daily_songs = [ed, collected_ok] + [_song(9200 + i, f"GlobalDaily {i}", f"GD{i}", f"GA{i}") for i in range(6)]
        self.radar_songs = [ed] + [_song(9200 + i, f"GlobalDaily {i}", f"GD{i}", f"GA{i}") for i in range(6)]
        self.wiki_map[9101] = _wiki(styles=["朋克-Midwest Emo"], language="英语")
        self.wiki_map[9111] = _wiki(styles=["朋克-Midwest Emo"], language="英语")

        emo_out = self.s.recommend_music({"limit": 8, "seed_song_ids": [9100], "wildcard_slots": 0, "track_impressions": False})
        self.assertTrue(emo_out["owned_library"]["checked"])
        self.assertNotIn(21869763, emo_out["song_ids"])
        self.assertNotIn(9921869763, emo_out["song_ids"])
        # 2-hop similar tracks expanded and outranked attenuated global daily+radar tracks!
        self.assertIn(9111, emo_out["song_ids"])
        self.assertIn(9112, emo_out["song_ids"])
        # Ed Sheeran (daily + private_radar with no emo/familiar tie) MUST NOT be verified!
        ed_entries = [c for c in emo_out["recommendations"] + emo_out["candidate_pool"] if c["id"] == 460043704]
        for entry in ed_entries:
            self.assertNotEqual(entry["tier"], "verified")

        # 3. Non-music functional audio (432 Hz / Alpha Waves / study loops) dropped + quiet-mood conflict blocks verified!
        loud_rap = _song(9301, "雾都啊雾都", "天府事变", "RapAlb")
        calm_song = _song(9302, "深夜安静弹唱", "CalmSinger", "CalmAlb")
        self.daily_songs = [loud_rap, calm_song]
        self.radar_songs = [loud_rap]
        self.wiki_map[9301] = _wiki(styles=["嘻哈说唱"], tags=["激昂", "活力"], language="华语", bpm=134)
        self.wiki_map[9302] = _wiki(styles=["民谣"], tags=["安静", "治愈"], language="华语", bpm=76)

        def quiet_cats(cat):
            if cat == "安静":
                return [
                    (_song(9401, "432 Hz 深睡脑波", "SleepLab", "Sleep"), "深度助眠脑波"),
                    (_song(9402, "Alpha Waves Sounds for Sleep", "BrainWave", "Sleep"), "助眠白噪音"),
                    (_song(9403, "Study Piano Loop", "ExamBg", "Bg"), "沉浸式学习 | 埋头刷题中"),
                ]
            if cat == "治愈":
                return [(_song(9404, "Real Quiet Song", "QuietBand", "QuietLP"), "夜晚治愈独立音乐")]
            return []

        self.s._category_songs = quiet_cats
        quiet_out = self.s.recommend_music({"limit": 5, "moods": ["安静"], "wildcard_slots": 1, "track_impressions": False})
        all_quiet_ids = set(quiet_out["song_ids"]) | {c["id"] for c in quiet_out["candidate_pool"]}
        self.assertNotIn(9401, all_quiet_ids)
        self.assertNotIn(9402, all_quiet_ids)
        self.assertNotIn(9403, all_quiet_ids)
        self.assertIn(9404, all_quiet_ids)
        self.assertGreaterEqual(quiet_out["filtered"]["non_music_audio"], 3)
        rap_entries = [c for c in quiet_out["recommendations"] + quiet_out["candidate_pool"] if c["id"] == 9301]
        for entry in rap_entries:
            self.assertNotEqual(entry["tier"], "verified")
            self.assertLess(entry["score_breakdown"]["profile_match"], 0)

        # 4. 36h daily rotation fatigue stays strong overnight (20h ago, shown=2 -> -1.90, not -0.90!).
        now = time.time()
        f_overnight = self.s._recommend_music_impl.__globals__["_fatigue_penalty"](
            {"last_shown_at": now - 20 * 3600, "shown_count": 2, "converted": 0}, now,
        )
        self.assertGreaterEqual(f_overnight, 1.8)

    def test_v5_2_artist_hard_cap_seed_context_isolation_and_exclude_song_ids(self):
        # 1. Hard per-artist cap: even if Japanese Football has 4 high-scoring co-occurring tracks,
        #    it MUST NOT occupy 3 slots (<= 1 when enough distinct artists exist) unless in focus_artists.
        self.catalog[9500] = _song(9500, "Never Meant", "American Football", "AF1", artist_id=601)
        self.wiki_map[9500] = _wiki(styles=["朋克-Midwest Emo"], tags=["忧郁"], language="英语", bpm=120)
        jf_tracks = [_song(9510 + i, f"JF Cut {i}", "Japanese Football", f"JF Alb {i}") for i in range(4)]
        hop1_emo = [_song(9520 + i, f"Emo Band Song {i}", f"EmoBand{i}", f"EmoAlb{i}") for i in range(6)]
        hop2_emo = [_song(9530 + i, f"Emo Hop2 Song {i}", f"EmoHopBand{i}", f"EmoHopAlb{i}") for i in range(6)]
        self.similar_map[9500] = jf_tracks + hop1_emo
        self.similar_map[9520] = hop2_emo
        for song in jf_tracks + hop1_emo + hop2_emo:
            self.wiki_map[song["id"]] = _wiki(styles=["朋克-Midwest Emo"], tags=["忧郁"], language="英语", bpm=118)
        # 2. Seed-context isolation: a global Mandopop hit in BOTH daily + private_radar with zero emo tie
        #    MUST NOT leak into the emo seed batch when seed-anchored tracks fill the list!
        global_ballad = _song(9600, "Behind", "黄淑惠", "BalladAlb")
        self.wiki_map[9600] = _wiki(styles=["流行-华语流行"], tags=["安静", "治愈"], language="国语", bpm=78)
        self.daily_songs = jf_tracks + [global_ballad]
        self.radar_songs = jf_tracks + [global_ballad]

        out = self.s.recommend_music({
            "limit": 10,
            "seed_song_ids": [9500],
            "wildcard_slots": 0,
            "track_impressions": False,
        })
        self.assertEqual(out["algorithm"], "adaptive-mmr-bandit-v4.3")
        self.assertEqual(out["server_version"], "5.2.2")
        artists = [item["artists"] for item in out["recommendations"]]
        self.assertLessEqual(artists.count("Japanese Football"), 1)
        self.assertNotIn(9600, out["song_ids"])

        # Explicitly focusing an artist prioritizes it up to 2 tracks, but NEVER allows 3+ slots!
        focused = self.s.recommend_music({
            "limit": 8,
            "seed_song_ids": [9500],
            "focus_artists": ["Japanese Football"],
            "wildcard_slots": 0,
            "track_impressions": False,
        })
        focused_artists = [item["artists"] for item in focused["recommendations"]]
        self.assertEqual(focused_artists.count("Japanese Football"), 2)

        # 3. Stateless cross-round deduplication via exclude_song_ids when track_impressions=False.
        round1 = self.s.recommend_music({
            "limit": 4,
            "seed_song_ids": [9500],
            "wildcard_slots": 0,
            "track_impressions": False,
        })
        round2 = self.s.recommend_music({
            "limit": 4,
            "seed_song_ids": [9500],
            "wildcard_slots": 0,
            "track_impressions": False,
            "exclude_song_ids": round1["song_ids"],
        })
        self.assertTrue(set(round1["song_ids"]).isdisjoint(set(round2["song_ids"])))
        self.assertGreaterEqual(round2["filtered"]["already_in_target"], len(round1["song_ids"]))
        self.assertEqual(round2["decision_context"]["active_constraints"]["exclude_song_ids"], round1["song_ids"])

        # 4. Version visibility across read-only profile & ledger tools.
        self.assertEqual(self.s.get_taste_memory({})["server_version"], "5.2.2")
        self.assertEqual(self.s.get_recommendation_history({})["server_version"], "5.2.2")
        self.assertEqual(self.s.get_feedback_history({})["server_version"], "5.2.2")
        self.assertEqual(self.s.get_user_taste_profile({})["server_version"], "5.2.2")

    def test_v5_2_1_explicit_disliked_song_hard_excluded_without_harming_artist_and_unblockable(self):
        loved_seed = _song(9700, "this girl", "elijah who", "Gentle Boy")
        disliked_track = _song(9701, "hitchuwithdawork", "elijah who", "Beats")
        good_sibling = _song(9702, "we used to talk every night", "elijah who", "Gentle Boy")
        disliked_remaster = _song(9703, "hitchuwithdawork (Remastered)", "elijah who", "Beats Deluxe")
        rotation_song = _song(9704, "Rotated Safe Track", "ChillAct", "CalmLP")
        self.catalog.update({
            9700: loved_seed,
            9701: disliked_track,
            9702: good_sibling,
            9703: disliked_remaster,
            9704: rotation_song,
        })
        for sid in (9700, 9701, 9702, 9703, 9704):
            self.wiki_map[sid] = _wiki(styles=["电子-Lo-Fi"], tags=["安静", "治愈"], language="纯音乐", bpm=82)

        # User loves elijah who, dislikes ONE song (scope='song'), and rotates out another with playlist_rotation.
        self.s.record_recommendation_feedback({"song_id": 9700, "rating": 5, "scope": "full"})
        self.s.record_recommendation_feedback({
            "song_id": 9701, "rating": 2, "scope": "song", "note": "这首不是很好，不伤艺人",
        })
        self.s.record_recommendation_feedback({
            "song_id": 9704, "action": "dislike", "event_origin": "playlist_rotation",
        })

        self.daily_songs = [disliked_track, disliked_remaster, good_sibling, rotation_song]
        self.radar_songs = [disliked_track, good_sibling]

        out = self.s.recommend_music({"limit": 5, "wildcard_slots": 0, "track_impressions": False})
        all_returned = set(out["song_ids"]) | {c["id"] for c in out["candidate_pool"]}
        # Disliked song AND its remaster MUST NOT resurrect, while elijah who's sibling & playlist_rotation track stay!
        self.assertNotIn(9701, all_returned)
        self.assertNotIn(9703, all_returned)
        self.assertIn(9702, out["song_ids"])
        self.assertIn(9704, out["song_ids"])
        self.assertGreaterEqual(out["filtered"]["explicitly_disliked"], 2)
        mem = self.s.get_taste_memory({})
        self.assertEqual(mem["disliked_song_count"], 1)
        self.assertEqual(len(mem["disliked_songs"]), 1)
        self.assertEqual(mem["disliked_songs"][0]["song_id"], 9701)
        self.assertEqual(mem["disliked_songs"][0]["title"], "hitchuwithdawork")
        self.assertEqual(mem["disliked_songs"][0]["artist"], "elijah who")
        self.assertEqual(mem["disliked_songs"][0]["rating"], 2)

        # Explicitly unblocking lifts the hard exclusion immediately.
        self.s.record_recommendation_feedback({"song_id": 9701, "action": "unblock"})
        self.assertEqual(self.s.get_taste_memory({})["disliked_song_count"], 0)
        self.assertEqual(self.s.get_taste_memory({})["disliked_songs"], [])
        after_unblock = self.s.recommend_music({"limit": 5, "wildcard_slots": 0, "track_impressions": False})
        self.assertIn(9701, after_unblock["song_ids"])

    def test_v5_2_2_secondary_artist_work_dedupe_and_seed_adjacent_tier_balance(self):
        # 1. Secondary-artist work-key dedupe: same work credited as "elijah who" vs "cherishtoopain, elijah who"
        #    MUST collapse into a single entry across recommendations + candidate_pool.
        seed_track = _song(9800, "this girl", "elijah who", "Gentle Boy")
        dup_solo = _song(9801, "i'm tired of feeling this way", "elijah who", "Solo EP")
        dup_collab = {
            "id": 9802,
            "name": "I'm tired of feeling this way",
            "ar": [{"name": "cherishtoopain"}, {"name": "elijah who"}],
            "al": {"name": "Reupload Single"},
        }
        fresh_lofi = [_song(9810 + i, f"Quiet Beat {i}", f"LoFiNew{i}", f"LoFiAlb{i}") for i in range(8)]
        self.catalog[9800] = seed_track
        self.similar_map[9800] = [dup_solo, dup_collab] + fresh_lofi
        for sid in [9800, 9801, 9802, *(s["id"] for s in fresh_lofi)]:
            self.wiki_map[sid] = _wiki(styles=["电子-Lo-Fi"], tags=["安静", "治愈"], language="英语", bpm=82)
        # Positive explicit feedback gives modest positive Lo-Fi affinity + elijah who artist affinity.
        self.s.record_recommendation_feedback({"song_id": 9800, "rating": 5, "scope": "full"})

        out = self.s.recommend_music({
            "limit": 8,
            "seed_song_ids": [9800],
            "wildcard_slots": 0,
            "candidate_pool_size": 10,
            "track_impressions": False,
        })
        all_ids = set(out["song_ids"]) | {c["id"] for c in out["candidate_pool"]}
        # At most ONE of (9801, 9802) can appear across both picks and candidate_pool!
        self.assertLessEqual(len({9801, 9802} & all_ids), 1)
        # Unfamiliar single-channel similar artists stay in 'adjacent' (not over-promoted to 'verified').
        self.assertGreaterEqual(out["portfolio_mix"]["adjacent"], 3)


if __name__ == "__main__":
    unittest.main()
