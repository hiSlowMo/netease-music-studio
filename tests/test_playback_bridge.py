"""Test the loopback playback bridge without a real account or a desktop."""

import http.client
import json
import secrets
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from helpers import load_server, rpc_call, serve_local
from playback_bridge import BridgeError, PlaybackBridge, bridge_token, is_playback_call, relay_server


class PlaybackBridgeTest(unittest.TestCase):
    def setUp(self):
        self.mac_token = secrets.token_urlsafe(32)
        self.relay_token = secrets.token_urlsafe(32)
        self.mac = load_server({"MCP_HOST": "127.0.0.1", "MCP_AUTH_TOKEN": self.mac_token})
        self.cloud = load_server({"MCP_HOST": "127.0.0.1", "MCP_AUTH_TOKEN": secrets.token_urlsafe(32)})

    def test_round_trip_preserves_target_and_mcp_result(self):
        with (serve_local(self.mac.ThreadedHTTPServer(("127.0.0.1", 0), self.mac.MCPHandler)) as mcp_port,
              serve_local(relay_server(0, self.relay_token, mcp_port, self.mac_token)) as relay_port,
              serve_local(self.cloud.ThreadedHTTPServer(("127.0.0.1", 0), self.cloud.MCPHandler)) as cloud_port,
              patch.dict(self.mac.TOOL_DISPATCH, {
                  "pause_song": lambda params: {"target": params["target"], "status": "paused"},
                  "get_playback_state": lambda params: {"status": "playing", "backend": "mpv"},
              })):
            self.cloud.REMOTE_PLAYBACK = PlaybackBridge(relay_port, self.relay_token)
            result, failed = rpc_call(cloud_port, "pause_song", {"target": "macos"}, self.cloud.AUTH_TOKEN)
            self.assertFalse(failed)
            self.assertEqual(result, {"target": "macos", "status": "paused", "playback_host": "paired_mac"})
            result, failed = rpc_call(cloud_port, "get_playback_state", {}, self.cloud.AUTH_TOKEN)
            self.assertFalse(failed)
            self.assertEqual(result, {"status": "playing", "backend": "mpv", "playback_host": "paired_mac"})

    def test_relay_rejects_wrong_token_nonplayback_tools_and_iphone(self):
        with (serve_local(relay_server(0, self.relay_token, 1, self.mac_token)) as port,
              patch("playback_bridge._post") as upstream):
            for token, name, arguments, http_status in (
                (self.mac_token, "pause_song", {"target": "macos"}, 401),
                (self.relay_token, "send_private_message", {}, 403),
                (self.relay_token, "get_app_playback_link", {}, 403),
                (self.relay_token, "play_song", {"target": "ios"}, 403),
            ):
                with self.subTest(name=name, http_status=http_status):
                    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                    try:
                        connection.request("POST", "/playback", json.dumps({"name": name, "arguments": arguments}),
                                           {"Authorization": "Bearer " + token})
                        response = connection.getresponse()
                        response.read()
                        self.assertEqual(response.status, http_status)
                    finally:
                        connection.close()
            upstream.assert_not_called()

    def test_cloud_auth_applies_before_bridge_and_ios_does_not_cross_it(self):
        with (patch.object(self.cloud, "REMOTE_PLAYBACK") as bridge,
              patch.object(self.cloud, "_fetch_song_details", return_value=([], None))):
            scope = {"kind": "oauth", "scopes": [self.cloud.READ_SCOPE]}
            self.assertTrue(self.cloud.call_tool("pause_song", {"target": "macos"}, scope)["isError"])
            self.cloud.READ_ONLY = True
            self.assertTrue(self.cloud.call_tool("pause_song", {"target": "macos"})["isError"])
            link = self.cloud.call_tool("get_app_playback_link", {"song_id": 101}, scope)
            self.assertEqual(link["structuredContent"]["target"], "ios")
            self.cloud.READ_ONLY = False
            link = self.cloud.call_tool("play_song", {"target": "ios", "song_id": 101})
            self.assertEqual(link["structuredContent"]["target"], "ios")
            bridge.call.assert_not_called()

    def test_offline_mac_error_does_not_launch_another_player(self):
        with (patch.object(self.cloud, "REMOTE_PLAYBACK") as bridge,
              patch.object(self.cloud, "_player_action") as mpv):
            bridge.call.side_effect = BridgeError("The paired Mac did not respond.")
            result = self.cloud.call_tool("resume_song", {})
            self.assertTrue(result["isError"])
            payload = json.loads(result["content"][0]["text"])
            self.assertEqual(payload["target"], "macos")
            self.assertEqual(payload["playback_host"], "paired_mac")
            self.assertIn("did not respond", payload["error"])
            explicit_mpv = self.cloud.call_tool("resume_song", {"target": "mcp_host"})
            self.assertEqual(json.loads(explicit_mpv["content"][0]["text"])["target"], "mcp_host")
            mpv.assert_not_called()

    def test_is_playback_call_defaults_to_macos_and_excludes_ios_or_invalid(self):
        self.assertTrue(is_playback_call("play_song", {"song_id": 101}))
        self.assertTrue(is_playback_call("play_song", {"song_id": 101, "target": "macos"}))
        self.assertTrue(is_playback_call("play_song", {"song_id": 101, "target": "mcp_host"}))
        self.assertFalse(is_playback_call("play_song", {"song_id": 101, "target": "ios"}))
        self.assertFalse(is_playback_call("play_song", {"song_id": 101, "target": "auto"}))

    def test_startup_requires_a_private_token_and_disallows_a_second_player(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "token"
            path.write_text(self.relay_token, encoding="ascii")
            path.chmod(0o644)
            with self.assertRaises(ValueError):
                bridge_token(path)
            path.chmod(0o600)
            self.cloud.PLAYBACK_BRIDGE_PORT = "13457"
            self.cloud.PLAYBACK_BRIDGE_TOKEN_FILE = str(path)
            self.cloud.validate_startup()
            self.assertEqual(self.cloud.REMOTE_PLAYBACK.port, 13457)
            self.cloud.PLAYER_ENABLED = True
            with self.assertRaisesRegex(SystemExit, "Disable the cloud host"):
                self.cloud.validate_startup()


if __name__ == "__main__":
    unittest.main()
