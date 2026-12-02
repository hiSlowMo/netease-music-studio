"""OAuth HTTP routes and scope enforcement, on a real local server."""
import base64
import hashlib
import http.client
import json
import threading
import unittest
import urllib.parse

from helpers import load_server
from oauth import OAuthProvider, READ_SCOPE, WRITE_SCOPE

PUBLIC = "https://music.example.com"
PASSWORD = "correct horse battery staple"
SECRET = "s" * 32
VERIFIER = "A" * 64
CLIENT_REDIRECT = "https://client.example/callback"


def pkce_challenge():
    return base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).rstrip(b"=").decode()


class OAuthTransportTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.s = load_server()
        cls.s.AUTH_TOKEN = "test-token-0123456789"
        cls.s.OAUTH = OAuthProvider(public_url=PUBLIC, password=PASSWORD, signing_key=SECRET)
        cls.s.TOOL_DISPATCH["echo"] = lambda params: {"echo": params.get("x")}
        cls.server = cls.s.ThreadedHTTPServer(("127.0.0.1", 0), cls.s.MCPHandler)
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def request(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        h = {}
        if isinstance(body, dict):
            body = json.dumps(body)
            h["Content-Type"] = "application/json"
        elif isinstance(body, str):
            h["Content-Type"] = "application/x-www-form-urlencoded"
        h.update(headers or {})
        conn.request(method, path, body=body, headers=h)
        resp = conn.getresponse()
        raw = resp.read()
        conn.close()
        content_type = resp.headers.get("Content-Type", "")
        parsed = json.loads(raw) if raw and "json" in content_type else raw.decode("utf-8", "replace")
        return resp.status, dict(resp.getheaders()), parsed

    def register(self, scopes="netease.read"):
        status, _, body = self.request("POST", "/register", {
            "redirect_uris": [CLIENT_REDIRECT],
            "client_name": "HTTP test",
        })
        self.assertEqual(status, 201)
        return body["client_id"]

    def authorize_url(self, client_id, scope="netease.read"):
        query = urllib.parse.urlencode({
            "client_id": client_id,
            "redirect_uri": CLIENT_REDIRECT,
            "response_type": "code",
            "code_challenge": pkce_challenge(),
            "code_challenge_method": "S256",
            "resource": PUBLIC + "/mcp",
            "scope": scope,
            "state": "state-123",
        })
        return "/authorize?" + query

    def test_unauthorized_mcp_advertises_resource_metadata(self):
        status, headers, body = self.request("POST", "/mcp", {"jsonrpc": "2.0", "id": 1, "method": "ping"})
        self.assertEqual(status, 401)
        self.assertIn("resource_metadata=", headers.get("WWW-Authenticate", ""))
        self.assertEqual(body["error"], "Unauthorized")

    def test_metadata_endpoints(self):
        status, _, body = self.request("GET", "/.well-known/oauth-protected-resource")
        self.assertEqual(status, 200)
        self.assertEqual(body["resource"], PUBLIC + "/mcp")
        status, _, body = self.request("GET", "/.well-known/oauth-authorization-server")
        self.assertEqual(status, 200)
        self.assertEqual(body["issuer"], PUBLIC)
        self.assertIn("S256", body["code_challenge_methods_supported"])

    def test_read_only_oauth_flow_and_scope_enforcement(self):
        client_id = self.register()
        page_path = self.authorize_url(client_id)
        status, _, page = self.request("GET", page_path)
        self.assertEqual(status, 200)
        self.assertIn("部署密码", page)
        self.assertIn(CLIENT_REDIRECT, page)  # consent page shows the callback host
        self.assertNotIn("confirm_write", page)

        form = {
            "client_id": client_id,
            "redirect_uri": CLIENT_REDIRECT,
            "response_type": "code",
            "code_challenge": pkce_challenge(),
            "code_challenge_method": "S256",
            "resource": PUBLIC + "/mcp",
            "scope": "netease.read",
            "state": "state-123",
            "password": PASSWORD,
        }
        status, headers, _ = self.request("POST", "/authorize", urllib.parse.urlencode(form))
        self.assertEqual(status, 302)
        location = headers["Location"]
        self.assertTrue(location.startswith(CLIENT_REDIRECT + "?"))
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(location).query)
        self.assertEqual(query["state"], ["state-123"])
        code = query["code"][0]

        status, _, tokens = self.request("POST", "/token", urllib.parse.urlencode({
            "grant_type": "authorization_code",
            "client_id": client_id,
            "code": code,
            "redirect_uri": CLIENT_REDIRECT,
            "code_verifier": VERIFIER,
        }))
        self.assertEqual(status, 200)
        access = tokens["access_token"]
        self.assertEqual(tokens["scope"], READ_SCOPE)

        auth = {"Authorization": "Bearer " + access}
        status, _, body = self.request("POST", "/mcp", {
            "jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {},
        }, auth)
        self.assertEqual(status, 200)
        names = {tool["name"] for tool in body["result"]["tools"]}
        self.assertIn("get_private_radar", names)
        self.assertIn("get_song_url", names)
        self.assertNotIn("create_playlist", names)

        status, _, body = self.request("POST", "/mcp", {
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": "create_playlist", "arguments": {"name": "x"}},
        }, auth)
        self.assertEqual(status, 200)
        self.assertTrue(body["result"]["isError"])
        self.assertIn(WRITE_SCOPE, body["result"]["content"][0]["text"])

    def test_write_scope_requires_confirmation_and_is_exposed(self):
        client_id = self.register()
        form = {
            "client_id": client_id,
            "redirect_uri": CLIENT_REDIRECT,
            "response_type": "code",
            "code_challenge": pkce_challenge(),
            "code_challenge_method": "S256",
            "resource": PUBLIC + "/mcp",
            "scope": "netease.read netease.write",
            "password": PASSWORD,
        }
        status, _, page = self.request("POST", "/authorize", urllib.parse.urlencode(form))
        self.assertEqual(status, 200)
        self.assertIn("confirm_write", page)
        self.assertIn("请先勾选", page)

        form["confirm_write"] = "yes"
        status, headers, _ = self.request("POST", "/authorize", urllib.parse.urlencode(form))
        self.assertEqual(status, 302)

    def test_static_token_still_has_full_access(self):
        auth = {"Authorization": "Bearer test-token-0123456789"}
        status, _, body = self.request("POST", "/mcp", {
            "jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {},
        }, auth)
        self.assertEqual(status, 200)
        names = {tool["name"] for tool in body["result"]["tools"]}
        self.assertIn("create_playlist", names)

    def issue_access_token(self, scope):
        client_id = self.register()
        form = {
            "client_id": client_id,
            "redirect_uri": CLIENT_REDIRECT,
            "response_type": "code",
            "code_challenge": pkce_challenge(),
            "code_challenge_method": "S256",
            "resource": PUBLIC + "/mcp",
            "scope": scope,
            "password": PASSWORD,
            "confirm_write": "yes",
        }
        status, headers, _ = self.request("POST", "/authorize", urllib.parse.urlencode(form))
        self.assertEqual(status, 302)
        code = urllib.parse.parse_qs(urllib.parse.urlsplit(headers["Location"]).query)["code"][0]
        status, _, tokens = self.request("POST", "/token", urllib.parse.urlencode({
            "grant_type": "authorization_code",
            "client_id": client_id,
            "code": code,
            "redirect_uri": CLIENT_REDIRECT,
            "code_verifier": VERIFIER,
        }))
        self.assertEqual(status, 200)
        return tokens["access_token"]

    def test_read_only_blocks_write_scoped_oauth_call(self):
        access = self.issue_access_token("netease.read netease.write")
        old = self.s.READ_ONLY
        self.s.READ_ONLY = True
        try:
            auth = {"Authorization": "Bearer " + access}
            status, _, body = self.request("POST", "/mcp", {
                "jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {},
            }, auth)
            self.assertEqual(status, 200)
            names = {tool["name"] for tool in body["result"]["tools"]}
            self.assertNotIn("create_playlist", names)
            self.assertIn("get_private_radar", names)

            status, _, body = self.request("POST", "/mcp", {
                "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {"name": "create_playlist", "arguments": {"name": "x"}},
            }, auth)
            self.assertEqual(status, 200)
            self.assertTrue(body["result"]["isError"])
            self.assertIn("read-only", body["result"]["content"][0]["text"])
        finally:
            self.s.READ_ONLY = old

    def test_environment_read_only_oauth(self):
        configured = load_server({"MCP_PUBLIC_URL": PUBLIC, "MCP_OAUTH_PASSWORD": PASSWORD,
                                  "MCP_OAUTH_SIGNING_KEY": SECRET, "MCP_READ_ONLY": "true"})
        configured.validate_startup()
        with configured.ThreadedHTTPServer(("127.0.0.1", 0), configured.MCPHandler) as server:
            self.port = server.server_port
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                metadata = self.request("GET", "/.well-known/oauth-authorization-server")[2]
                self.assertEqual(metadata["scopes_supported"], [READ_SCOPE])
                self.assertEqual(self.request("GET", self.authorize_url(self.register(), WRITE_SCOPE))[0], 400)
                auth = {"Authorization": "Bearer " + self.issue_access_token(READ_SCOPE)}
                status, _, body = self.request("POST", "/mcp", {
                    "jsonrpc": "2.0", "id": 1, "method": "tools/list"}, auth)
                self.assertEqual(status, 200)
                names = {tool["name"] for tool in body["result"]["tools"]}
                self.assertIn("get_song_url", names)
                self.assertNotIn("create_playlist", names)
            finally:
                server.shutdown()

    def test_trust_proxy_uses_rightmost_forwarded_for(self):
        old_trust = self.s.TRUST_PROXY
        old_oauth = self.s.OAUTH
        self.s.TRUST_PROXY = True
        self.s.OAUTH = OAuthProvider(public_url=PUBLIC, password=PASSWORD, signing_key=SECRET)
        try:
            client_id = self.register()
            form = {
                "client_id": client_id,
                "redirect_uri": CLIENT_REDIRECT,
                "response_type": "code",
                "code_challenge": pkce_challenge(),
                "code_challenge_method": "S256",
                "resource": PUBLIC + "/mcp",
                "scope": "netease.read",
                "state": "state-123",
                "password": "wrong",
            }
            for _ in range(5):
                status, _, _ = self.request(
                    "POST", "/authorize", urllib.parse.urlencode(form),
                    {"X-Forwarded-For": "198.51.100.1, 203.0.113.9"})
                self.assertEqual(status, 200)
            form["password"] = PASSWORD
            status, _, _ = self.request(
                "POST", "/authorize", urllib.parse.urlencode(form),
                {"X-Forwarded-For": "198.51.100.2, 203.0.113.9"})
            self.assertEqual(status, 429)
            status, _, _ = self.request(
                "POST", "/authorize", urllib.parse.urlencode(form),
                {"X-Forwarded-For": "198.51.100.3, 203.0.113.10"})
            self.assertEqual(status, 302)
        finally:
            self.s.TRUST_PROXY = old_trust
            self.s.OAUTH = old_oauth

    def test_non_ascii_bearer_is_401_not_a_crash(self):
        status, _, body = self.request(
            "POST", "/mcp", {"jsonrpc": "2.0", "id": 1, "method": "ping"},
            {"Authorization": "Bearer abc.\xe9"})
        self.assertEqual(status, 401)
        self.assertEqual(body["error"], "Unauthorized")

    def test_token_rejects_bad_verifier(self):
        client_id = self.register()
        page_path = self.authorize_url(client_id)
        form = {
            "client_id": client_id,
            "redirect_uri": CLIENT_REDIRECT,
            "response_type": "code",
            "code_challenge": pkce_challenge(),
            "code_challenge_method": "S256",
            "resource": PUBLIC + "/mcp",
            "scope": "netease.read",
            "password": PASSWORD,
        }
        _, headers, _ = self.request("POST", "/authorize", urllib.parse.urlencode(form))
        code = urllib.parse.parse_qs(urllib.parse.urlsplit(headers["Location"]).query)["code"][0]
        status, _, body = self.request("POST", "/token", urllib.parse.urlencode({
            "grant_type": "authorization_code",
            "client_id": client_id,
            "code": code,
            "redirect_uri": CLIENT_REDIRECT,
            "code_verifier": "B" * 64,
        }))
        self.assertEqual(status, 400)
        self.assertEqual(body["error"], "invalid_grant")

    def test_authorize_post_rejects_cross_site_origin(self):
        client_id = self.register()
        form = urllib.parse.urlencode({
            "client_id": client_id,
            "redirect_uri": CLIENT_REDIRECT,
            "response_type": "code",
            "code_challenge": pkce_challenge(),
            "code_challenge_method": "S256",
            "resource": PUBLIC + "/mcp",
            "scope": "netease.read",
            "password": PASSWORD,
        })
        self.assertEqual(self.request("POST", "/authorize", form, {"Origin": "https://evil.example"})[0], 403)
        self.assertEqual(self.request("POST", "/authorize", form, {"Origin": "null"})[0], 403)
        self.assertEqual(self.request("POST", "/authorize", form, {"Sec-Fetch-Site": "cross-site"})[0], 403)
        st_get, h_get, _ = self.request("GET", self.authorize_url(client_id))
        self.assertEqual((st_get, h_get.get("Referrer-Policy")), (200, "same-origin"))
        self.assertNotIn("form-action", h_get.get("Content-Security-Policy", ""))
        self.assertIn("frame-ancestors 'none'", h_get.get("Content-Security-Policy", ""))
        self.assertEqual(
            self.request("POST", "/authorize", form, {"Origin": "null", "Sec-Fetch-Site": "same-origin"})[0],
            302,
        )

    def test_token_accepts_basic_auth_client_id(self):
        client_id = self.register()
        form = urllib.parse.urlencode({
            "client_id": client_id,
            "redirect_uri": CLIENT_REDIRECT,
            "response_type": "code",
            "code_challenge": pkce_challenge(),
            "code_challenge_method": "S256",
            "resource": PUBLIC + "/mcp",
            "scope": "netease.read",
            "password": PASSWORD,
        })
        st, hdrs, _ = self.request("POST", "/authorize", form)
        self.assertEqual(st, 302)
        code = urllib.parse.parse_qs(urllib.parse.urlsplit(hdrs["Location"]).query)["code"][0]
        basic = base64.b64encode((urllib.parse.quote_plus(client_id) + ":").encode()).decode()
        st_tok, _, tok = self.request(
            "POST", "/token",
            urllib.parse.urlencode({
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": CLIENT_REDIRECT,
                "code_verifier": VERIFIER,
            }),
            {"Authorization": "Basic " + basic},
        )
        self.assertEqual(st_tok, 200)
        self.assertIn("access_token", tok)


if __name__ == "__main__":
    unittest.main()
