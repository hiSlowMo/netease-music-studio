"""Read-only mode, scope gating, and startup configuration checks."""
import unittest

from helpers import load_server


class PermissionTest(unittest.TestCase):
    def setUp(self):
        self.s = load_server()

    def test_write_tools_are_marked(self):
        names = {tool["name"] for tool in self.s.TOOLS}
        self.assertTrue(self.s.WRITE_TOOLS.issubset(names | {
            "together_send_chat", "together_control", "together_queue_next", "together_leave"}))

    def test_read_only_blocks_every_auth_kind(self):
        self.s.READ_ONLY = True
        static = {"kind": "static", "scopes": ["netease.read", "netease.write"]}
        oauth = {"kind": "oauth", "scopes": ["netease.read", "netease.write"]}
        self.assertFalse(self.s.tool_allowed("create_playlist", static))
        self.assertFalse(self.s.tool_allowed("create_playlist", oauth))
        self.assertTrue(self.s.tool_allowed("get_private_radar", oauth))

    def test_oauth_read_scope_cannot_write(self):
        self.s.READ_ONLY = False
        read = {"kind": "oauth", "scopes": ["netease.read"]}
        write = {"kind": "oauth", "scopes": ["netease.read", "netease.write"]}
        self.assertFalse(self.s.tool_allowed("create_playlist", read))
        self.assertFalse(self.s.tool_allowed("send_private_message", read))
        self.assertTrue(self.s.tool_allowed("create_playlist", write))
        self.assertTrue(self.s.tool_allowed("get_private_radar", read))

    def test_startup_rejects_partial_or_unsafe_oauth(self):
        self.s.HOST = '127.0.0.1'
        old = (self.s.PUBLIC_URL, self.s.OAUTH_PASSWORD, self.s.AUTH_TOKEN,
               self.s.OAUTH_SIGNING_KEY, self.s.PRIVATE_RADAR_ID)
        try:
            self.s.PUBLIC_URL = "https://music.example.com"
            self.s.OAUTH_PASSWORD = ""
            with self.assertRaises(SystemExit):
                self.s.validate_startup()
            self.s.PUBLIC_URL = "http://music.example.com"
            self.s.OAUTH_PASSWORD = "x" * 16
            with self.assertRaises(SystemExit):
                self.s.validate_startup()
            self.s.PUBLIC_URL = "https://music.example.com"
            self.s.OAUTH_PASSWORD = "x" * 16
            self.s.AUTH_TOKEN = ""
            self.s.OAUTH_SIGNING_KEY = ""
            with self.assertRaises(SystemExit):
                self.s.validate_startup()
            self.s.AUTH_TOKEN = "short"
            with self.assertRaises(SystemExit):
                self.s.validate_startup()
            self.s.AUTH_TOKEN = ""
            self.s.OAUTH_SIGNING_KEY = "y" * 32
            self.s.validate_startup()
            self.s.OAUTH_PASSWORD = self.s.OAUTH_SIGNING_KEY
            with self.assertRaises(SystemExit):
                self.s.validate_startup()
            self.s.OAUTH_PASSWORD = "x" * 16
            for bad_url in (
                "https://user:" + "x" * 16 + "@music.example.com",
                "https://music.example.com:",
                "https://music.example.com?",
                "https://music.example.com#",
                "https://music.example.com:65536",
                "https://127.1",
            ):
                with self.subTest(bad_url=bad_url):
                    self.s.PUBLIC_URL = bad_url
                    with self.assertRaises(SystemExit):
                        self.s.validate_startup()
            self.s.PUBLIC_URL = "https://music.example.com"
            self.s.PRIVATE_RADAR_ID = "\u00b2"
            with self.assertRaises(SystemExit):
                self.s.validate_startup()
        finally:
            (self.s.PUBLIC_URL, self.s.OAUTH_PASSWORD, self.s.AUTH_TOKEN,
             self.s.OAUTH_SIGNING_KEY, self.s.PRIVATE_RADAR_ID) = old

    def test_non_loopback_startup_requires_auth_or_explicit_opt_in(self):
        for host in ('0.0.0.0', '192.0.2.4'):
            with self.subTest(host=host):
                configured = load_server({'MCP_HOST': host, 'MCP_READ_ONLY': 'true'})
                with self.assertRaisesRegex(SystemExit, 'non-loopback listener requires'):
                    configured.validate_startup()

        configurations = (
            {'MCP_HOST': '127.0.0.1'},
            {'MCP_HOST': 'localhost'},
            {'MCP_HOST': '0.0.0.0', 'MCP_ALLOW_UNAUTHENTICATED': 'true'},
            {'MCP_HOST': '0.0.0.0', 'MCP_AUTH_TOKEN': 'fixture-static-token'},
            {'MCP_HOST': '0.0.0.0', 'MCP_ACCESS_TOKEN': 'fixture-token-alias'},
            {'MCP_HOST': '0.0.0.0', 'MCP_PUBLIC_URL': 'https://music.example.test',
             'MCP_OAUTH_PASSWORD': 'fixture-oauth-password',
             'MCP_OAUTH_SIGNING_KEY': 'fixture-oauth-signing-key-value'},
        )
        for env in configurations:
            with self.subTest(env=env):
                load_server(env).validate_startup()


if __name__ == "__main__":
    unittest.main()
