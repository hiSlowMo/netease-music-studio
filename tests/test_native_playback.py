"""Verify native app dispatch, phone handoff, and MCP playback permissions."""

import base64
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from helpers import load_server, rpc_call, serve_local
from native_playback import NetEaseMacPlayer, _QUEUE_PATH, _read_now_playing, _read_queue, open_mac_song
from playback import PlaybackError

_COVER = "https://p1.music.126.net/cover/id.jpg"
_TRACK = {"song_id": 101, "title": "Fixture", "artist": "Band", "album": "Record",
          "album_id": 456, "cover_url": _COVER, "duration_seconds": 100}
_OTHER_TRACK = dict(_TRACK, song_id=102, title="Next", cover_url="https://p2.music.126.net/cover/other.jpg")
_SAMPLE = {"running": True, "title": "Fixture", "artist": "Band", "album": "Record",
           "rate": 1, "duration_seconds": 100, "position_seconds": 23}
_PAUSED = dict(_SAMPLE, rate=0)


class MacDispatchTest(unittest.TestCase):
    @patch("native_playback.sys.platform", "darwin")
    @patch("native_playback.subprocess.run")
    def test_dispatch_uses_fixed_app_and_song_payload(self, run):
        open_mac_song(2032433226)
        (command,), options = run.call_args
        self.assertEqual(command[:3], ["/usr/bin/open", "-b", "com.netease.163music"])
        scheme, payload = command[3].split("://", 1)
        self.assertEqual(scheme, "orpheus")
        self.assertEqual(json.loads(base64.b64decode(payload)),
                         {"type": "song", "id": 2032433226, "cmd": "play"})
        self.assertEqual(options["env"], {})
        self.assertTrue(options["check"])

    @patch("native_playback.sys.platform", "darwin")
    @patch("native_playback.subprocess.run")
    def test_invalid_song_never_runs_open(self, run):
        for song_id in (True, -1, 0, 10 ** 20, "1", "file:///tmp/song"):
            with self.subTest(song_id=song_id), self.assertRaises(PlaybackError):
                open_mac_song(song_id)
        run.assert_not_called()

    @patch("native_playback.sys.platform", "linux")
    @patch("native_playback.subprocess.run")
    def test_non_mac_does_not_try_to_open_app(self, run):
        with self.assertRaisesRegex(PlaybackError, "requires the MCP server to run on the Mac"):
            open_mac_song(1)
        run.assert_not_called()

    @patch("native_playback.sys.platform", "darwin")
    @patch("native_playback.subprocess.run")
    def test_failed_dispatch_is_not_playback(self, run):
        for failure, message in ((subprocess.CalledProcessError(1, "open"), "Could not open"),
                                 (subprocess.TimeoutExpired("open", 8), "did not confirm dispatch")):
            run.side_effect = failure
            with self.subTest(failure=failure), self.assertRaisesRegex(PlaybackError, message):
                open_mac_song(1)


@patch("native_playback.sys.platform", "darwin")
class MacControlTest(unittest.TestCase):
    def setUp(self):
        self.player = NetEaseMacPlayer()
        read_queue = patch("native_playback._read_queue", return_value=[_TRACK, _OTHER_TRACK])
        self.queue = read_queue.start()
        self.addCleanup(read_queue.stop)

    def test_pause_resume_and_seek_confirm_the_observed_state(self):
        for command, before, after, expected in (
            ("pause", _SAMPLE, _PAUSED, {"cmd": "pause"}),
            ("resume", _PAUSED, _SAMPLE, {"cmd": "resume"}),
            ("seek", _PAUSED, dict(_PAUSED, position_seconds=42.5), {"cmd": "seek", "value": 42.5}),
        ):
            with (self.subTest(command=command),
                  patch("native_playback._read_now_playing", side_effect=[before, after]),
                  patch("native_playback._open_mac") as dispatch):
                args = [42.5] if command == "seek" else []
                result = self.player.control(command, *args)
                dispatch.assert_called_once_with(expected, background=True)
                self.assertTrue(result["playback_verified"])
                self.assertEqual(result["track"], _TRACK)
                self.assertEqual(result["position_seconds"], after["position_seconds"])
                self.assertEqual(result["status"], "playing" if after["rate"] else "paused")

    def test_next_and_previous_attach_the_new_not_the_old_cover(self):
        other = dict(_SAMPLE, title="Next", position_seconds=0.25)
        for command, before, after, track in (("next", _SAMPLE, other, _OTHER_TRACK),
                                               ("previous", other, _SAMPLE, _TRACK)):
            with (self.subTest(command=command),
                  patch("native_playback._read_now_playing", side_effect=[before, after]),
                  patch("native_playback._open_mac") as dispatch):
                result = self.player.control(command)
                dispatch.assert_called_once_with({"cmd": command}, background=True)
                self.assertEqual(result["track"], track)
                self.assertTrue(result["playback_verified"])

    def test_stop_pauses_and_rewinds_without_unloading(self):
        samples = [_SAMPLE, _PAUSED, _PAUSED, dict(_PAUSED, position_seconds=0)]
        with (patch("native_playback._read_now_playing", side_effect=samples),
              patch("native_playback._open_mac") as dispatch):
            result = self.player.control("stop")
        self.assertEqual([call.args[0] for call in dispatch.call_args_list],
                         [{"cmd": "pause"}, {"cmd": "seek", "value": 0}])
        self.assertEqual((result["status"], result["position_seconds"]), ("paused", 0))
        self.assertEqual(result["stop_behavior"], "pause_and_rewind")

    def test_commands_without_readback_do_not_claim_success(self):
        with (patch("native_playback._read_now_playing", return_value=_SAMPLE),
              patch("native_playback._wait_for", return_value=None),
              patch("native_playback._open_mac") as dispatch):
            results = [self.player.control("next"), self.player.control("volume", 37),
                       self.player.control("mode", "random")]
        self.assertEqual([call.args[0] for call in dispatch.call_args_list],
                         [{"cmd": "next"}, {"cmd": "volume", "value": 37}, {"cmd": "mode", "value": "random"}])
        self.assertEqual([item["status"] for item in results], ["dispatched"] * 3)
        self.assertTrue(all(not item["playback_verified"] for item in results))
        self.assertNotIn("volume", results[1])
        self.assertNotIn("shuffle", results[2])

    def test_absent_or_ambiguous_state_is_not_invented(self):
        with (patch("native_playback._read_now_playing", return_value={"running": False}),
              patch("native_playback._open_mac") as dispatch):
            self.assertEqual(self.player.state()["status"], "idle")
            with self.assertRaisesRegex(PlaybackError, "Open NetEase"):
                self.player.control("pause")
            dispatch.assert_not_called()
        with patch("native_playback._read_now_playing", return_value={"running": True}):
            result = self.player.state()
            self.assertEqual(result["status"], "unavailable")
            self.assertFalse(result["playback_verified"])
            self.assertIsNone(result["track"])
        self.queue.return_value = [_TRACK, dict(_TRACK, song_id=203)]
        with patch("native_playback._read_now_playing", return_value=_PAUSED):
            result = self.player.state()
            self.assertNotIn("song_id", result["track"])
            self.assertNotIn("cover_url", result["track"])
            self.assertIsNone(result["current_index"])

    def test_play_does_not_claim_a_different_song_with_matching_titles(self):
        other = dict(_TRACK, song_id=203)
        for queue in ([other], [_TRACK, other]):
            self.queue.return_value = queue
            with (patch("native_playback.open_mac_song") as dispatch,
                  patch("native_playback._read_now_playing", return_value=_SAMPLE)):
                result = self.player.play(_TRACK)
            dispatch.assert_called_once_with(101)
            self.assertFalse(result["playback_verified"])
            self.assertEqual(result["track"], _TRACK)
            self.assertEqual(result["status"], "dispatched")

    def test_queue_paginates_app_display_order(self):
        with patch("native_playback._read_now_playing", return_value=_PAUSED):
            first = self.player.queue_state(0, 1)
            second = self.player.queue_state(1, 1)
        self.assertEqual(first["queue"], [_TRACK])
        self.assertEqual(second["queue"], [_OTHER_TRACK])
        self.assertEqual(first["next_offset"], 1)
        self.assertIsNone(second["next_offset"])
        self.assertEqual(second["current_index"], 0)
        self.assertEqual(first["order"], "app_display")


class MacStateAdapterTest(unittest.TestCase):
    def test_reads_only_the_known_app_queue_file_and_allowlisted_fields(self):
        with tempfile.TemporaryDirectory() as temp, patch("native_playback.Path.home", return_value=Path(temp)):
            snapshot = Path(temp) / "Library" / "Application Support" / "com.netease.163music" / _QUEUE_PATH
            snapshot.parent.mkdir(parents=True)
            self.assertIsNone(_read_queue())
            snapshot.write_text(json.dumps({"list": [{"track": {
                "id": "101", "name": "Fixture", "artists": [{"name": "Band"}], "duration": 100_000,
                "album": {"id": "456", "name": "Record", "picUrl": _COVER.replace("https", "http")},
                "private": "internal field",
            }}, {"track": {"name": "Off CDN", "album": {"picUrl": "http://127.0.0.1/img.png"}}}]}),
                                encoding="utf-8")
            self.assertEqual(_read_queue(), [_TRACK, {"title": "Off CDN"}])
            snapshot.write_text('{"incomplete"', encoding="utf-8")
            self.assertIsNone(_read_queue())
            snapshot.unlink()
            snapshot.symlink_to(Path(temp) / "other-file")
            self.assertIsNone(_read_queue())

    @patch("native_playback.subprocess.run")
    def test_filters_invalid_state_and_uses_fixed_credential_free_script(self, run):
        run.return_value.stdout = '{"running":true,"position_seconds":90,"duration_seconds":30,"rate":true,"title":"Music","private":"unused"}'
        self.assertEqual(_read_now_playing(), {"running": True, "title": "Music", "position_seconds": 30,
                                              "duration_seconds": 30})
        self.assertEqual(run.call_args.args[0], ["/usr/bin/osascript", "-l", "JavaScript", "-"])
        self.assertIn("com.netease.163music", run.call_args.kwargs["input"])
        self.assertEqual(run.call_args.kwargs["env"], {})


class NativePlaybackToolTest(unittest.TestCase):
    def setUp(self):
        self.core = load_server({"MCP_HOST": "127.0.0.1", "MCP_PLAYER_MAC_ENABLED": "true",
                                 "MCP_AUTH_TOKEN": "test-native-playback-token"})
        self.core._fetch_song_details = lambda *args, **kwargs: ([], None)

    @patch("native_playback.sys.platform", "darwin")
    def test_routes_to_mac_app_over_authenticated_mcp(self):
        self.core.validate_startup()
        server = self.core.ThreadedHTTPServer(("127.0.0.1", 0), self.core.MCPHandler)
        with serve_local(server) as port, patch("native_playback.open_mac_song") as dispatch:
            result, failed = rpc_call(port, "play_song", {"target": "macos", "song_id": 101},
                                      token=self.core.AUTH_TOKEN)
        self.assertFalse(failed, result)
        dispatch.assert_called_once_with(101)
        self.assertEqual(result["status"], "dispatched")
        self.assertEqual(result["output"], "mcp_host_mac")
        self.assertFalse(result["playback_verified"])
        self.assertIsNone(self.core.HOST_PLAYER)

    def test_iphone_resolution_only_returns_links(self):
        server = self.core.ThreadedHTTPServer(("127.0.0.1", 0), self.core.MCPHandler)
        with (serve_local(server) as port,
              patch.object(self.core, "_search_results", return_value=(
                [{"id": "101", "name": "Fixture", "artists": [{"name": "Band"}]}], 1, None)),
              patch("native_playback.open_mac_song") as dispatch,
              patch.object(self.core, "_player_action") as mpv):
            for name, arguments in (
                ("get_app_playback_link", {"query": "Fixture"}),
                ("play_song", {"target": "ios", "query": "Fixture"}),
            ):
                with self.subTest(name=name):
                    result, failed = rpc_call(port, name, arguments, token=self.core.AUTH_TOKEN)
                    self.assertFalse(failed, result)
                    self.assertEqual(result["target"], "ios")
                    self.assertEqual(result["status"], "awaiting_user")
                    self.assertTrue(result["requires_user_action"])
                    self.assertFalse(result["playback_verified"])
                    self.assertEqual(result["track"], {"song_id": 101, "title": "Fixture", "artist": "Band"})
                    self.assertEqual(result["url"],
                                     "https://m.music.163.com/m/applink/?scheme=orpheus%3A%2F%2Fsong%2F101")
                    self.assertEqual(result["web_url"], "https://y.music.163.com/m/song?id=101")
                    self.assertEqual(result["app_url"], "orpheus://song/101")
        dispatch.assert_not_called()
        mpv.assert_not_called()

    def test_mac_opt_in_and_invalid_targets_never_fall_back(self):
        with (patch("native_playback.open_mac_song") as dispatch,
              patch.object(self.core, "_player_action") as mpv):
            for params in ({"target": "auto", "song_id": 101},
                           {"target": "macos", "song_id": 101, "query": "Fixture"},
                           {"target": "macos", "song_id": 101, "queue_song_ids": [102]},
                           {"target": "ios", "song_id": 101, "level": "lossless"},
                           {"target": "ios", "song_id": 101, "start_paused": True},
                           {"target": "mcp_host", "song_id": 101, "start_paused": "yes"},
                           {"target": "macos", "song_id": "1&url=file:///tmp"}):
                with self.subTest(params=params):
                    self.assertIn("error", self.core.play_song(params))
            self.core.PLAYER_MAC_ENABLED = False
            self.assertIn("disabled", self.core.play_song({"target": "macos", "song_id": 101})["error"])
        dispatch.assert_not_called()
        mpv.assert_not_called()

    def test_read_only_and_oauth_scope_block_mac_commands_but_allow_links(self):
        request = {"target": "macos", "song_id": 101}
        read = {"kind": "oauth", "scopes": ["netease.read"]}
        write = {"kind": "oauth", "scopes": ["netease.read", "netease.write"]}
        with (patch("native_playback.open_mac_song") as dispatch,
              patch.object(self.core.MAC_PLAYER, "control") as control):
            self.assertTrue(self.core.call_tool("play_song", request, read)["isError"])
            self.assertTrue(self.core.call_tool("pause_song", {"target": "macos"}, read)["isError"])
            self.core.READ_ONLY = True
            self.assertTrue(self.core.call_tool("play_song", request, write)["isError"])
            self.assertTrue(self.core.call_tool("pause_song", {"target": "macos"}, write)["isError"])
            result = self.core.call_tool("get_app_playback_link", {"song_id": 101}, read)
        dispatch.assert_not_called()
        control.assert_not_called()
        self.assertFalse(result.get("isError", False))
        handoff = json.loads(result["content"][0]["text"])
        self.assertEqual(handoff["url"],
                         "https://m.music.163.com/m/applink/?scheme=orpheus%3A%2F%2Fsong%2F101")

    def test_startup_disallows_anonymous_mac_dispatch_even_on_loopback(self):
        self.core.AUTH_TOKEN = ""
        with self.assertRaisesRegex(SystemExit, "MCP_PLAYER_MAC_ENABLED requires"):
            self.core.validate_startup()
        self.core.READ_ONLY = True
        with self.assertRaisesRegex(SystemExit, "MCP_PLAYER_MAC_ENABLED requires"):
            self.core.validate_startup()

    def test_controls_never_fall_back_to_mpv_and_keep_the_target(self):
        server = self.core.ThreadedHTTPServer(("127.0.0.1", 0), self.core.MCPHandler)
        with (serve_local(server) as port,
              patch.object(self.core.MAC_PLAYER, "control", return_value={"target": "macos"}) as control,
              patch.object(self.core, "_player_action") as mpv):
            cases = [("pause_song", {}, ("pause",)), ("resume_song", {}, ("resume",)),
                     ("next_song", {}, ("next",)), ("previous_song", {}, ("previous",)),
                     ("stop_song", {}, ("stop",)), ("seek_song", {"position_seconds": 5.5}, ("seek", 5.5)),
                     ("set_volume", {"volume": 30}, ("volume", 30)),
                     ("set_playback_mode", {"repeat": "queue"}, ("mode", "cycle")),
                     ("set_playback_mode", {"shuffle": True}, ("mode", "random"))]
            for name, params, expected in cases:
                with self.subTest(name=name, params=params):
                    result, failed = rpc_call(port, name, dict(params, target="macos"), token=self.core.AUTH_TOKEN)
                    self.assertFalse(failed, result)
                    control.assert_called_with(*expected)
            control.reset_mock()
            for name, params in (
                ("queue_songs", {"target": "macos", "song_ids": [101]}),
                ("set_playback_mode", {"target": "macos", "shuffle": True, "repeat": "song"}),
                ("pause_song", {"target": "ios"}),
            ):
                result, failed = rpc_call(port, name, params, token=self.core.AUTH_TOKEN)
                self.assertTrue(failed, result)
        control.assert_not_called()
        mpv.assert_not_called()

    def test_returns_catalog_cover_and_standard_mcp_image_in_the_same_result(self):
        song = {"id": 101, "name": "Fixture", "ar": [{"name": "Band"}], "dt": 100_000,
                "al": {"id": 456, "name": "Record", "picUrl": _COVER}}
        with (patch.object(self.core, "_fetch_song_details", return_value=([song], None)),
              patch.object(self.core, "read_image", return_value=(b"\xff\xd8\xff", "jpg", "image/jpeg")) as image,
              patch.object(self.core.MAC_PLAYER, "play", side_effect=lambda track: {"track": track})):
            result = self.core.call_tool("play_song", {"target": "macos", "song_id": 101})
            details = self.core.get_song_details({"song_ids": "101"})
        self.assertEqual(json.loads(result["content"][0]["text"]), result["structuredContent"])
        self.assertEqual(result["structuredContent"]["track"], _TRACK)
        self.assertEqual(details["songs"][0]["album_id"], 456)
        self.assertEqual(details["songs"][0]["cover_url"], _COVER)
        self.assertEqual(result["content"][1], {"type": "image", "mimeType": "image/jpeg", "data": "/9j/"})
        self.assertEqual(image.call_args.args[2], _COVER + "?param=256y256")

    def test_image_download_failure_still_returns_the_official_url_and_control_result(self):
        from playlist_cover import CoverError

        state = {"status": "playing", "playback_verified": True, "track": _TRACK}
        with (patch.object(self.core.MAC_PLAYER, "control", return_value=state),
              patch.object(self.core, "read_image", side_effect=CoverError("unavailable"))):
            result = self.core.call_tool("next_song", {"target": "macos"})
        self.assertEqual(result["structuredContent"], state)
        self.assertEqual(len(result["content"]), 1)
        self.assertFalse(result.get("isError", False))

    def test_current_lyrics_uses_the_mac_playhead_only_for_a_known_track(self):
        state = {"status": "paused", "track": _TRACK, "position_seconds": 23}
        with (patch.object(self.core.MAC_PLAYER, "state", side_effect=[state, state]) as mac,
              patch.object(self.core, "_timed_lyrics",
                           return_value={"lines": [], "timing": None}) as lyrics):
            result = self.core.get_current_lyrics({"target": "macos"})
        self.assertEqual(result["position_ms"], 23000)
        self.assertEqual(result["target"], "macos")
        self.assertEqual(mac.call_count, 2)
        lyrics.assert_called_once_with(101)
