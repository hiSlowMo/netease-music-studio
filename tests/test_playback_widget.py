"""Verify the iPhone handoff through the authenticated MCP transport."""

import http.client
import json
import secrets
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from helpers import load_server, serve_local


class PlaybackWidgetTest(unittest.TestCase):
    def setUp(self):
        self.token = secrets.token_urlsafe(32)
        self.core = load_server({"MCP_HOST": "127.0.0.1", "MCP_AUTH_TOKEN": self.token})
        self.server = self.core.ThreadedHTTPServer(("127.0.0.1", 0), self.core.MCPHandler)

    def rpc(self, port, method, params=None, *, auth=True):
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
        if auth:
            headers["Authorization"] = f"Bearer {self.token}"
        request = {"jsonrpc": "2.0", "method": method, "id": 1, "params": params or {}}
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            connection.request("POST", "/mcp", body=json.dumps(request), headers=headers)
            response = connection.getresponse()
            return response.status, response.read()
        finally:
            connection.close()

    def result(self, port, method, params=None):
        status, body = self.rpc(port, method, params)
        self.assertEqual(status, 200)
        return json.loads(body)["result"]

    def test_advertises_only_the_read_only_handoff_card(self):
        self.core.READ_ONLY = True
        with serve_local(self.server) as port:
            initialize = self.result(port, "initialize")
            self.assertIn("resources", initialize["capabilities"])
            tools = {tool["name"]: tool for tool in self.result(port, "tools/list")["tools"]}
            handoff = tools["get_app_playback_link"]
            self.assertTrue(handoff["annotations"]["readOnlyHint"])
            self.assertNotIn("play_song", tools)
            uri = handoff["_meta"]["ui"]["resourceUri"]
            self.assertEqual(handoff["_meta"]["openai/outputTemplate"], uri)
            resource = self.result(port, "resources/list")["resources"][0]
            self.assertEqual(resource["uri"], uri)
            self.assertEqual(resource["mimeType"], "text/html;profile=mcp-app")
            content = self.result(port, "resources/read", {"uri": uri})["contents"][0]
        self.assertEqual(content["uri"], uri)
        self.assertEqual(content["mimeType"], resource["mimeType"])
        self.assertIn("在网易云音乐中打开", content["text"])
        self.assertEqual(content["_meta"]["ui"]["csp"], {"connectDomains": [], "resourceDomains": []})
        self.assertEqual(content["_meta"]["openai/widgetCSP"]["redirect_domains"],
                         ["https://m.music.163.com", "https://y.music.163.com"])

    def test_only_the_registered_resource_is_readable_and_auth_still_applies(self):
        with serve_local(self.server) as port:
            status, _ = self.rpc(port, "resources/read", {"uri": self.core.WIDGET_RESOURCE["uri"]}, auth=False)
            self.assertEqual(status, 401)
            for uri, error_code in (("file:///etc/passwd", -32002), ("ui://widget/../.env", -32002),
                                    (self.core.WIDGET_RESOURCE["uri"] + "?x=1", -32002), (123, -32602)):
                with self.subTest(uri=uri):
                    _, body = self.rpc(port, "resources/read", {"uri": uri})
                    self.assertEqual(json.loads(body)["error"]["code"], error_code)

    def test_handoff_returns_official_links_cover_and_never_controls_a_player(self):
        song = {"id": 101, "name": "Fixture", "ar": [{"name": "Band"}],
                "al": {"id": 102, "name": "Album", "picUrl": "https://p1.music.126.net/test.jpg"}}
        with (serve_local(self.server) as port,
              patch.object(self.core, "_fetch_song_details", return_value=([song], None)),
              patch.object(self.core, "_playback_cover_content",
                           return_value={"type": "image", "mimeType": "image/jpeg", "data": "/9j/"}) as cover,
              patch.object(self.core.MAC_PLAYER, "play") as mac,
              patch.object(self.core, "_player_action") as host):
            listing = self.result(port, "tools/list")
            tools = {tool["name"]: tool for tool in listing["tools"]}
            self.assertNotIn("_meta", tools["play_song"])
            result = self.result(port, "tools/call", {"name": "get_app_playback_link",
                                                       "arguments": {"song_id": 101}})
        output = result["structuredContent"]
        self.assertEqual(json.loads(result["content"][0]["text"]), output)
        self.assertEqual(set(output), set(tools["get_app_playback_link"]["outputSchema"]["required"]))
        self.assertEqual(output["track"]["album"], "Album")
        self.assertEqual(result["content"][1]["type"], "image")
        self.assertEqual(output["status"], "awaiting_user")
        self.assertTrue(output["requires_user_action"])
        self.assertFalse(output["playback_verified"])
        url = urlsplit(output["url"])
        self.assertEqual((url.scheme, url.netloc, url.path), ("https", "m.music.163.com", "/m/applink/"))
        self.assertEqual(parse_qs(url.query), {"scheme": ["orpheus://song/101"]})
        self.assertEqual(output["web_url"], "https://y.music.163.com/m/song?id=101")
        cover.assert_called_once_with(output["track"])
        mac.assert_not_called()
        host.assert_not_called()
