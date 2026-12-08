"""QR code encoder, NetEase QR login, cookie refresh, and /login HTTP routes."""
import http.client
import json
import os
import re
import stat
import tempfile
import threading
import unittest
import urllib.parse

from helpers import load_server
from oauth import OAuthProvider
import qrlogin


class QREncoderAndCookieTest(unittest.TestCase):
    def test_encode_qr_dimensions_and_renders(self):
        url = "https://music.163.com/login?codekey=" + "test" * 9
        matrix = qrlogin.encode_qr(url)
        self.assertEqual(len(matrix), 33)  # Version 4
        self.assertTrue(all(len(row) == 33 for row in matrix))
        svg = qrlogin.render_qr_svg(matrix)
        self.assertTrue(svg.startswith("<svg ") and svg.endswith("</svg>"))
        self.assertIn("<path d=", svg)
        term = qrlogin.render_qr_terminal(matrix)
        self.assertIn("█", term)
        with self.assertRaises(ValueError):
            qrlogin.encode_qr("x" * 300)

    def test_parse_set_cookies_filters_deleted_and_scoped_paths(self):
        headers = [
            "MUSIC_U=u_secret_val; Max-Age=15552000; Path=/; Domain=.music.163.com",
            "__csrf=csrf_secret_val; Max-Age=1296010; Path=/; Domain=.music.163.com",
            "MUSIC_SNS=; Max-Age=0; Path=/",
            "MUSIC_A_T=telemetry; Max-Age=999999; Path=/api/clientlog; Domain=.music.163.com",
            "MUSIC_R_U=refresh_only; Max-Age=15552000; Path=/api/login/token/refresh",
            "BAD=val\r\nInjected: 1; Path=/",
        ]
        parsed = qrlogin.parse_set_cookies(headers)
        self.assertEqual(parsed, {"MUSIC_U": "u_secret_val", "__csrf": "csrf_secret_val"})

    def test_save_cookie_to_env_preserves_other_vars_and_mode_600(self):
        with tempfile.TemporaryDirectory() as tmp:
            env_path = os.path.join(tmp, ".env")
            with open(env_path, "w", encoding="utf-8") as f:
                f.write("# comment\nNETEASE_COOKIE=MUSIC_U=old\nNETEASE_CSRF=stale_csrf\nNETEASE_UID=1000001\nMCP_AUTH_TOKEN=keepme\n")
            qrlogin.save_cookie_to_env(env_path, "MUSIC_U=new_u; __csrf=new_csrf")
            with open(env_path, encoding="utf-8") as f:
                text = f.read()
            self.assertIn("# comment\n", text)
            self.assertIn("NETEASE_COOKIE=MUSIC_U=new_u; __csrf=new_csrf\n", text)
            self.assertNotIn("NETEASE_CSRF=stale_csrf", text)
            self.assertNotIn("NETEASE_UID=", text)
            self.assertIn("MCP_AUTH_TOKEN=keepme\n", text)
            self.assertEqual(stat.S_IMODE(os.stat(env_path).st_mode), 0o600)
            # A key ending in __csrf is not the __csrf cookie; keep separate NETEASE_CSRF.
            qrlogin.save_cookie_to_env(env_path, "MUSIC_U=only_u; foo__csrf=1", csrf="separate_csrf")
            with open(env_path, encoding="utf-8") as f:
                text2 = f.read()
            self.assertIn("NETEASE_CSRF=separate_csrf\n", text2)
            with self.assertRaises(ValueError):
                qrlogin.save_cookie_to_env(env_path, "MUSIC_U=bad\nEVIL=1")

    def test_parse_set_cookies_rejects_foreign_domains_and_bad_names(self):
        headers = [
            "MUSIC_U=ok_u; Path=/; Domain=.music.163.com",
            "EVIL=steal; Path=/; Domain=.evil.example",
            "BAD NAME=x; Path=/",
            "NUL=a\x00b; Path=/",
        ]
        self.assertEqual(qrlogin.parse_set_cookies(headers), {"MUSIC_U": "ok_u"})

    def test_qr_session_does_not_leak_active_cookie(self):
        s = load_server()
        s.NETEASE_COOKIE = "MUSIC_U=existing_user; __csrf=existing_csrf"
        seen_cookies = []

        def fake_weapi(path, payload=None):
            seen_cookies.append((path, s.current_cookie(), s.get_csrf()))
            if path == "/login/qrcode/unikey":
                return {"code": 200, "unikey": "u123"}, []
            return {"code": 801}, []

        s._weapi_request = fake_weapi
        qr = qrlogin.create_qr_session(s)
        self.assertEqual(qr["unikey"], "u123")
        res = qrlogin.poll_qr_session(s, "u123")
        self.assertEqual(res["status"], "waiting")
        self.assertEqual(seen_cookies, [
            ("/login/qrcode/unikey", "", ""),
            ("/login/qrcode/client/login", "", ""),
        ])

    def test_refresh_netease_cookie_merges_and_clears_caches(self):
        with tempfile.TemporaryDirectory() as tmp:
            env_path = os.path.join(tmp, ".env")
            s = load_server()
            s._DOTENV_PATH = env_path
            s.NETEASE_COOKIE = "MUSIC_U=old_u"
            s._UID_CACHE["uid"] = (0, "123")
            s._STREAM_CACHE[(1, "standard")] = (0, {"url": "http://x"})
            s._weapi_request = lambda path, payload=None: (
                {"code": 200},
                [
                    "MUSIC_U=fresh_u; Max-Age=15552000; Path=/",
                    "__csrf=fresh_csrf; Max-Age=1296010; Path=/",
                    "MUSIC_A_T=skip; Path=/api/clientlog",
                ],
            )
            res = qrlogin.refresh_netease_cookie(s, persist=True, env_path=env_path)
            self.assertTrue(res["ok"])
            self.assertTrue(res["updated"])
            self.assertEqual(s.NETEASE_COOKIE, "MUSIC_U=fresh_u; __csrf=fresh_csrf")
            self.assertEqual(s._UID_CACHE, {})
            self.assertEqual(s._STREAM_CACHE, {})
            with open(env_path, encoding="utf-8") as f:
                saved = f.read()
            self.assertIn("NETEASE_COOKIE=MUSIC_U=fresh_u; __csrf=fresh_csrf", saved)

    def test_refresh_netease_cookie_rejects_concurrent_account_switch(self):
        with tempfile.TemporaryDirectory() as tmp:
            env_path = os.path.join(tmp, ".env")
            s = load_server()
            s._DOTENV_PATH = env_path
            s.NETEASE_COOKIE = "MUSIC_U=account_a"

            def fake_weapi(path, payload=None):
                # Another login replaces the active account while refresh is in flight.
                s.apply_netease_cookie("MUSIC_U=account_b; __csrf=csrf_b", persist=False)
                return {"code": 200}, ["MUSIC_U=stale_a_rotated; Path=/"]

            s._weapi_request = fake_weapi
            res = qrlogin.refresh_netease_cookie(s, persist=True, env_path=env_path)
            self.assertFalse(res["ok"])
            self.assertEqual(s.NETEASE_COOKIE, "MUSIC_U=account_b; __csrf=csrf_b")
            self.assertFalse(os.path.exists(env_path))

    def test_cli_env_path_loads_its_own_credentials(self):
        with tempfile.TemporaryDirectory() as tmp:
            env_path = os.path.join(tmp, "alternate.env")
            with open(env_path, "w", encoding="utf-8") as f:
                f.write("NETEASE_COOKIE=MUSIC_U=target_u; __csrf=target_csrf\n")
                f.write("NETEASE_CSRF=separate_csrf\n")
                f.write("NETEASE_UID=321\n")
            s = load_server()
            old_env = {k: os.environ.get(k) for k in
                       ("NETEASE_COOKIE", "NETEASE_CSRF", "NETEASE_UID")}
            try:
                s.NETEASE_COOKIE = "MUSIC_U=wrong_default"
                s.NETEASE_CSRF = "wrong_csrf"
                s.NETEASE_UID = "123"
                s._load_cli_env(env_path)
                self.assertEqual(s.NETEASE_COOKIE, "MUSIC_U=target_u; __csrf=target_csrf")
                self.assertEqual(s.NETEASE_CSRF, "separate_csrf")
                self.assertEqual(s.NETEASE_UID, "321")
                self.assertEqual(s.resolve_env_path(), os.path.abspath(env_path))
            finally:
                for key, value in old_env.items():
                    if value is None:
                        os.environ.pop(key, None)
                    else:
                        os.environ[key] = value

    def test_apply_cookie_rejects_control_characters_before_mutating(self):
        s = load_server()
        s.NETEASE_COOKIE = "MUSIC_U=original; __csrf=original_csrf"
        s.NETEASE_CSRF = "original_csrf"
        for cookie, csrf in (
            ("MUSIC_U=new\r\nInjected: 1", ""),
            ("MUSIC_U=new; __csrf=x", "ok\r\nInjected: 1"),
        ):
            with self.subTest(cookie=cookie, csrf=csrf), self.assertRaises(ValueError):
                s.apply_netease_cookie(cookie, csrf=csrf, persist=False)
            self.assertEqual(s.NETEASE_COOKIE, "MUSIC_U=original; __csrf=original_csrf")
            self.assertEqual(s.NETEASE_CSRF, "original_csrf")


class WebLoginTransportTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env_path = os.path.join(self.tmp.name, ".env")
        self.s = load_server()
        self.s._DOTENV_PATH = self.env_path
        self.s.AUTH_TOKEN = "test" * 8
        self.s.PUBLIC_URL = ""
        self.s.OAUTH = None
        self.poll_seq = []
        self.qr_key = "test" * 4

        def fake_weapi(path, payload=None):
            if path == "/login/qrcode/unikey":
                return {"code": 200, "unikey": self.qr_key}, []
            if path == "/login/qrcode/client/login":
                return self.poll_seq.pop(0)
            if path == "/login/token/refresh":
                return {"code": 200}, [
                    "MUSIC_U=refreshed_u; Max-Age=15552000; Path=/",
                    "__csrf=refreshed_csrf; Max-Age=1296010; Path=/",
                ]
            if path == "/nuser/account/get":
                jar = self.s._parse_cookie(self.s.current_cookie())
                if jar.get("MUSIC_U"):
                    return {"code": 200, "account": {"id": 9, "vipType": 11}, "profile": {"nickname": "Tester"}}, []
                return {"code": 200, "account": None, "profile": None}, []
            return {"code": 404}, []

        self.s._weapi_request = fake_weapi
        self.server = self.s.ThreadedHTTPServer(("127.0.0.1", 0), self.s.MCPHandler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def request(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        h = dict(headers or {})
        if isinstance(body, dict):
            body = json.dumps(body)
            h.setdefault("Content-Type", "application/json")
        elif isinstance(body, str):
            h.setdefault("Content-Type", "application/x-www-form-urlencoded")
        conn.request(method, path, body=body, headers=h)
        resp = conn.getresponse()
        raw = resp.read()
        hdrs = dict(resp.getheaders())
        conn.close()
        return resp.status, hdrs, raw

    def login_and_get_cookie_csrf(self, secret=None):
        secret = secret or self.s.AUTH_TOKEN
        st, hdrs, _ = self.request("POST", "/login", urllib.parse.urlencode({"password": secret}))
        self.assertEqual(st, 303)
        cookie_hdr = hdrs["Set-Cookie"]
        self.assertIn("HttpOnly", cookie_hdr)
        self.assertIn("SameSite=Strict", cookie_hdr)
        self.assertIn("Path=/login", cookie_hdr)
        cookie_pair = cookie_hdr.split(";", 1)[0]
        st2, hdrs2, body2 = self.request("GET", "/login", headers={"Cookie": cookie_pair})
        self.assertEqual(st2, 200)
        page = body2.decode("utf-8")
        m_csrf = re.search(r'const CSRF="([^"]+)"', page)
        self.assertIsNotNone(m_csrf)
        csp = hdrs2.get("Content-Security-Policy", "")
        self.assertIn("script-src 'nonce-", csp)
        self.assertNotIn("script-src 'unsafe-inline'", csp)
        return cookie_pair, m_csrf.group(1), cookie_hdr

    def test_disabled_when_no_auth_configured(self):
        self.s.AUTH_TOKEN = ""
        self.s.OAUTH = None
        self.assertEqual(self.request("GET", "/login")[0], 403)
        self.assertEqual(self.request("POST", "/login", "password=x")[0], 403)
        self.assertEqual(self.request("POST", "/login/qr", {})[0], 403)

    def test_full_web_qr_login_and_refresh_flow(self):
        # Unauthenticated GET shows password form; API calls get 401.
        st, _, body = self.request("GET", "/login")
        self.assertEqual(st, 200)
        self.assertIn("网易云账号登录管理", body.decode("utf-8"))
        self.assertEqual(self.request("POST", "/login/qr", {})[0], 401)

        cookie, csrf, _ = self.login_and_get_cookie_csrf()

        # CSRF & Origin checks on /login/qr
        self.assertEqual(self.request("POST", "/login/qr", {}, {"Cookie": cookie})[0], 403)
        self.assertEqual(
            self.request("POST", "/login/qr", {},
                         {"Cookie": cookie, "X-CSRF-Token": csrf, "Origin": "https://evil.example"})[0],
            403,
        )

        # Generate QR
        st, _, raw = self.request("POST", "/login/qr", {}, {"Cookie": cookie, "X-CSRF-Token": csrf})
        self.assertEqual(st, 200)
        qr_data = json.loads(raw)
        self.assertIn("qr_id", qr_data)
        self.assertIn("<svg ", qr_data["svg"])
        self.assertNotIn(self.qr_key, raw.decode("utf-8"))

        # Another session cannot poll this qr_id
        other_cookie, other_csrf, _ = self.login_and_get_cookie_csrf()
        st_other, _, _ = self.request(
            "POST", "/login/qr/poll", {"qr_id": qr_data["qr_id"]},
            {"Cookie": other_cookie, "X-CSRF-Token": other_csrf},
        )
        self.assertEqual(st_other, 400)

        # Poll waiting -> scanned -> authorized
        self.poll_seq = [
            ({"code": 801, "message": "等待扫码"}, []),
            ({"code": 802, "nickname": "Tester"}, []),
            ({"code": 803}, [
                "MUSIC_U=qr_secret_music_u; Max-Age=15552000; Path=/",
                "__csrf=qr_secret_csrf; Max-Age=1296010; Path=/",
            ]),
        ]
        st1, _, b1 = self.request("POST", "/login/qr/poll", {"qr_id": qr_data["qr_id"]},
                                  {"Cookie": cookie, "X-CSRF-Token": csrf})
        self.assertEqual((st1, json.loads(b1)["status"]), (200, "waiting"))

        st2, _, b2 = self.request("POST", "/login/qr/poll", {"qr_id": qr_data["qr_id"]},
                                  {"Cookie": cookie, "X-CSRF-Token": csrf})
        self.assertEqual((st2, json.loads(b2)["status"]), (200, "scanned"))

        st3, _, b3 = self.request("POST", "/login/qr/poll", {"qr_id": qr_data["qr_id"]},
                                  {"Cookie": cookie, "X-CSRF-Token": csrf})
        res3 = json.loads(b3)
        self.assertEqual(st3, 200)
        self.assertEqual(res3["status"], "authorized")
        self.assertEqual(res3["nickname"], "Tester")
        self.assertTrue(res3["has_csrf"])
        # Raw cookie must never be sent back to the browser.
        self.assertNotIn("qr_secret_music_u", b3.decode("utf-8"))
        self.assertNotIn("qr_secret_csrf", b3.decode("utf-8"))
        # In-memory hot reload + .env persistence verified.
        self.assertEqual(self.s.NETEASE_COOKIE, "MUSIC_U=qr_secret_music_u; __csrf=qr_secret_csrf")
        with open(self.env_path, encoding="utf-8") as f:
            self.assertIn("NETEASE_COOKIE=MUSIC_U=qr_secret_music_u; __csrf=qr_secret_csrf", f.read())

        # Refresh endpoint
        st_ref, _, b_ref = self.request("POST", "/login/refresh", {}, {"Cookie": cookie, "X-CSRF-Token": csrf})
        ref_data = json.loads(b_ref)
        self.assertEqual(st_ref, 200)
        self.assertTrue(ref_data["ok"] and ref_data["updated"])
        self.assertNotIn("refreshed_u", b_ref.decode("utf-8"))
        self.assertEqual(self.s.NETEASE_COOKIE, "MUSIC_U=refreshed_u; __csrf=refreshed_csrf")

        # Logout requires CSRF and clears cookie
        self.assertEqual(self.request("POST", "/login/logout", "", {"Cookie": cookie})[0], 403)
        st_out, h_out, _ = self.request("POST", "/login/logout",
                                        urllib.parse.urlencode({"csrf": csrf}), {"Cookie": cookie})
        self.assertEqual(st_out, 303)
        self.assertIn("Max-Age=0", h_out["Set-Cookie"])
        # Logout revokes the server-side session, not only the browser cookie.
        st_old, _, body_old = self.request("GET", "/login", headers={"Cookie": cookie})
        self.assertEqual(st_old, 200)
        self.assertIn('name="password"', body_old.decode("utf-8"))
        self.assertNotIn('id="btn-qr"', body_old.decode("utf-8"))

    def test_qr_login_does_not_overwrite_concurrent_cookie_change(self):
        cookie, csrf, _ = self.login_and_get_cookie_csrf()
        st, _, raw = self.request("POST", "/login/qr", {},
                                  {"Cookie": cookie, "X-CSRF-Token": csrf})
        self.assertEqual(st, 200)
        qr_id = json.loads(raw)["qr_id"]
        original = self.s._weapi_request

        def racing_weapi(path, payload=None):
            if path == "/login/qrcode/client/login":
                self.s.apply_netease_cookie("MUSIC_U=other_account; __csrf=other_csrf",
                                            persist=False)
                return {"code": 803}, ["MUSIC_U=stale_qr_u; Path=/"]
            return original(path, payload)

        self.s._weapi_request = racing_weapi
        st_poll, _, raw_poll = self.request(
            "POST", "/login/qr/poll", {"qr_id": qr_id},
            {"Cookie": cookie, "X-CSRF-Token": csrf},
        )
        self.assertEqual(st_poll, 409)
        self.assertEqual(json.loads(raw_poll)["status"], "error")
        self.assertEqual(self.s.NETEASE_COOKIE, "MUSIC_U=other_account; __csrf=other_csrf")

    def test_oauth_mode_uses_oauth_password_and_shared_rate_limiter_and_secure_cookie(self):
        self.s.PUBLIC_URL = "https://music.example.com"
        self.s.OAUTH = OAuthProvider(
            public_url="https://music.example.com",
            password="correct horse battery staple",
            signing_key="s" * 32,
        )
        # Same-origin PUBLIC_URL is accepted
        for _ in range(5):
            st, _, _ = self.request(
                "POST", "/login", urllib.parse.urlencode({"password": "wrong"}),
                {"Origin": "https://music.example.com"},
            )
            self.assertEqual(st, 200)
        # 6th attempt even with correct password is rate-limited (429)
        st6, _, _ = self.request(
            "POST", "/login", urllib.parse.urlencode({"password": "correct horse battery staple"}),
            {"Origin": "https://music.example.com"},
        )
        self.assertEqual(st6, 429)
        # Another IP via TRUST_PROXY succeeds and receives a Secure cookie
        self.s.TRUST_PROXY = True
        st_ok, h_ok, _ = self.request(
            "POST", "/login", urllib.parse.urlencode({"password": "correct horse battery staple"}),
            {"Origin": "https://music.example.com", "X-Forwarded-For": "203.0.113.9"},
        )
        self.assertEqual(st_ok, 303)
        self.assertIn("Secure", h_ok["Set-Cookie"])

    def test_keepalive_connection_reuse_across_qr_poll_and_refresh(self):
        cookie, csrf, _ = self.login_and_get_cookie_csrf()
        self.poll_seq = [({"code": 801, "message": "等待扫码"}, [])]
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            headers = {
                "Content-Type": "application/json",
                "Cookie": cookie,
                "X-CSRF-Token": csrf,
                "Origin": f"http://127.0.0.1:{self.port}",
            }
            conn.request("POST", "/login/qr", body="{}", headers=headers)
            r1 = conn.getresponse()
            qr = json.loads(r1.read())
            self.assertEqual(r1.status, 200)

            conn.request("POST", "/login/qr/poll", body=json.dumps({"qr_id": qr["qr_id"]}), headers=headers)
            r2 = conn.getresponse()
            self.assertEqual((r2.status, json.loads(r2.read())["status"]), (200, "waiting"))

            conn.request("POST", "/login/refresh", body="{}", headers=headers)
            r3 = conn.getresponse()
            self.assertEqual((r3.status, json.loads(r3.read())["ok"]), (200, True))
        finally:
            conn.close()

    def test_login_origin_blocks_wildcard_cross_port_and_cross_site(self):
        cookie, csrf, _ = self.login_and_get_cookie_csrf()
        old_origins = self.s.ALLOWED_ORIGINS
        self.s.ALLOWED_ORIGINS = {"*", "https://chat.example.com"}
        try:
            for extra in (
                {"Origin": "https://chat.example.com"},
                {"Origin": "http://localhost:9999"},
                {"Origin": "null"},
                {"Origin": "null", "Sec-Fetch-Site": "cross-site"},
                {"Sec-Fetch-Site": "cross-site"},
            ):
                with self.subTest(extra=extra):
                    hdrs = {"Cookie": cookie, "X-CSRF-Token": csrf, **extra}
                    self.assertEqual(self.request("POST", "/login/qr", {}, hdrs)[0], 403)
            # Same-origin form POSTs with Origin: null + Sec-Fetch-Site: same-origin succeed.
            st_page, h_page, _ = self.request("GET", "/login")
            self.assertEqual((st_page, h_page.get("Referrer-Policy")), (200, "same-origin"))
            st_form, _, _ = self.request(
                "POST", "/login", urllib.parse.urlencode({"password": self.s.AUTH_TOKEN}),
                {"Origin": "null", "Sec-Fetch-Site": "same-origin"},
            )
            self.assertEqual(st_form, 303)
        finally:
            self.s.ALLOWED_ORIGINS = old_origins

    def test_login_refresh_reports_persist_oserror_and_logout_rejects_oversized_body(self):
        cookie, csrf, _ = self.login_and_get_cookie_csrf()
        original_save = qrlogin.save_cookie_to_env
        self.s.save_cookie_to_env = lambda *a, **kw: (_ for _ in ()).throw(OSError("disk full"))
        try:
            st, _, raw = self.request("POST", "/login/refresh", {}, {"Cookie": cookie, "X-CSRF-Token": csrf})
            self.assertEqual(st, 500)
            self.assertFalse(json.loads(raw)["ok"])
        finally:
            self.s.save_cookie_to_env = original_save
        st_out, _, _ = self.request("POST", "/login/logout", "x=" + ("a" * 70000), {"Cookie": cookie})
        self.assertEqual(st_out, 400)


if __name__ == "__main__":
    unittest.main()
