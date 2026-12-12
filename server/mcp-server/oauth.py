#!/usr/bin/env python3
"""OAuth 2.1 + PKCE for the NetEase Music Studio MCP server.

The implementation is intentionally dependency-free and stateless: client IDs,
authorization codes, access tokens and refresh tokens are HMAC-signed values, so
a single process (or several behind a shared secret) can validate them without a
database.  Authorization codes are single-use within the process.

The design follows the OAuth layer in Rainlxyl/netease-music-mcp-safe (MIT),
with the resource/audience checks and write-scope confirmation used by this project.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import heapq
import hmac
import html
import ipaddress
import json
import re
import secrets
import threading
import time
import unicodedata
import urllib.parse

READ_SCOPE = "netease.read"
WRITE_SCOPE = "netease.write"
DEFAULT_SCOPES = (READ_SCOPE, WRITE_SCOPE)
AUDIO_LEVELS = ("standard", "higher", "exhigh", "lossless", "hires")

_CLIENT_TTL = 365 * 24 * 60 * 60
_ACCESS_TTL = 60 * 60
_REFRESH_TTL = 30 * 24 * 60 * 60
_CODE_TTL = 5 * 60
_PKCE_RE = re.compile(r"^[A-Za-z0-9_-]{43}$")
_VERIFIER_RE = re.compile(r"^[A-Za-z0-9\-._~]{43,128}$")
_SIGNED_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]+\.[A-Za-z0-9_-]{43}$")


def normalize_rate_limit_key(address: object) -> str:
    """Canonicalize client IP and bucket non-loopback IPv6 by /64 to prevent subnet rotation bypasses."""
    raw = str(address or "").strip()
    if not raw:
        return "unknown"
    host = raw.split("%", 1)[0]
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return raw[:64]
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped is not None:
            return str(addr.ipv4_mapped)
        if addr.is_loopback:
            return "::1"
        return str(ipaddress.IPv6Network((addr, 64), strict=False))
    return str(addr)


def _evict_failed_login_slot(failed_logins: dict[str, list[int]], max_ips: int) -> None:
    """Evict an unlocked (<5 hits) address before any actively locked (>=5 hits) address."""
    while len(failed_logins) >= max_ips:
        victim = next((k for k, v in failed_logins.items() if len(v) < 5), None)
        if victim is None:
            victim = next(iter(failed_logins))
        failed_logins.pop(victim, None)
_AUTH_FORM_FIELDS = (
    "client_id",
    "redirect_uri",
    "response_type",
    "code_challenge",
    "code_challenge_method",
    "resource",
    "scope",
    "state",
)


class OAuthError(ValueError):
    """An OAuth error that can be returned to a client or rendered in a form."""

    def __init__(self, error: str, description: str = "", status: int = 400,
                 show_form: bool = False) -> None:
        super().__init__(description or error)
        self.error = error
        self.description = description or error
        self.status = status
        self.show_form = show_form


def scope_set(value: object) -> set[str]:
    """Whitespace-separated scope string -> set, ignoring empty items."""
    return {item for item in str(value or "").split() if item}


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(value: str) -> bytes:
    padding = "=" * (-len(value) % 4)
    return base64.urlsafe_b64decode(value + padding)


def _sign(secret: bytes, context: bytes, claims: dict) -> str:
    payload = _b64url(json.dumps(claims, separators=(",", ":"), sort_keys=True).encode())
    signature = _b64url(hmac.new(secret, context + b"." + payload.encode(), hashlib.sha256).digest())
    return payload + "." + signature


def _verify(secret: bytes, context: bytes, token: object, expected_type: str,
            now: float | None = None) -> dict | None:
    if (not isinstance(token, str) or len(token) > 16384
            or not _SIGNED_TOKEN_RE.fullmatch(token)):
        return None
    payload, signature = token.split(".", 1)
    expected = _b64url(hmac.new(secret, context + b"." + payload.encode(), hashlib.sha256).digest())
    # Compare bytes: hmac.compare_digest raises TypeError on non-ASCII str values,
    # which would crash the request handler instead of rejecting the token.
    if not hmac.compare_digest(signature.encode("utf-8"), expected.encode("ascii")):
        return None
    try:
        claims = json.loads(_b64url_decode(payload))
    except (ValueError, TypeError, UnicodeDecodeError, binascii.Error, json.JSONDecodeError):
        return None
    if not isinstance(claims, dict) or claims.get("typ") != expected_type:
        return None
    try:
        expiry = int(claims.get("exp", 0))
    except (TypeError, ValueError):
        return None
    if expiry <= int(now if now is not None else time.time()):
        return None
    return claims


def normalize_public_url(value: object) -> str:
    """Validate and normalize the configured HTTPS origin used by OAuth."""
    if not isinstance(value, str):
        raise ValueError("public_url must be an HTTPS origin")
    public_url = value.strip()
    if (not public_url.isascii()
            or any(ord(ch) <= 0x20 or ord(ch) == 0x7f for ch in public_url)):
        raise ValueError("public_url must not contain whitespace or control characters")
    try:
        parsed = urllib.parse.urlsplit(public_url)
        port = parsed.port
    except ValueError as exc:
        raise ValueError("public_url contains an invalid host or port") from exc
    if (parsed.scheme != "https" or not parsed.hostname
            or parsed.username is not None or parsed.password is not None
            or parsed.path not in ("", "/") or parsed.query or parsed.fragment
            or parsed.netloc.endswith(":") or "?" in public_url or "#" in public_url):
        raise ValueError("public_url must be an HTTPS origin without userinfo, path, query or fragment")
    if port is not None and not 1 <= port <= 65535:
        raise ValueError("public_url port must be between 1 and 65535")
    host = parsed.hostname.lower()
    if "%" in host or "\\" in host:
        raise ValueError("public_url host is invalid")
    try:
        address = ipaddress.ip_address(host)
        host = f"[{address.compressed}]" if address.version == 6 else address.compressed
    except ValueError:
        dns_name = host[:-1] if host.endswith(".") else host
        labels = dns_name.split(".")
        if (not dns_name or len(dns_name) > 253
                or all(label.isdigit() for label in labels)
                or any(not label or len(label) > 63
                       or label.startswith("-") or label.endswith("-")
                       or not re.fullmatch(r"[a-z0-9-]+", label) for label in labels)):
            raise ValueError("public_url host is invalid")
        host = dns_name
    authority = host if port in (None, 443) else f"{host}:{port}"
    return "https://" + authority


def _valid_redirect_uri(uri: object) -> bool:
    if not isinstance(uri, str) or not 1 <= len(uri) <= 2048:
        return False
    # Whitespace and control characters are never valid inside a URI. They also
    # inflate JSON-escaped token payloads, which previously let a registration
    # pass validation and then mint a client_id too large to verify.
    if not uri.isascii():
        return False
    if any(ord(ch) <= 0x20 or ord(ch) == 0x7f for ch in uri):
        return False
    try:
        parsed = urllib.parse.urlsplit(uri)
        port = parsed.port
    except ValueError:
        return False
    if ("#" in uri or parsed.username is not None or parsed.password is not None
            or not parsed.hostname or parsed.netloc.endswith(":")
            or (port is not None and not 1 <= port <= 65535)):
        return False
    if parsed.scheme == "https":
        return True
    # Native / desktop clients may use a loopback callback over plain HTTP.
    return parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost", "::1"}


class StreamTokenSigner:
    """Short-lived capability tokens for /stream/<song_id>."""

    _context = b"netease-music-studio/stream/v1"

    def __init__(self, secret: str | bytes) -> None:
        self._secret = secret.encode() if isinstance(secret, str) else bytes(secret)
        if len(self._secret) < 16:
            raise ValueError("stream signing secret is too short")

    def sign(self, song_id: object, level: str = "standard", ttl: int = 3600,
             now: float | None = None) -> str:
        if level not in AUDIO_LEVELS:
            raise ValueError("unsupported audio level")
        issued = int(now if now is not None else time.time())
        return _sign(self._secret, self._context, {
            "typ": "stream",
            "aud": "netease-music-studio/stream",
            "song_id": str(song_id),
            "level": level,
            "iat": issued,
            "exp": issued + max(60, int(ttl)),
            "jti": secrets.token_urlsafe(12),
        })

    def verify(self, token: object, song_id: object, now: float | None = None) -> dict | None:
        claims = _verify(self._secret, self._context, token, "stream", now)
        if claims is None or claims.get("aud") != "netease-music-studio/stream":
            return None
        if str(claims.get("song_id")) != str(song_id):
            return None
        if claims.get("level") not in AUDIO_LEVELS:
            return None
        return claims


class OAuthProvider:
    """Authorization server + token validator for one public MCP resource."""

    _context = b"netease-music-studio/oauth/v1"

    def __init__(self, *, public_url: str, password: str, signing_key: str,
                 scopes: tuple[str, ...] = DEFAULT_SCOPES,
                 access_ttl: int = _ACCESS_TTL, refresh_ttl: int = _REFRESH_TTL,
                 code_ttl: int = _CODE_TTL, now=time.time) -> None:
        public_url = normalize_public_url(public_url)
        if not password:
            raise ValueError("password is required")
        secret = signing_key.encode() if isinstance(signing_key, str) else bytes(signing_key)
        if len(secret) < 16:
            raise ValueError("signing_key must be at least 16 bytes")
        if hmac.compare_digest(str(password).encode(), secret):
            raise ValueError("password must differ from signing_key")
        self.public_url = public_url
        self.resource = public_url + "/mcp"
        self.password = password
        self.scopes = tuple(scopes)
        if (not self.scopes or len(set(self.scopes)) != len(self.scopes)
                or READ_SCOPE not in self.scopes
                or not set(self.scopes).issubset(set(DEFAULT_SCOPES))):
            raise ValueError("scopes must contain netease.read and only supported unique scopes")
        self.scope_string = " ".join(self.scopes)
        self._secret = secret
        self._now = now
        self._access_ttl = access_ttl
        self._refresh_ttl = refresh_ttl
        self._code_ttl = code_ttl
        self._stream = StreamTokenSigner(secret)
        self._used_codes: dict[str, int] = {}
        self._used_codes_heap: list[tuple[int, str]] = []
        self._used_refresh_tokens: dict[str, int] = {}
        self._used_refresh_heap: list[tuple[int, str]] = []
        self._refresh_hits: dict[str, list[int]] = {}
        self._failed_logins: dict[str, list[int]] = {}
        self._global_failures: list[int] = []
        self._next_login_attempt = 0
        self._lock = threading.Lock()
        self._code_lock = threading.Lock()

    # -- token encoding -------------------------------------------------
    def _sign(self, claims: dict) -> str:
        return _sign(self._secret, self._context, claims)

    def _verify_token(self, token: object, expected_type: str) -> dict | None:
        claims = _verify(self._secret, self._context, token, expected_type, self._now())
        if claims is None:
            return None
        if claims.get("iss") != self.public_url:
            return None
        return claims

    def verify_client(self, client_id: object) -> dict | None:
        claims = self._verify_token(client_id, "client")
        if claims is None:
            return None
        redirect_uris = claims.get("redirect_uris")
        if (not isinstance(redirect_uris, list) or not 1 <= len(redirect_uris) <= 10
                or any(not _valid_redirect_uri(uri) for uri in redirect_uris)
                or sum(len(uri) for uri in redirect_uris if isinstance(uri, str)) > 2048):
            return None
        return claims

    # -- discovery ------------------------------------------------------
    @property
    def resource_metadata_url(self) -> str:
        return self.public_url + "/.well-known/oauth-protected-resource"

    def protected_resource_metadata(self) -> dict:
        return {
            "resource": self.resource,
            "authorization_servers": [self.public_url],
            "scopes_supported": list(self.scopes),
            "bearer_methods_supported": ["header"],
            "resource_name": "NetEase Music Studio",
        }

    def authorization_server_metadata(self) -> dict:
        return {
            "issuer": self.public_url,
            "authorization_endpoint": self.public_url + "/authorize",
            "token_endpoint": self.public_url + "/token",
            "registration_endpoint": self.public_url + "/register",
            "scopes_supported": list(self.scopes),
            "response_types_supported": ["code"],
            "response_modes_supported": ["query"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "token_endpoint_auth_methods_supported": ["none"],
            "code_challenge_methods_supported": ["S256"],
        }

    # -- dynamic client registration ------------------------------------
    def register_client(self, payload: object) -> dict:
        if not isinstance(payload, dict):
            raise OAuthError("invalid_client_metadata", "registration body must be an object")
        redirect_uris = payload.get("redirect_uris")
        if (not isinstance(redirect_uris, list) or not 1 <= len(redirect_uris) <= 10
                or any(not _valid_redirect_uri(uri) for uri in redirect_uris)):
            raise OAuthError(
                "invalid_client_metadata",
                "redirect_uris must contain valid HTTPS or loopback callback URLs",
            )
        # The client_id embeds these values, and an authorization code embeds both
        # the client_id and the redirect URI again. Keep the totals bounded so
        # every issued token stays verifiable.
        if sum(len(uri) for uri in redirect_uris) > 2048:
            raise OAuthError("invalid_client_metadata", "redirect_uris are too long in total")
        auth_method = payload.get("token_endpoint_auth_method")
        if auth_method not in (None, "none"):
            raise OAuthError("invalid_client_metadata", "only token_endpoint_auth_method=none is supported")
        grant_types = payload.get("grant_types")
        if grant_types is not None and (
                not isinstance(grant_types, list)
                or any(not isinstance(item, str) for item in grant_types)
                or not set(grant_types).issubset({"authorization_code", "refresh_token"})):
            raise OAuthError("invalid_client_metadata", "unsupported grant_types")
        response_types = payload.get("response_types")
        if response_types is not None and (
                not isinstance(response_types, list)
                or any(not isinstance(item, str) for item in response_types)
                or not set(response_types).issubset({"code"})):
            raise OAuthError("invalid_client_metadata", "unsupported response_types")
        client_name = payload.get("client_name")
        if client_name is not None:
            if (not isinstance(client_name, str) or len(client_name) > 100
                    or any(unicodedata.category(ch).startswith("C") for ch in client_name)):
                raise OAuthError(
                    "invalid_client_metadata",
                    "client_name must be printable text of at most 100 characters",
                )

        now = int(self._now())
        claims = {
            "typ": "client",
            "iss": self.public_url,
            "redirect_uris": redirect_uris,
            "iat": now,
            "exp": now + _CLIENT_TTL,
            "jti": secrets.token_urlsafe(12),
        }
        if client_name:
            claims["client_name"] = client_name
        return {
            "client_id": self._sign(claims),
            "client_id_issued_at": now,
            "client_name": client_name or "MCP client",
            "token_endpoint_auth_method": "none",
            "redirect_uris": redirect_uris,
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
        }

    # -- authorization request / code -----------------------------------
    def validate_authorization_request(self, params: dict) -> tuple[dict, str]:
        if not isinstance(params, dict):
            raise OAuthError("invalid_request", "authorization parameters must be an object")
        client_id = params.get("client_id", "")
        client = self.verify_client(client_id)
        if client is None:
            raise OAuthError("invalid_request", "invalid client_id")
        redirect_uri = params.get("redirect_uri", "")
        if redirect_uri not in client.get("redirect_uris", []):
            raise OAuthError("invalid_request", "redirect_uri is not registered")
        if params.get("response_type") != "code":
            raise OAuthError("unsupported_response_type", "response_type must be code")
        code_challenge = params.get("code_challenge")
        if (params.get("code_challenge_method") != "S256"
                or not isinstance(code_challenge, str)
                or not _PKCE_RE.fullmatch(code_challenge)):
            raise OAuthError("invalid_request", "PKCE with S256 is required")
        resource = params.get("resource", self.resource)
        if not isinstance(resource, str):
            raise OAuthError("invalid_target", "invalid resource")
        if resource not in {self.resource, self.public_url}:
            raise OAuthError("invalid_target", "invalid resource")
        state = params.get("state", "")
        if not isinstance(state, str) or len(state) > 4096:
            raise OAuthError("invalid_request", "state is too long")
        requested = scope_set(params.get("scope") or READ_SCOPE)
        if not requested or not requested.issubset(set(self.scopes)):
            raise OAuthError("invalid_scope", "invalid scope")
        if WRITE_SCOPE in requested:
            # A write-capable token must still be able to perform the reads that
            # normally precede a write, so never issue a write-only token.
            requested.add(READ_SCOPE)
        scope = " ".join(item for item in self.scopes if item in requested)
        return client, scope

    def _sign_authorization_code(self, params: dict, scope: str) -> str:
        now = int(self._now())
        return self._sign({
            "typ": "code",
            "iss": self.public_url,
            "aud": self.resource,
            "client_id": params["client_id"],
            "redirect_uri": params["redirect_uri"],
            "code_challenge": params["code_challenge"],
            "scope": scope,
            "iat": now,
            "exp": now + self._code_ttl,
            "jti": secrets.token_urlsafe(16),
        })

    def issue_authorization_code(self, params: dict) -> str:
        _, scope = self.validate_authorization_request(params)
        return self._sign_authorization_code(params, scope)

    _MAX_USED_CODES = 10_000
    _MAX_USED_REFRESH = 50_000
    _MAX_FAILED_IPS = 4_096
    _REFRESH_WINDOW = 5 * 60
    _MAX_REFRESH_PER_WINDOW = 60

    def _mark_code_used(self, jti: str, exp: int) -> bool:
        now = int(self._now())
        with self._code_lock:
            while self._used_codes_heap and self._used_codes_heap[0][0] <= now:
                expiry, key = heapq.heappop(self._used_codes_heap)
                if self._used_codes.get(key) == expiry:
                    self._used_codes.pop(key, None)
            if jti in self._used_codes:
                return False
            if len(self._used_codes) >= self._MAX_USED_CODES:
                raise OAuthError("temporarily_unavailable", "too many active authorization codes", 429)
            self._used_codes[jti] = exp
            heapq.heappush(self._used_codes_heap, (exp, jti))
        return True

    def _mark_refresh_used(self, jti: str, exp: int) -> bool:
        now = int(self._now())
        with self._code_lock:
            while self._used_refresh_heap and self._used_refresh_heap[0][0] <= now:
                expiry, key = heapq.heappop(self._used_refresh_heap)
                if self._used_refresh_tokens.get(key) == expiry:
                    self._used_refresh_tokens.pop(key, None)
            if jti in self._used_refresh_tokens:
                return False
            while len(self._used_refresh_tokens) >= self._MAX_USED_REFRESH and self._used_refresh_heap:
                expiry, key = heapq.heappop(self._used_refresh_heap)
                if self._used_refresh_tokens.get(key) == expiry:
                    self._used_refresh_tokens.pop(key, None)
            self._used_refresh_tokens[jti] = exp
            heapq.heappush(self._used_refresh_heap, (exp, jti))
        return True

    def _check_refresh_rate(self, client_id: str) -> None:
        now = int(self._now())
        cutoff = now - self._REFRESH_WINDOW
        with self._code_lock:
            hits = [ts for ts in self._refresh_hits.get(client_id, ()) if ts > cutoff]
            if len(hits) >= self._MAX_REFRESH_PER_WINDOW:
                self._refresh_hits[client_id] = hits
                raise OAuthError("temporarily_unavailable", "too many token refresh requests", 429)
            hits.append(now)
            self._refresh_hits[client_id] = hits
            if len(self._refresh_hits) > 1024:
                for k, stamps in list(self._refresh_hits.items()):
                    recent = [ts for ts in stamps if ts > cutoff]
                    if recent:
                        self._refresh_hits[k] = recent
                    else:
                        self._refresh_hits.pop(k, None)
                if len(self._refresh_hits) > 1024:
                    self._refresh_hits.pop(next(iter(self._refresh_hits)))

    _LOGIN_WINDOW = 15 * 60

    def _check_password(self, address: str, password: object) -> None:
        addr_key = normalize_rate_limit_key(address)
        with self._lock:
            now = int(self._now())
            cutoff = now - self._LOGIN_WINDOW
            self._global_failures = [stamp for stamp in self._global_failures if stamp > cutoff]
            for key, stamps in list(self._failed_logins.items()):
                recent = [stamp for stamp in stamps if stamp > cutoff]
                if recent:
                    self._failed_logins[key] = recent
                else:
                    del self._failed_logins[key]
            if len(self._failed_logins.get(addr_key, ())) >= 5:
                raise OAuthError("temporarily_unavailable", "该地址尝试过多，请稍后再试", 429)
            if len(self._global_failures) >= 50 and now < self._next_login_attempt:
                raise OAuthError("temporarily_unavailable", "授权请求过多，请稍后再试", 429)
            self._next_login_attempt = now + 60
            if hmac.compare_digest(str(password).encode(), self.password.encode()):
                self._failed_logins.pop(addr_key, None)
                return
            if addr_key not in self._failed_logins and len(self._failed_logins) >= self._MAX_FAILED_IPS:
                _evict_failed_login_slot(self._failed_logins, self._MAX_FAILED_IPS)
            self._failed_logins.setdefault(addr_key, []).append(now)
            self._global_failures.append(now)
            raise OAuthError("access_denied", "密码错误", 200, show_form=True)

    # -- tokens ---------------------------------------------------------
    def _token_pair(self, client_id: str, scope: str, include_refresh: bool = True) -> dict:
        now = int(self._now())
        access_token = self._sign({
            "typ": "access",
            "iss": self.public_url,
            "aud": self.resource,
            "client_id": client_id,
            "scope": scope,
            "iat": now,
            "exp": now + self._access_ttl,
            "jti": secrets.token_urlsafe(12),
        })
        response = {
            "access_token": access_token,
            "token_type": "Bearer",
            "expires_in": self._access_ttl,
            "scope": scope,
        }
        if include_refresh:
            response["refresh_token"] = self._sign({
                "typ": "refresh",
                "iss": self.public_url,
                "aud": self.resource,
                "client_id": client_id,
                "scope": scope,
                "iat": now,
                "exp": now + self._refresh_ttl,
                "jti": secrets.token_urlsafe(16),
            })
        return response

    def exchange_token(self, params: dict) -> dict:
        if not isinstance(params, dict):
            raise OAuthError("invalid_request", "token parameters must be an object")
        grant_type = params.get("grant_type", "")
        client_id = params.get("client_id", "")
        if self.verify_client(client_id) is None:
            raise OAuthError("invalid_client", "unknown or expired client_id", 401)
        resource = params.get("resource")
        if resource not in (None, ""):
            if not isinstance(resource, str) or resource not in {self.resource, self.public_url}:
                raise OAuthError("invalid_target", "invalid resource")
        if grant_type == "authorization_code":
            claims = self._verify_token(params.get("code", ""), "code")
            if claims is None or claims.get("aud") != self.resource:
                raise OAuthError("invalid_grant", "invalid or expired code")
            if claims.get("client_id") != client_id:
                raise OAuthError("invalid_grant", "code was not issued to this client")
            if claims.get("redirect_uri") != params.get("redirect_uri"):
                raise OAuthError("invalid_grant", "redirect_uri does not match")
            verifier = params.get("code_verifier")
            if not isinstance(verifier, str) or not _VERIFIER_RE.fullmatch(verifier):
                raise OAuthError("invalid_grant", "invalid code_verifier")
            challenge = _b64url(hashlib.sha256(verifier.encode()).digest())
            if not hmac.compare_digest(challenge.encode("ascii"),
                                       str(claims.get("code_challenge", "")).encode("utf-8")):
                raise OAuthError("invalid_grant", "PKCE verification failed")
            granted = scope_set(claims.get("scope"))
            if READ_SCOPE not in granted or not granted.issubset(set(self.scopes)):
                raise OAuthError("invalid_grant", "authorization code scope is no longer permitted")
            if not self._mark_code_used(str(claims.get("jti", "")), int(claims["exp"])):
                raise OAuthError("invalid_grant", "code has already been used")
            scope = " ".join(item for item in self.scopes if item in granted)
            return self._token_pair(client_id, scope)
        if grant_type == "refresh_token":
            claims = self._verify_token(params.get("refresh_token", ""), "refresh")
            if claims is None or claims.get("aud") != self.resource:
                raise OAuthError("invalid_grant", "invalid or expired refresh_token")
            if claims.get("client_id") != client_id:
                raise OAuthError("invalid_grant", "refresh_token was not issued to this client")
            # Rotate refresh tokens (OAuth 2.1 for public clients) and remember the
            # used jti so a replayed token is rejected instead of minting another
            # 30-day token. The store is in-memory; see README for the restart caveat.
            granted = scope_set(claims.get("scope")) & set(self.scopes)
            if READ_SCOPE not in granted:
                raise OAuthError("invalid_grant", "refresh_token scope is no longer permitted")
            jti = str(claims.get("jti", ""))
            self._check_refresh_rate(client_id)
            if not jti or not self._mark_refresh_used(jti, int(claims["exp"])):
                raise OAuthError("invalid_grant", "refresh_token has already been used")
            scope = " ".join(item for item in self.scopes if item in granted)
            return self._token_pair(client_id, scope)
        raise OAuthError("unsupported_grant_type", "unsupported grant_type")

    def access_claims(self, token: object) -> dict | None:
        claims = self._verify_token(token, "access")
        if claims is None or claims.get("aud") != self.resource:
            return None
        granted = scope_set(claims.get("scope")) & set(self.scopes)
        if READ_SCOPE not in granted:
            return None
        active_claims = dict(claims)
        active_claims["scope"] = " ".join(item for item in self.scopes if item in granted)
        return active_claims

    # -- front-channel authorization ------------------------------------
    def authorize(self, params: dict, password: object, confirm_write: object,
                  address: str) -> str:
        """Validate the password and build the redirect back to the client."""
        _, scope = self.validate_authorization_request(params)
        if WRITE_SCOPE in scope_set(scope) and confirm_write != "yes":
            raise OAuthError("access_denied", "请先勾选写入权限确认", 200, show_form=True)
        self._check_password(address, password)
        code = self._sign_authorization_code(params, scope)
        query = [("code", code)]
        if "state" in params:
            query.append(("state", str(params["state"])))
        parsed = urllib.parse.urlsplit(params["redirect_uri"])
        existing = [
            (key, value) for key, value in urllib.parse.parse_qsl(
                parsed.query, keep_blank_values=True)
            if key not in {"code", "state", "error", "error_description"}
        ]
        return urllib.parse.urlunsplit((
            parsed.scheme,
            parsed.netloc,
            parsed.path,
            urllib.parse.urlencode(existing + query),
            "",
        ))

    def authorization_page(self, params: dict, error: str = "") -> str:
        try:
            client, scope = self.validate_authorization_request(params)
            requested = scope_set(scope)
        except OAuthError as exc:
            return (
                "<!doctype html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
                "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
                "<title>授权请求无效</title></head><body>"
                "<h1>授权请求无效</h1><p>" + html.escape(exc.description) + "</p>"
                "</body></html>"
            )
        write_requested = WRITE_SCOPE in requested
        hidden = "".join(
            f'<input type="hidden" name="{html.escape(key)}" '
            f'value="{html.escape(str(params[key]))}">'
            for key in _AUTH_FORM_FIELDS
            if key in params and params[key] is not None
        )
        error_html = f'<p class="error" role="alert">{html.escape(error)}</p>' if error else ""
        access_text = (
            "允许读取你的网易云音乐歌单、听歌记录、红心歌曲、私信列表、私人雷达和每日推荐，并获取歌曲播放地址。"
        )
        if write_requested:
            access_text += (
                " 同时允许创建/删除歌单、公开或隐藏歌单、上传封面、增删排序歌曲、红心或取消红心、"
                "记录推荐反馈、关注/取关用户与歌手、发表评论、发送私信、控制主机/Mac 播放及管理周期任务。"
                " 每次写入都会直接作用于你的网易云账号或本地服务。"
            )
        write_confirmation = (
            '<label class="warning"><input type="checkbox" name="confirm_write" value="yes" required> '
            "我明白此授权允许修改我的网易云账号</label>"
            if write_requested
            else ""
        )
        scope_html = "".join(
            f"<li><code>{html.escape(item)}</code></li>" for item in sorted(requested)
        )
        return (
            "<!doctype html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
            "<title>授权 NetEase Music Studio</title><style>"
            ":root{color-scheme:light dark}body{font:16px/1.6 system-ui,-apple-system,"
            "'Segoe UI',sans-serif;max-width:34rem;margin:8vh auto;padding:1.5rem;color:#1f2328}"
            "h1{font-size:1.5rem;margin:0 0 .5rem}p{margin:.75rem 0}"
            "form{display:grid;gap:1rem;margin-top:1.5rem}input,button{font:inherit;padding:.75rem}"
            "button{cursor:pointer;border:1px solid #1f6feb;background:#1f6feb;color:white;"
            "border-radius:.5rem}input[type=password]{border:1px solid #8c959f;border-radius:.5rem}"
            ".error{color:#b3261e}.warning{color:#9a6700}code{font-size:.9em}"
            "ul{padding-left:1.25rem}body{background:#fff}@media(prefers-color-scheme:dark){"
            "body{background:#0d1117;color:#e6edf3}input[type=password]{background:#161b22;"
            "color:#e6edf3;border-color:#30363d}button{background:#238636;border-color:#238636}}"
            "</style></head><body><h1>NetEase Music Studio</h1>"
            "<p>客户端：<strong>" + html.escape(str(client.get("client_name") or "未命名 MCP 客户端"))
            + "</strong></p>"
            "<p>回调地址：<code>" + html.escape(str(params.get("redirect_uri", "")))
            + "</code></p>"
            "<p class=\"warning\" style=\"font-size:.85rem\">客户端名称由请求方自报；"
            "请先确认上面的回调地址属于你信任的客户端，再输入密码。</p>"
            "<p>" + access_text + "</p>"
            "<ul>" + scope_html + "</ul>" + error_html
            + '<form method="post" action="/authorize">' + hidden + write_confirmation
            + '<label>部署密码 <input type="password" name="password" required '
              'autocomplete="current-password" autofocus></label>'
            + '<button type="submit">授权一次</button></form>'
            "<p style=\"font-size:.8rem;opacity:.7\">密码只用于确认你是部署者，不会发送给客户端。</p>"
            "</body></html>"
        )

    # -- stream capability tokens ---------------------------------------
    def sign_stream(self, song_id: object, level: str = "standard", ttl: int = 3600) -> str:
        return self._stream.sign(song_id, level, ttl)

    def verify_stream(self, token: object, song_id: object) -> dict | None:
        return self._stream.verify(token, song_id)
