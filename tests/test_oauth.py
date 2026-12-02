"""OAuth 2.1 provider unit tests (no HTTP, no network)."""
import base64
import hashlib
import threading
from concurrent.futures import ThreadPoolExecutor
import unittest
import urllib.parse

import helpers  # noqa: F401  (adds server/mcp-server to sys.path)

from oauth import (
    OAuthError,
    OAuthProvider,
    READ_SCOPE,
    StreamTokenSigner,
    WRITE_SCOPE,
)

PUBLIC = "https://music.example.com"
PASSWORD = "correct horse battery staple"
SECRET = "s" * 32
VERIFIER = "A" * 64


def challenge(verifier=VERIFIER):
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()


class OAuthProviderTest(unittest.TestCase):
    def setUp(self):
        self.p = OAuthProvider(public_url=PUBLIC, password=PASSWORD, signing_key=SECRET)
        self.reg = self.p.register_client({
            "redirect_uris": ["https://client.example/callback"],
            "client_name": "Test client",
        })
        self.client_id = self.reg["client_id"]
        self.redirect = "https://client.example/callback"

    def params(self, scope="netease.read netease.write", **extra):
        params = {
            "client_id": self.client_id,
            "redirect_uri": self.redirect,
            "response_type": "code",
            "code_challenge": challenge(),
            "code_challenge_method": "S256",
            "resource": PUBLIC + "/mcp",
            "scope": scope,
            "state": "state-123",
        }
        params.update(extra)
        return params

    def get_code(self, **extra):
        location = self.p.authorize(self.params(**extra), PASSWORD, "yes", "127.0.0.1")
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(location).query)
        return location, query["code"][0], query["state"][0]

    def test_metadata(self):
        resource = self.p.protected_resource_metadata()
        self.assertEqual(resource["resource"], PUBLIC + "/mcp")
        self.assertEqual(resource["authorization_servers"], [PUBLIC])
        server = self.p.authorization_server_metadata()
        self.assertEqual(server["issuer"], PUBLIC)
        self.assertEqual(server["code_challenge_methods_supported"], ["S256"])
        self.assertEqual(server["token_endpoint_auth_methods_supported"], ["none"])

    def test_registration_rejects_bad_redirects(self):
        for uri in ("http://example.com/cb", "https://example.com/cb#frag",
                    "https://user@client.example/cb", "https://user:@client.example/cb",
                    "javascript:alert(1)", "ftp://example.com/cb"):
            with self.assertRaises(OAuthError):
                self.p.register_client({"redirect_uris": [uri]})
        loopback = self.p.register_client({"redirect_uris": ["http://127.0.0.1:33418/cb"]})
        self.assertTrue(loopback["client_id"])
        self.assertEqual(loopback["token_endpoint_auth_method"], "none")

    def test_registration_rejects_malformed_metadata(self):
        for field, value in (("grant_types", [["authorization_code"]]),
                             ("response_types", [{"code": "code"}])):
            with self.assertRaises(OAuthError):
                self.p.register_client({"redirect_uris": ["https://client.example/cb"], field: value})
        oversized = [f"https://client.example/{'a' * 2000}{i}" for i in range(3)]
        with self.assertRaises(OAuthError):
            self.p.register_client({"redirect_uris": oversized})

    def test_registration_rejects_control_and_non_ascii_redirects(self):
        for uri in ("https://evil.example/" + "\x00" * 2020,
                    "https://evil.example/cb\r\n",
                    "https://evil.example/cb with space",
                    "https://ex\u00e4mple.com/cb"):
            with self.assertRaises(OAuthError):
                self.p.register_client({"redirect_uris": [uri]})

    def test_constructor_rejects_reused_password_and_unsafe_origin(self):
        with self.assertRaises(ValueError):
            OAuthProvider(public_url=PUBLIC, password=PASSWORD, signing_key=PASSWORD)
        with self.assertRaises(ValueError):
            OAuthProvider(public_url="https://user:" + "x" * 16 + "@music.example.com",
                          password=PASSWORD, signing_key=SECRET)

    def test_constructor_rejects_ambiguous_origin_syntax(self):
        for origin in ("https://music.example.com:", "https://music.example.com:bad",
                       "https://music.example.com:65536", "https://music.example.com?",
                       "https://music.example.com#", "https://music.example.com\n.evil"):
            with self.subTest(origin=origin), self.assertRaises(ValueError):
                OAuthProvider(public_url=origin, password=PASSWORD, signing_key=SECRET)

    def test_redirect_validation_rejects_empty_port_and_empty_fragment(self):
        for uri in ("https://client.example:", "https://client.example/cb#"):
            with self.subTest(uri=uri), self.assertRaises(OAuthError):
                self.p.register_client({"redirect_uris": [uri]})

    def test_scope_configuration_requires_read_and_supported_unique_scopes(self):
        for scopes in ((), (WRITE_SCOPE,), (READ_SCOPE, READ_SCOPE),
                       (READ_SCOPE, "netease.admin")):
            with self.subTest(scopes=scopes), self.assertRaises(ValueError):
                OAuthProvider(public_url=PUBLIC, password=PASSWORD, signing_key=SECRET,
                              scopes=scopes)

    def test_authorization_requires_pkce_and_valid_scope(self):
        with self.assertRaises(OAuthError):
            self.p.validate_authorization_request(self.params(code_challenge="short"))
        with self.assertRaises(OAuthError):
            self.p.validate_authorization_request(self.params(code_challenge_method="plain"))
        with self.assertRaises(OAuthError):
            self.p.validate_authorization_request(self.params(scope="netease.admin"))
        with self.assertRaises(OAuthError):
            self.p.validate_authorization_request(self.params(resource="https://other.example/mcp"))

    def test_authorization_redirect_preserves_state_and_unrelated_query(self):
        uri = "https://client.example/callback?code=old&state=old&keep=1&state=older"
        reg = self.p.register_client({"redirect_uris": [uri]})
        params = self.params(client_id=reg["client_id"], redirect_uri=uri, state="")
        location = self.p.authorize(params, PASSWORD, "yes", "127.0.0.1")
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(location).query, keep_blank_values=True)
        self.assertEqual(query["state"], [""])
        self.assertEqual(query["keep"], ["1"])
        self.assertEqual(len(query["code"]), 1)

    def test_client_id_claims_are_revalidated(self):
        malformed = self.p._sign({
            "typ": "client", "iss": PUBLIC,
            "redirect_uris": ["https://client.example/cb#"],
            "iat": int(self.p._now()), "exp": int(self.p._now()) + 60,
        })
        self.assertIsNone(self.p.verify_client(malformed))

    def test_public_url_normalization_is_canonical(self):
        provider = OAuthProvider(public_url=" HTTPS://Music.Example.COM:443/ ",
                                 password=PASSWORD, signing_key=SECRET)
        self.assertEqual(provider.public_url, PUBLIC)
        with self.assertRaises(ValueError):
            OAuthProvider(public_url="https://127.1", password=PASSWORD, signing_key=SECRET)

    def test_write_scope_implies_read(self):
        _, scope = self.p.validate_authorization_request(self.params(scope=WRITE_SCOPE))
        self.assertEqual(scope, f"{READ_SCOPE} {WRITE_SCOPE}")

    def test_full_code_and_refresh_flow(self):
        location, code, state = self.get_code()
        self.assertEqual(state, "state-123")
        self.assertTrue(location.startswith(self.redirect + "?"))
        tokens = self.p.exchange_token({
            "grant_type": "authorization_code",
            "client_id": self.client_id,
            "code": code,
            "redirect_uri": self.redirect,
            "code_verifier": VERIFIER,
        })
        claims = self.p.access_claims(tokens["access_token"])
        self.assertIsNotNone(claims)
        self.assertEqual(set(claims["scope"].split()), {READ_SCOPE, WRITE_SCOPE})
        self.assertEqual(claims["aud"], PUBLIC + "/mcp")
        # Replaying the same authorization code must fail.
        with self.assertRaises(OAuthError):
            self.p.exchange_token({
                "grant_type": "authorization_code",
                "client_id": self.client_id,
                "code": code,
                "redirect_uri": self.redirect,
                "code_verifier": VERIFIER,
            })
        refreshed = self.p.exchange_token({
            "grant_type": "refresh_token",
            "client_id": self.client_id,
            "refresh_token": tokens["refresh_token"],
        })
        self.assertIsNotNone(self.p.access_claims(refreshed["access_token"]))

    def test_code_and_access_tokens_cannot_retain_revoked_scopes(self):
        _, code, _ = self.get_code()
        read_only = OAuthProvider(public_url=PUBLIC, password=PASSWORD, signing_key=SECRET,
                                  scopes=(READ_SCOPE,))
        with self.assertRaises(OAuthError):
            read_only.exchange_token({
                "grant_type": "authorization_code", "client_id": self.client_id,
                "code": code, "redirect_uri": self.redirect, "code_verifier": VERIFIER,
            })
        elevated = self.p._token_pair(self.client_id, f"{READ_SCOPE} {WRITE_SCOPE}")
        self.assertEqual(read_only.access_claims(elevated["access_token"])["scope"], READ_SCOPE)

    def test_refresh_response_narrows_scopes_in_read_only_mode(self):
        client_id = self.p.register_client({"redirect_uris": [self.redirect]})["client_id"]
        refresh = self.p._token_pair(client_id, f"{READ_SCOPE} {WRITE_SCOPE}")["refresh_token"]
        read_only = OAuthProvider(public_url=PUBLIC, password=PASSWORD, signing_key=SECRET,
                                  scopes=(READ_SCOPE,))
        tokens = read_only.exchange_token({
            "grant_type": "refresh_token",
            "client_id": client_id,
            "refresh_token": refresh,
        })
        self.assertEqual(tokens["scope"], READ_SCOPE)
        self.assertEqual(read_only.access_claims(tokens["access_token"])["scope"], READ_SCOPE)

    def test_access_token_expires_at_exact_expiry(self):
        clock = [1000]
        provider = OAuthProvider(public_url=PUBLIC, password=PASSWORD, signing_key=SECRET,
                                 now=lambda: clock[0])
        token = provider._token_pair(self.client_id, READ_SCOPE)["access_token"]
        clock[0] += provider._access_ttl
        self.assertIsNone(provider.access_claims(token))

    def test_exchange_token_rejects_non_object_params(self):
        for value in (None, [], "grant_type=invalid"):
            with self.subTest(value=value), self.assertRaises(OAuthError):
                self.p.exchange_token(value)

    def test_refresh_tokens_rotate_and_reject_reuse(self):
        _, code, _ = self.get_code()
        tokens = self.p.exchange_token({
            "grant_type": "authorization_code",
            "client_id": self.client_id,
            "code": code,
            "redirect_uri": self.redirect,
            "code_verifier": VERIFIER,
        })
        rotated = self.p.exchange_token({
            "grant_type": "refresh_token",
            "client_id": self.client_id,
            "refresh_token": tokens["refresh_token"],
        })
        self.assertNotEqual(rotated["refresh_token"], tokens["refresh_token"])
        with self.assertRaises(OAuthError):
            self.p.exchange_token({
                "grant_type": "refresh_token",
                "client_id": self.client_id,
                "refresh_token": tokens["refresh_token"],
            })
        self.assertIsNotNone(self.p.exchange_token({
            "grant_type": "refresh_token",
            "client_id": self.client_id,
            "refresh_token": rotated["refresh_token"],
        })["access_token"])

    def test_non_ascii_signatures_are_rejected_without_crashing(self):
        self.assertIsNone(self.p.verify_client("abc.é"))
        _, code, _ = self.get_code()
        tampered = code[:-2] + "éé"
        with self.assertRaises(OAuthError):
            self.p.exchange_token({
                "grant_type": "authorization_code",
                "client_id": self.client_id,
                "code": tampered,
                "redirect_uri": self.redirect,
                "code_verifier": VERIFIER,
            })

    def test_pkce_mismatch_and_wrong_client(self):
        _, code, _ = self.get_code()
        with self.assertRaises(OAuthError):
            self.p.exchange_token({
                "grant_type": "authorization_code",
                "client_id": self.client_id,
                "code": code,
                "redirect_uri": self.redirect,
                "code_verifier": "B" * 64,
            })
        other = self.p.register_client({"redirect_uris": ["https://other.example/cb"]})
        with self.assertRaises(OAuthError):
            self.p.exchange_token({
                "grant_type": "authorization_code",
                "client_id": other["client_id"],
                "code": code,
                "redirect_uri": "https://other.example/cb",
                "code_verifier": VERIFIER,
            })

    def test_wrong_password_and_write_confirmation(self):
        with self.assertRaises(OAuthError) as ctx:
            self.p.authorize(self.params(), "wrong", "yes", "10.0.0.1")
        self.assertTrue(ctx.exception.show_form)
        with self.assertRaises(OAuthError) as ctx:
            self.p.authorize(self.params(), PASSWORD, "", "10.0.0.2")
        self.assertTrue(ctx.exception.show_form)
        # Five failures lock the address for 15 minutes...
        for _ in range(5):
            with self.assertRaises(OAuthError):
                self.p.authorize(self.params(), "wrong", "yes", "10.0.0.3")
        with self.assertRaises(OAuthError) as ctx:
            self.p.authorize(self.params(), PASSWORD, "yes", "10.0.0.3")
        self.assertEqual(ctx.exception.status, 429)
        # ...and a different address can still authorize.
        self.assertTrue(self.p.authorize(
            self.params(), PASSWORD, "yes", "10.0.0.4").startswith(self.redirect))

    def test_global_limit_paces_all_password_checks(self):
        now = int(self.p._now())
        self.p._now = lambda: now
        for i in range(50):
            with self.assertRaises(OAuthError):
                self.p.authorize(self.params(), "wrong", "yes", f"10.1.0.{i}")
        with self.assertRaises(OAuthError) as ctx:
            self.p.authorize(self.params(), PASSWORD, "yes", "10.1.1.1")
        self.assertEqual(ctx.exception.status, 429)
        for _ in range(5):
            now += 60
            with self.assertRaises(OAuthError) as ctx:
                self.p.authorize(self.params(), "wrong", "yes", "10.1.1.2")
            self.assertEqual(ctx.exception.status, 200)
        now += 60
        with self.assertRaises(OAuthError) as ctx:
            self.p.authorize(self.params(), PASSWORD, "yes", "10.1.1.2")
        self.assertEqual(ctx.exception.status, 429)
        self.assertTrue(self.p.authorize(
            self.params(), PASSWORD, "yes", "10.1.1.1").startswith(self.redirect))
        with self.assertRaises(OAuthError) as ctx:
            self.p.authorize(self.params(), PASSWORD, "yes", "10.1.1.1")
        self.assertEqual(ctx.exception.status, 429)

    def test_concurrent_failures_and_window_expiry(self):
        now = int(self.p._now())
        self.p._now = lambda: now
        start = threading.Barrier(8)

        def check():
            start.wait(timeout=5)
            with self.assertRaises(OAuthError) as ctx:
                self.p._check_password("client", "wrong")
            return ctx.exception.status

        with ThreadPoolExecutor(max_workers=8) as pool:
            futures = [pool.submit(check) for _ in range(8)]
            self.assertCountEqual([future.result() for future in futures], [200] * 5 + [429] * 3)
        now += 899
        with self.assertRaises(OAuthError) as ctx:
            self.p._check_password("client", PASSWORD)
        self.assertEqual(ctx.exception.status, 429)
        now += 1
        self.p._check_password("other", PASSWORD)
        self.assertEqual(self.p._failed_logins, {})
        self.p._check_password("client", PASSWORD)

    def test_authorization_page_shows_callback_and_warning(self):
        page = self.p.authorization_page(self.params())
        self.assertIn(self.redirect, page)
        self.assertIn("回调地址", page)
        self.assertIn("自报", page)

    def test_registered_redirects_can_complete_token_exchange(self):
        uris = [f"https://client.example/cb{i}/{'a' * 400}" for i in range(4)]
        reg = self.p.register_client({"redirect_uris": uris})
        params = self.params(client_id=reg["client_id"], redirect_uri=uris[0])
        location = self.p.authorize(params, PASSWORD, "yes", "127.0.0.1")
        code = urllib.parse.parse_qs(urllib.parse.urlsplit(location).query)["code"][0]
        tokens = self.p.exchange_token({
            "grant_type": "authorization_code",
            "client_id": reg["client_id"],
            "code": code,
            "redirect_uri": uris[0],
            "code_verifier": VERIFIER,
        })
        self.assertIn("access_token", tokens)

    def test_authorization_page_escapes_values(self):
        page = self.p.authorization_page(self.params(state='"><script>alert(1)</script>'))
        self.assertIn("confirm_write", page)
        self.assertNotIn("<script>alert(1)</script>", page)
        self.assertIn("&quot;&gt;&lt;script&gt;", page)

    def test_authorization_page_drops_unknown_params(self):
        page = self.p.authorization_page(self.params(extra_junk="should_not_reflect"))
        self.assertNotIn("extra_junk", page)
        self.assertNotIn("should_not_reflect", page)

    def test_refresh_token_narrows_scope_in_read_only_mode(self):
        _, code, _ = self.get_code(scope=f"{READ_SCOPE} {WRITE_SCOPE}")
        tokens = self.p.exchange_token({
            "grant_type": "authorization_code",
            "client_id": self.client_id,
            "code": code,
            "redirect_uri": self.redirect,
            "code_verifier": VERIFIER,
        })
        ro = OAuthProvider(public_url=PUBLIC, password=PASSWORD, signing_key=SECRET, scopes=(READ_SCOPE,))
        refreshed = ro.exchange_token({
            "grant_type": "refresh_token",
            "client_id": self.client_id,
            "refresh_token": tokens["refresh_token"],
        })
        self.assertEqual(refreshed["scope"], READ_SCOPE)
        claims = ro.access_claims(refreshed["access_token"])
        self.assertEqual(claims["scope"], READ_SCOPE)

    def test_stream_tokens(self):
        signer = StreamTokenSigner(SECRET)
        token = signer.sign(42, "exhigh", now=1000, ttl=60)
        self.assertIsNotNone(signer.verify(token, 42, now=1010))
        self.assertIsNone(signer.verify(token, 43, now=1010))
        self.assertIsNone(signer.verify(token, 42, now=2000))
        self.assertIsNone(signer.verify("garbage", 42, now=1010))


if __name__ == "__main__":
    unittest.main()
