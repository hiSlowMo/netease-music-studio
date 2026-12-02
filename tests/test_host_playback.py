"""Exercise MCP playback against a real mpv process and a local audio source."""

import http.server
import io
import os
import shutil
import tempfile
import time
import unittest
import wave
from contextlib import ExitStack

from helpers import load_server, rpc_call, serve_local


def wav_bytes(seconds):
    data = io.BytesIO()
    with wave.open(data, "wb") as track:
        track.setparams((1, 2, 44100, 0, "NONE", "not compressed"))
        track.writeframes(b"\0\0" * int(seconds * 44100))
    return data.getvalue()


class AudioFixture(http.server.BaseHTTPRequestHandler):
    long_audio = wav_bytes(12)
    short_audio = wav_bytes(0.75)

    def do_GET(self):
        if self.path == "/error":
            self.send_error(404)
            return
        data = self.short_audio if self.path == "/short" else self.long_audio
        header = self.headers.get("Range")
        start = int(header.removeprefix("bytes=").partition("-")[0]) if header else 0
        if start >= len(data):
            self.send_response(416)
            self.send_header("Content-Range", f"bytes */{len(data)}")
            self.end_headers()
            return
        self.send_response(206 if header else 200)
        if header:
            self.send_header("Content-Range", f"bytes {start}-{len(data) - 1}/{len(data)}")
        self.send_header("Content-Type", "audio/wav")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(len(data) - start))
        self.end_headers()
        try:
            self.wfile.write(data[start:])
        except (BrokenPipeError, ConnectionResetError):
            pass

    def log_message(self, *args):
        pass


class PlayerPermissionTest(unittest.TestCase):
    def test_disabled_and_read_scope(self):
        core = load_server()
        result = core.call_tool("play_song", {"song_id": 1})
        self.assertTrue(result["isError"])
        scopes = {"kind": "oauth", "scopes": ["netease.read"]}
        self.assertFalse(core.tool_allowed("play_song", scopes))
        self.assertFalse(core.tool_allowed("seek_song", scopes))
        self.assertTrue(core.tool_allowed("get_playback_state", scopes))
        core.READ_ONLY = True
        core.PLAYER_ENABLED = True
        core._start_host_playback(("127.0.0.1", 3456))
        self.assertIsNone(core.HOST_PLAYER)


@unittest.skipUnless(os.name == "posix" and shutil.which("mpv"), "mpv required")
class HostPlaybackTest(unittest.TestCase):
    def setUp(self):
        fixtures = ExitStack()
        self.addCleanup(fixtures.close)
        data = fixtures.enter_context(tempfile.TemporaryDirectory())
        self.core = load_server({"MCP_PLAYER_ENABLED": "true", "MCP_PLAYER_AUDIO_OUTPUT": "null",
                                 "MCP_ALLOW_PRIVATE_MEDIA": "true", "MCP_MUSIC_DB": os.path.join(data, "listens.sqlite")})
        self.core._lookup_uid = lambda: 123
        self.core._fetch_song_details = lambda ids, **options: ([
            {"id": song_id, "name": f"Song {song_id}", "ar": [{"name": "Band"}],
             "al": {"id": 100 + song_id, "name": f"Album {song_id}",
                    "picUrl": f"https://p1.music.126.net/art/{song_id}.jpg"}}
            for song_id in ids
        ], None)
        self.core.read_image = lambda *args, **kwargs: (b"\xff\xd8\xff", "jpg", "image/jpeg")
        upstream = http.server.ThreadingHTTPServer(("127.0.0.1", 0), AudioFixture)
        upstream_port = fixtures.enter_context(serve_local(upstream))

        def resolve(song_id, level):
            path = {1: "short", 4: "error"}.get(int(song_id), "long")
            return {"url": f"http://127.0.0.1:{upstream_port}/{path}"}

        self.core.resolve_song_url = resolve
        server = self.core.ThreadedHTTPServer(("127.0.0.1", 0), self.core.MCPHandler)
        self.port = fixtures.enter_context(serve_local(server))
        self.core._start_host_playback(server.server_address)
        self.addCleanup(self.core.HOST_PLAYER.close)

    def call(self, name, **arguments):
        result, failed = rpc_call(self.port, name, arguments)
        self.assertFalse(failed, result)
        return result

    def test_play_pause_seek_volume_queue_and_navigation(self):
        state = self.call("get_playback_state")
        self.assertEqual(state["status"], "idle")
        self.assertEqual(state["backend"], "mpv")
        track = self.call("play_song", song_id=2, queue_song_ids=[3])["track"]
        self.assertEqual(track["song_id"], 2)
        self.assertEqual(track["cover_url"], "https://p1.music.126.net/art/2.jpg")
        self.assertEqual(self.call("pause_song")["status"], "paused")
        self.assertAlmostEqual(self.call("seek_song", position_seconds=5)["position_seconds"], 5, delta=0.5)
        self.core.netease_request = lambda *args, **kwargs: {
            "code": 200, "yrc": {"lyric": "[4000,3000](4000,500,0)one (4500,2500,0)two"},
            "tlyric": {"lyric": "[00:04.40]一二"},
        }
        lyrics = self.call("get_current_lyrics")
        self.assertEqual(lyrics["current_line"]["translation"], "一二")
        self.assertEqual(lyrics["current_word"]["text"], "two")
        self.assertEqual(self.call("set_volume", volume=34)["volume"], 34)
        self.assertEqual(self.call("resume_song")["status"], "playing")
        self.call("queue_songs", song_ids=[2])
        track = self.call("next_song")["track"]
        self.assertEqual(track["song_id"], 3)
        self.assertEqual(track["cover_url"], "https://p1.music.126.net/art/3.jpg")
        self.assertEqual(self.call("previous_song")["track"]["song_id"], 2)
        self.assertTrue(self.call("set_playback_mode", shuffle=True, repeat="queue")["shuffle"])
        self.assertEqual(self.call("get_playback_queue")["current_index"], 0)
        self.assertEqual(self.call("stop_song")["status"], "idle")

    def test_eof_advances_and_load_failure_is_reported(self):
        self.call("play_song", song_id=1, queue_song_ids=[2])
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline:
            state = self.call("get_playback_state")
            if state["track"]["song_id"] == 2:
                break
            time.sleep(0.15)
        self.assertEqual(state["track"]["song_id"], 2, state)
        failed, is_error = rpc_call(self.port, "play_song", {"song_id": 4})
        self.assertTrue(is_error, failed)
        self.assertEqual(failed["status"], "error")
        self.assertNotIn("token=", failed["error"])

    def test_cookie_rotation_discards_active_queue(self):
        self.call("play_song", song_id=2)
        self.core._COOKIE_GENERATION += 1
        self.assertEqual(self.call("get_playback_state")["status"], "idle")
        self.assertEqual(self.call("get_playback_queue")["queue"], [])

    def test_load_paused_does_not_start_audio_or_record_a_listen(self):
        state = self.call("play_song", song_id=2, queue_song_ids=[3], start_paused=True)
        self.assertEqual(state["status"], "paused")
        self.assertEqual(state["queue_size"], 2)
        state = self.call("seek_song", position_seconds=5)
        self.assertEqual(state["status"], "paused")
        self.assertAlmostEqual(state["position_seconds"], 5, delta=0.5)
        self.core._song_details = lambda ids: []
        report = self.call("get_listening_report", source="mcp_host")
        self.assertEqual(report["sources"]["mcp_host"]["current"]["observations"], 0)

    def test_playback_history_uses_observed_time_excluding_seek(self):
        self.call("play_song", song_id=2)
        time.sleep(0.7)
        self.call("pause_song")
        self.call("seek_song", position_seconds=7)
        self.call("stop_song")
        self.core._song_details = lambda ids: []
        self.core.netease_eapi = lambda *args: {"code": 404}
        report = self.call("get_listening_report", source="mcp_host")
        stats = report["sources"]["mcp_host"]["current"]
        self.assertEqual(stats["observations"], 1)
        self.assertGreater(stats["observed_playback_seconds"], 0.1)
        self.assertLess(stats["observed_playback_seconds"], 2)
