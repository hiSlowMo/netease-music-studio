"""MCP workflows and durable schedule recovery without live account writes."""

import json
import os
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

from helpers import load_server, rpc_call, serve_local
from music_automation import MusicScheduler, next_occurrence


class AutomationTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.env = {"MCP_AUTOMATION_ENABLED": "true",
                    "MCP_MUSIC_DB": os.path.join(directory.name, "music.sqlite")}
        self.uid = 12
        self.writes = []
        self.tracks = [20]

    def configured_core(self):
        core = load_server(self.env)
        core._lookup_uid = lambda: self.uid
        core.get_uid = lambda: self.uid
        core._playlist_details = lambda pid: ({
            "id": pid, "userId": self.uid, "name": "Fixture", "trackCount": len(self.tracks),
            "trackIds": [{"id": song_id} for song_id in self.tracks],
        }, None)

        def write(path, payload):
            self.assertEqual(path, "/playlist/manipulate/tracks")
            self.writes.append(payload)
            self.tracks.extend(json.loads(payload["trackIds"]))
            return {"code": 200}

        core.write_call = write
        core._run_music_workflow = lambda kind, options, **kwargs: {
            "song_ids": [20, 21, 21], "options": options, "excluded": kwargs.get("exclude_ids"),
        }
        return core

    def create_core_without_worker(self):
        core = self.configured_core()
        core.MUSIC_SCHEDULER = MusicScheduler(core.MUSIC_STATE, core._verified_account_identity, core._scheduled_workflow)
        self.addCleanup(core.MUSIC_SCHEDULER.close)
        return core

    def test_restart_runs_due_job_through_real_worker_and_deduplicates_target(self):
        core = self.create_core_without_worker()
        server = core.ThreadedHTTPServer(("127.0.0.1", 0), core.MCPHandler)
        started = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
        with serve_local(server) as port:
            schedule, failed = rpc_call(port, "create_music_schedule", {
                "workflow": "discover", "options": {"mode": "explore"}, "playlist_id": 100,
                "start_at": started, "cadence": "weekly",
            })
        self.assertFalse(failed, schedule)
        rebooted = self.configured_core()
        rebooted._start_music_automation()
        self.addCleanup(rebooted.MUSIC_SCHEDULER.close)
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            finished = rebooted.get_music_schedule({"schedule_id": schedule["schedule_id"]})
            if finished.get("last_status") == "succeeded":
                break
            time.sleep(0.02)
        self.assertEqual(finished["last_status"], "succeeded", finished)
        self.assertEqual(finished["last_result"]["excluded"], [20])
        self.assertEqual(finished["last_result"]["playlist"]["added"], 1)
        self.assertEqual(self.tracks, [20, 21])
        self.assertIsNone(rebooted.MUSIC_SCHEDULER.tick())
        self.assertEqual(len(self.writes), 1)

        self.uid = 13
        rebooted._COOKIE_GENERATION += 1
        self.assertEqual(rebooted.list_music_schedules({}), {"schedules": []})
        self.assertIn("not found", rebooted.get_music_schedule({"schedule_id": schedule["schedule_id"]})["error"])

    def test_concurrent_claim_and_pause_block_scheduled_write(self):
        core = self.create_core_without_worker()
        started, resume = threading.Event(), threading.Event()

        def gated(workflow, options, **kwargs):
            started.set()
            if not resume.wait(5):
                raise RuntimeError
            return {"song_ids": [21]}

        core._run_music_workflow = gated
        created = core.create_music_schedule({"workflow": "discover", "playlist_id": 100})
        params = {"schedule_id": created["schedule_id"], "action": "run"}
        with ThreadPoolExecutor(max_workers=1) as pool:
            first = pool.submit(core.manage_music_schedule, params)
            try:
                self.assertTrue(started.wait(3))
                self.assertIn("already running", core.manage_music_schedule(params)["error"])
                paused = core.manage_music_schedule(dict(params, action="pause"))
                self.assertFalse(paused["enabled"])
            finally:
                resume.set()
            self.assertEqual(first.result()["last_status"], "failed")
        self.assertEqual(self.writes, [])
        self.assertIn("paused", core.manage_music_schedule(params)["error"])

    def test_restart_coalesces_missed_runs_and_reports_expired_claim(self):
        core = self.create_core_without_worker()
        started = (datetime.now(timezone.utc) - timedelta(days=12)).isoformat()
        created = core.create_music_schedule({"workflow": "discover", "start_at": started, "cadence": "weekly"})
        scheduler = core.MUSIC_SCHEDULER
        now = time.time()
        run = scheduler._claim(self.uid, now)
        self.assertEqual(run["id"], created["schedule_id"])
        with core.MUSIC_STATE.connect() as conn:
            conn.execute("UPDATE schedules SET lease_until = ? WHERE id = ?", (now - 1, run["id"]))
        rebooted = MusicScheduler(core.MUSIC_STATE, core._verified_account_identity, core._scheduled_workflow)
        self.assertEqual(rebooted.get(self.uid, run["id"])["last_status"], "interrupted")
        self.assertIsNone(rebooted.tick())
        expected = datetime.fromtimestamp(next_occurrence(started, "weekly", now), timezone.utc).isoformat()
        self.assertEqual(rebooted.get(self.uid, run["id"])["next_run"], expected)

    def test_read_only_cannot_start_or_manage_scheduler(self):
        core = self.create_core_without_worker()
        core.READ_ONLY = True
        core.MUSIC_SCHEDULER = None
        core._start_music_automation()
        self.assertIsNone(core.MUSIC_SCHEDULER)
        read = {"kind": "oauth", "scopes": ["netease.read"]}
        self.assertTrue(core.call_tool("create_music_schedule", {"workflow": "discover"}, read)["isError"])
        self.assertTrue(core.call_tool("manage_music_schedule", {}, None)["isError"])
        self.assertTrue(core.call_tool("build_music_playlist", {}, None)["isError"])

    def test_monthly_anchor_returns_to_original_day_after_short_month(self):
        original = "2026-01-31T08:00:00+08:00"
        feb = datetime.fromisoformat("2026-02-28T08:00:00+08:00")
        march = datetime.fromisoformat("2026-03-31T08:00:00+08:00")
        self.assertEqual(next_occurrence(original, "monthly", feb.timestamp() - 1), feb.timestamp())
        self.assertEqual(next_occurrence(original, "monthly", feb.timestamp()), march.timestamp())


class WorkflowTest(unittest.TestCase):
    def test_workflow_resolves_seed_and_pins_account(self):
        core = load_server()
        core._search_results = lambda *args: ([{"id": 31, "name": "Seed"}], 1, None)
        core.recommend_music = lambda opts, similar_only, exclude_ids: {
            "song_ids": [21], "similar_only": similar_only, "seed": opts["seed_song_id"],
        }
        server = core.ThreadedHTTPServer(("127.0.0.1", 0), core.MCPHandler)
        with serve_local(server) as port:
            response, failed = rpc_call(port, "run_music_workflow", {
                "workflow": "discover", "options": {"seed_query": "Seed"},
            })
        self.assertFalse(failed, response)
        self.assertEqual(response, {"song_ids": [21], "similar_only": True, "seed": 31})

    def test_organize_groups_likes_and_save_requested_group(self):
        core = load_server()
        core.get_uid = lambda: 12
        core._liked_songs_result = lambda uid: {"code": 200, "ids": [11, 12, 13]}
        core._song_details = lambda ids: [{"id": song_id, "ar": [{"name": "A" if song_id < 13 else "B"}]}
                                          for song_id in ids]
        organized = core.run_music_workflow({"workflow": "organize_likes", "options": {"group_by": "artist"}})
        self.assertEqual([group["song_ids"] for group in organized["groups"]], [[11, 12], [13]])
        core.save_recommendations = lambda params, **kwargs: params
        saved = core.build_music_playlist({"workflow": "organize_likes", "options": {"group_by": "artist"},
                                           "group": "B", "name": "B Likes"})
        self.assertEqual(saved["song_ids"], [13])
