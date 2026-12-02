"""Playback URL tools and the Range-capable /stream proxy."""
import http.client
import http.server
import socket
from unittest.mock import patch
import json
import threading
import time
import unittest
import urllib.parse

from helpers import load_server
from oauth import StreamTokenSigner

STREAM_AUDIO = bytes(range(256)) * 8
STREAM_SECRET = b"test" * 8


class RangeHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        range_header = self.headers.get("Range", "")
        body = STREAM_AUDIO
        status = 200
        if range_header.startswith("bytes="):
            start_s, _, end_s = range_header[6:].partition("-")
            start = int(start_s or 0)
            end = int(end_s) if end_s else len(body) - 1
            end = min(end, len(body) - 1)
            if start >= len(body):
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{len(body)}")
                self.end_headers()
                return
            body = body[start:end + 1]
            status = 206
            self.send_response(status)
            self.send_header("Content-Range", f"bytes {start}-{end}/{len(STREAM_AUDIO)}")
        else:
            self.send_response(status)
        self.send_header("Content-Type", "audio/mpeg")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class ToolTest(unittest.TestCase):
    def setUp(self):
        self.s = load_server()
        self.s.STREAM_SIGNER = StreamTokenSigner(STREAM_SECRET)
        self.s.PUBLIC_URL = "https://music.example.com"
        self._real_resolve_song_url = self.s.resolve_song_url
        self.s.resolve_song_url = lambda song_id, level="standard": {
            "song_id": int(song_id), "url": "https://cdn.example/audio.mp3",
            "br": 320000, "size": 1234, "type": "mp3", "level": level,
            "expires_in": 300,
        }

    def test_get_song_url_returns_signed_stream_and_player(self):
        out = self.s.get_song_url({"song_id": 42, "level": "exhigh", "title": "T", "artist": "A"})
        self.assertEqual(out["url"], "https://cdn.example/audio.mp3")
        self.assertTrue(out["stream_url"].startswith("https://music.example.com/stream/42?token="))
        self.assertTrue(out["player_url"].startswith("https://music.example.com/player?"))
        token = urllib.parse.parse_qs(urllib.parse.urlsplit(out["stream_url"]).query)["token"][0]
        self.assertIsNotNone(self.s.STREAM_SIGNER.verify(token, 42))

    def test_unplayable_song_returns_top_level_error(self):
        self.s.resolve_song_url = lambda song_id, level="standard": {
            "error": "not playable for this account", "detail": {"code": -110}}
        out = self.s.get_song_url({"song_id": 42})
        self.assertEqual(out["error"], "not playable for this account")
        self.assertTrue(out["link"].endswith("id=42"))

    def test_song_id_is_normalized_before_signing(self):
        out = self.s.get_song_url({"song_id": "007", "title": "T", "artist": "A"})
        self.assertIn("/stream/7?token=", out["stream_url"])
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(out["player_url"]).query)
        self.assertEqual(query["song_id"], ["7"])
        self.assertIsNotNone(self.s.STREAM_SIGNER.verify(query["token"][0], 7))

    def test_playback_links_are_absolute_without_public_url(self):
        self.s.PUBLIC_URL = ""
        self.s.HOST, self.s.PORT = "0.0.0.0", 3456
        out = self.s.get_song_url({"song_id": 42})
        self.assertTrue(out["stream_url"].startswith("http://127.0.0.1:3456/stream/"))
        self.assertTrue(out["player_url"].startswith("http://127.0.0.1:3456/player?"))

    def test_play_music_includes_playback(self):
        self.s.netease_request = lambda path, data=None, method="POST": {
            "code": 200, "result": {"songs": [{"id": 7, "name": "Song", "artists": [{"name": "Artist"}]}]}
        }
        out = self.s.play_music({"query": "Song"})
        self.assertEqual(out["title"], "Song")
        self.assertEqual(out["id"], 7)
        self.assertIn("stream_url", out)
        self.assertIn("player_url", out)

    def test_private_radar_uses_fixed_playlist(self):
        calls = []
        self.s.get_playlist_songs = lambda params: calls.append(params) or {
            "name": "私人雷达", "total": 1, "songs": ["1. Song - Artist (ID:1)"]}
        out = self.s.get_private_radar({})
        self.assertEqual(calls[0]["playlist_id"], self.s.PRIVATE_RADAR_ID)
        self.assertEqual(out["source"], "private_radar")
        self.assertIn("error", self.s.get_private_radar({"playlist_id": 0}))
        self.assertEqual(len(calls), 1)

    def test_liked_songs_details_and_paging(self):
        self.s.get_uid = lambda: "1"
        self.s.netease_request = lambda path, data=None, method="POST": {
            "code": 200, "ids": [i for i in range(1, 11)]
        }
        self.s._song_details = lambda ids: [
            {"id": i, "name": f"s{i}", "ar": [{"name": "a"}], "al": {"name": "al"}} for i in ids
        ]
        out = self.s.get_liked_songs({"offset": 2, "limit": 3, "details": True})
        self.assertEqual(out["count"], 10)
        self.assertEqual(out["song_ids"], [3, 4, 5])
        self.assertEqual(out["songs"][0], "3. s3 - a | Album: al (ID:3)")

    def test_liked_songs_uses_the_shared_uid_lookup(self):
        self.s.get_uid = lambda: "42"
        seen = {}

        def fake(path, data=None, method="POST"):
            seen["path"] = path
            return {"code": 200, "ids": [7]}

        self.s.netease_request = fake
        out = self.s.get_liked_songs({"details": False})
        self.assertEqual(out["song_ids"], [7])
        self.assertIn("uid=42", seen["path"])

    def test_vip_trial_clip_is_labeled(self):
        self.s.resolve_song_url = self._real_resolve_song_url
        self.s.netease_request = lambda path, data=None, method="POST": {
            "code": 200,
            "data": [{"url": "http://cdn.example/trial.mp3",
                      "freeTrialInfo": {"start": 0, "end": 30},
                      "br": 128000, "size": 1000, "type": "mp3", "level": "standard"}],
        }
        out = self.s.resolve_song_url(42)
        self.assertTrue(out["free_trial"])
        self.assertEqual(out["trial_info"], {"start": 0, "end": 30})
        playback = self.s.playback_payload(42)
        self.assertTrue(playback["free_trial"])

    def test_https_rewrite_keeps_original_cdn_url_for_the_proxy(self):
        self.s.resolve_song_url = self._real_resolve_song_url
        self.s.netease_request = lambda path, data=None, method="POST": {
            "code": 200,
            "data": [{"url": "http://cdn.example/a.mp3", "br": 320000, "size": 1,
                      "type": "mp3", "level": "standard"}],
        }
        out = self.s.resolve_song_url(42)
        self.assertEqual(out["url"], "https://cdn.example/a.mp3")
        self.assertEqual(out["source_url"], "http://cdn.example/a.mp3")

    def test_non_positive_and_non_ascii_song_ids_are_rejected(self):
        for bad in (-1, 0, "\u00b2", "\u0662"):
            out = self.s.get_song_url({"song_id": bad})
            self.assertIn("error", out)
            self.assertIsNotNone(self.s.stream_url_for(bad)[1])

    def test_media_url_rejects_non_http_schemes(self):
        import urllib.error
        import urllib.request
        self.s.resolve_song_url = self._real_resolve_song_url
        self.s.netease_request = lambda path, data=None, method="POST": {
            "code": 200, "data": [{"url": "file:///etc/passwd", "br": 128000, "size": 1, "type": "mp3"}],
        }
        self.s.netease_weapi = lambda path, payload=None: {"code": 200, "data": []}
        out = self.s.resolve_song_url(42)
        self.assertIn("error", out)
        handler = self.s._MediaRedirectHandler()
        base = urllib.request.Request("https://cdn.example/a.mp3")
        for bad in ("file:///etc/passwd", "ftp://cdn.example/a.mp3",
                    "https://user:pass@cdn.example/a.mp3",
                    "http://127.0.0.1/audio", "http://localhost/audio",
                    "http://[::1]/audio", "http://10.0.0.1/audio",
                    "http://127。0。0。1/audio", "http://127%2e0%2e0%2e1/audio"):
            self.assertFalse(self.s._valid_media_url(bad))
            with self.assertRaises(urllib.error.URLError):
                handler.redirect_request(base, None, 302, "Found", {}, bad)
            with self.assertRaises(urllib.error.URLError):
                self.s._media_urlopen(urllib.request.Request(bad))


class ProxyTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.upstream = http.server.ThreadingHTTPServer(("127.0.0.1", 0), RangeHandler)
        cls.upstream_port = cls.upstream.server_address[1]
        threading.Thread(target=cls.upstream.serve_forever, daemon=True).start()

        cls.s = load_server({"MCP_ALLOW_PRIVATE_MEDIA": "true"})
        cls.s.STREAM_SIGNER = StreamTokenSigner(STREAM_SECRET)
        cls.s.resolve_song_url = lambda song_id, level="standard": {
            "song_id": int(song_id),
            "url": f"http://127.0.0.1:{cls.upstream_port}/audio",
            "level": level, "expires_in": 300,
        }
        cls.server = cls.s.ThreadedHTTPServer(("127.0.0.1", 0), cls.s.MCPHandler)
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.upstream.shutdown()
        cls.upstream.server_close()

    def request(self, method, path, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request(method, path, headers=headers or {})
        resp = conn.getresponse()
        body = resp.read()
        conn.close()
        return resp.status, dict(resp.getheaders()), body

    def token(self, song_id=1, level="standard", now=None):
        return self.s.STREAM_SIGNER.sign(song_id, level, now=now)

    def test_full_stream(self):
        token = self.token()
        status, headers, body = self.request("GET", f"/stream/1?token={urllib.parse.quote(token)}")
        self.assertEqual(status, 200)
        self.assertEqual(body, STREAM_AUDIO)
        self.assertEqual(headers["Accept-Ranges"], "bytes")

    def test_range_stream(self):
        token = self.token()
        status, headers, body = self.request(
            "GET", f"/stream/1?token={urllib.parse.quote(token)}", {"Range": "bytes=10-19"})
        self.assertEqual(status, 206)
        self.assertEqual(body, STREAM_AUDIO[10:20])
        self.assertEqual(headers["Content-Range"], f"bytes 10-19/{len(STREAM_AUDIO)}")

    def test_range_416_preserves_content_range_without_retrying(self):
        token = self.token()
        with patch.object(self.s, "resolve_song_url", wraps=self.s.resolve_song_url) as resolve:
            status, headers, _ = self.request(
                "GET", f"/stream/1?token={urllib.parse.quote(token)}",
                {"Range": f"bytes={len(STREAM_AUDIO)}-"})
            self.assertEqual(status, 416)
            self.assertEqual(headers.get("Content-Range"), f"bytes */{len(STREAM_AUDIO)}")
            self.assertEqual(resolve.call_count, 1)
            head_status, head_headers, head_body = self.request(
                "HEAD", f"/stream/1?token={urllib.parse.quote(token)}",
                {"Range": f"bytes={len(STREAM_AUDIO)}-"})
            self.assertEqual(head_status, 416)
            self.assertEqual(head_headers.get("Content-Range"), f"bytes */{len(STREAM_AUDIO)}")
            self.assertEqual(head_body, b"")

    def test_range_416_normalizes_netease_bare_content_range(self):
        import io
        import urllib.error
        from email.message import Message
        hdrs = Message()
        hdrs["Content-Range"] = "*/4332717"
        err = urllib.error.HTTPError("http://cdn.example/a.mp3", 416, "Range Not Satisfiable", hdrs, io.BytesIO(b""))
        with patch.object(self.s, "_media_urlopen", side_effect=err):
            status, headers, _ = self.request(
                "GET", f"/stream/1?token={urllib.parse.quote(self.token())}", {"Range": "bytes=9999999-"})
        self.assertEqual(status, 416)
        self.assertEqual(headers.get("Content-Range"), "bytes */4332717")

    def test_multi_range_is_ignored(self):
        token = self.token()
        status, headers, body = self.request(
            "GET", f"/stream/1?token={urllib.parse.quote(token)}",
            {"Range": "bytes=0-1,5-6"})
        self.assertEqual(status, 200)
        self.assertEqual(body, STREAM_AUDIO)
        self.assertEqual(headers["Accept-Ranges"], "bytes")

    def test_invalid_tokens_and_song_ids(self):
        token = self.token(1)
        self.assertEqual(self.request("GET", "/stream/1?token=bad")[0], 403)
        self.assertEqual(self.request("GET", "/stream/2?token=" + urllib.parse.quote(token))[0], 403)
        expired = self.token(now=time.time() - 7200)
        self.assertEqual(self.request("GET", "/stream/1?token=" + urllib.parse.quote(expired))[0], 403)
        self.assertEqual(self.request("GET", "/stream/not-a-number?token=x")[0], 404)
        self.assertEqual(self.request("GET", "/stream/0?token=x")[0], 404)
        self.assertEqual(self.request("GET", "/stream/%C2%B2?token=x")[0], 404)

    def test_range_without_bounds_is_ignored(self):
        token = self.token()
        status, headers, body = self.request(
            "GET", f"/stream/1?token={urllib.parse.quote(token)}", {"Range": "bytes=-"})
        self.assertEqual(status, 200)
        self.assertEqual(body, STREAM_AUDIO)
        self.assertEqual(headers["Accept-Ranges"], "bytes")

    def test_head_stream(self):
        token = self.token()
        status, headers, body = self.request(
            "HEAD", f"/stream/1?token={urllib.parse.quote(token)}")
        self.assertEqual(status, 200)
        self.assertEqual(body, b"")
        self.assertEqual(int(headers["Content-Length"]), len(STREAM_AUDIO))

    def test_head_errors_have_no_wire_body(self):
        with patch.object(self.s, "resolve_song_url", return_value={"error": "unavailable"}):
            for path, status in (("/stream/1", 403), ("/stream/invalid", 404),
                                 ("/stream/1?token=" + self.token(), 502)):
                with self.subTest(status=status), socket.create_connection(("127.0.0.1", self.port), 5) as conn:
                    conn.sendall(f"HEAD {path} HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n".encode())
                    with conn.makefile("rb") as stream:
                        headers, body = stream.read().split(b"\r\n\r\n", 1)
                    self.assertEqual(int(headers.split()[1]), status)
                    self.assertIn(b"Content-Length:", headers)
                    self.assertEqual(body, b"")

    def test_player_page(self):
        token = self.token(3)
        path = "/player?" + urllib.parse.urlencode({"song_id": "3", "token": token,
                                                   "title": "Title", "artist": "Artist"})
        status, _, body = self.request("GET", path)
        self.assertEqual(status, 200)
        text = body.decode()
        self.assertIn("Title", text)
        self.assertIn("/stream/3?token=", text)
        self.assertEqual(self.request("GET", "/player?song_id=3&token=bad")[0], 403)

    def test_player_rejects_unicode_digits_without_crashing(self):
        status, _, body = self.request("GET", "/player?song_id=%C2%B2&token=abc")
        self.assertEqual(status, 403)
        self.assertIn("播放链接无效", body.decode())

    def test_server_proxy_prefers_original_cdn_scheme(self):
        original = self.s.resolve_song_url
        self.s.resolve_song_url = lambda song_id, level="standard": {
            "song_id": int(song_id),
            "url": "https://127.0.0.1:1/audio",
            "source_url": f"http://127.0.0.1:{self.upstream_port}/audio",
            "level": level,
            "expires_in": 300,
        }
        try:
            token = self.token(77)
            status, _, body = self.request(
                "GET", f"/stream/77?token={urllib.parse.quote(token)}")
            self.assertEqual(status, 200)
            self.assertEqual(body, STREAM_AUDIO)
        finally:
            self.s.resolve_song_url = original

    def test_server_proxy_falls_back_to_public_url(self):
        original = self.s.resolve_song_url
        self.s.resolve_song_url = lambda song_id, level="standard": {
            "song_id": int(song_id),
            "source_url": "http://127.0.0.1:1/audio",
            "url": f"http://127.0.0.1:{self.upstream_port}/audio",
            "level": level,
            "expires_in": 300,
        }
        try:
            token = self.token(78)
            status, _, body = self.request(
                "GET", f"/stream/78?token={urllib.parse.quote(token)}")
            self.assertEqual(status, 200)
            self.assertEqual(body, STREAM_AUDIO)
        finally:
            self.s.resolve_song_url = original


if __name__ == "__main__":
    unittest.main()
