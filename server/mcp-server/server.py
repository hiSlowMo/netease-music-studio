#!/usr/bin/env python3
"""NetEase Music Studio - a self-hosted MCP server for NetEase Cloud Music.

Pure Python, zero required dependencies. It connects AI clients (ChatGPT web,
Claude, local agents, ...) to the owner's NetEase account: playlists, listening
history, liked songs, Private Radar, recommendations, lyrics, playback URLs and
account writes.

Based on Vael-KY/netease-music-mcp (MIT). The OAuth 2.1/PKCE layer is adapted
from Rainlxyl/netease-music-mcp-safe (MIT). See NOTICE.md.

License: MIT
"""
import argparse, http.client, http.server, ipaddress, json, os, re, ssl, sys, urllib.request, urllib.parse, urllib.error, threading, uuid, time, logging
import base64, errno, hashlib, hmac, math, queue, secrets, socket, sqlite3, string, socketserver
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone
from html import escape as html_escape
from http.server import HTTPServer

from listening import artist_change, event_timestamp, period_bounds, summarize
from music_automation import CADENCES, WORKFLOWS, MusicScheduler, next_occurrence
from music_state import (
    EVENT_ORIGINS as _EVENT_ORIGINS,
    EXPOSURE_STAGES as _EXPOSURE_STAGES,
    FEEDBACK_WEIGHTS as _FEEDBACK_WEIGHTS,
    MusicState,
    normalize_agent_name,
)
from native_playback import NetEaseMacPlayer
from oauth import (
    AUDIO_LEVELS,
    DEFAULT_SCOPES,
    OAuthError,
    OAuthProvider,
    READ_SCOPE,
    StreamTokenSigner,
    WRITE_SCOPE,
    normalize_public_url,
    scope_set,
)
from music_metadata import SongMetadata, playback_track, preference_profile
from playback import HostPlayer, PlaybackError
from playback_bridge import BridgeError, PlaybackBridge, bridge_token, is_playback_call
from playback_widget import HANDOFF_OUTPUT_SCHEMA, WIDGET_RESOURCE, WIDGET_TOOL_META, iphone_song_links, read_widget
from playlist_cover import CoverError, read_image, upload_image
from qrlogin import (
    WebLoginManager,
    create_qr_session,
    poll_qr_session,
    refresh_netease_cookie,
    run_cli_qr_login,
    run_cli_refresh_cookie,
    save_cookie_to_env,
)
from recommender import (
    DISCOVERY_GENRES as _DISCOVERY_GENRES,
    EVIDENCE_LEVELS as _EVIDENCE_LEVELS,
    RECALL_SOURCES as _RECALL_SOURCES,
    STRATEGY_VARIANTS as _STRATEGY_VARIANTS,
    TEMPO_BANDS as _TEMPO_BANDS,
    get_candidate_evidence as _get_candidate_evidence_impl,
    get_candidate_relations as _get_candidate_relations_impl,
    get_feedback_history as _get_feedback_history_impl,
    get_listening_evidence as _get_listening_evidence_impl,
    get_listening_sessions as _get_listening_sessions_impl,
    get_recommendation_history as _get_recommendation_history_impl,
    get_taste_memory as _get_taste_memory_impl,
    get_user_taste_profile as _get_user_taste_profile_impl,
    invalidate_account_caches as _invalidate_account_caches,
    invalidate_owned_library_cache as _invalidate_owned_library_cache,
    recommend_music as _recommend_music_impl,
    record_implicit_action as _record_implicit_action,
    record_recommendation_feedback as _record_recommendation_feedback_impl,
)
from together.lyrics import lines_at, timed_lines

VERSION = "5.3.0"

# --- .env loading ---
_DOTENV_PATH = None

def resolve_env_path():
    """Path to the active .env file (loaded one, or project root .env by default)."""
    if _DOTENV_PATH:
        return _DOTENV_PATH
    here = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(os.path.dirname(os.path.dirname(here)), '.env')

def _safe_dotenv_candidate(path):
    """True when path is a regular file and not world-writable on POSIX."""
    try:
        if not os.path.isfile(path):
            return False
        if os.name == "posix" and (os.stat(path).st_mode & 0o002):
            return False
        return True
    except OSError:
        return False

def _load_dotenv():
    """Load KEY=VALUE lines from a .env file; variables already in the environment win.

    Never reads os.getcwd() automatically so launching from an untrusted working
    directory cannot inject MCP_ALLOW_UNAUTHENTICATED or redirect MCP_MUSIC_DB.
    """
    global _DOTENV_PATH
    explicit = os.environ.get("MCP_ENV_FILE", "").strip()
    if explicit:
        candidates = (os.path.abspath(os.path.expanduser(explicit)),)
    else:
        here = os.path.dirname(os.path.abspath(__file__))
        candidates = (
            os.path.join(os.path.dirname(os.path.dirname(here)), '.env'),
            os.path.join(here, '.env'),
        )
    for path in candidates:
        if not _safe_dotenv_candidate(path):
            continue
        _DOTENV_PATH = path
        for key, value in _read_env_file(path).items():
            if key not in os.environ:
                os.environ[key] = value
        return

def _read_env_file(path):
    """Read KEY=VALUE pairs from a .env file without mutating the environment."""
    values = {}
    try:
        with open(path, encoding='utf-8') as f:
            raw_text = f.read()
        for raw_line in raw_text.split('\n'):
            line = raw_line.rstrip('\r').strip()
            if not line or line.startswith('#') or '=' not in line:
                continue
            key, _, value = line.partition('=')
            key, value = key.strip(), value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
                value = value[1:-1]
            if key:
                values[key] = value
    except OSError:
        pass
    return values

def _load_cli_env(path):
    """Make --env <path> the authoritative credential source for CLI login commands."""
    global NETEASE_COOKIE, NETEASE_CSRF, NETEASE_UID, _DOTENV_PATH
    if not path:
        return
    target = os.path.abspath(os.path.expanduser(path))
    _DOTENV_PATH = target
    values = _read_env_file(target)
    NETEASE_COOKIE = values.get("NETEASE_COOKIE", "")
    NETEASE_CSRF = values.get("NETEASE_CSRF", "")
    NETEASE_UID = values.get("NETEASE_UID", "")
    os.environ["NETEASE_COOKIE"] = NETEASE_COOKIE
    if NETEASE_CSRF:
        os.environ["NETEASE_CSRF"] = NETEASE_CSRF
    else:
        os.environ.pop("NETEASE_CSRF", None)
    if NETEASE_UID:
        os.environ["NETEASE_UID"] = NETEASE_UID
    else:
        os.environ.pop("NETEASE_UID", None)

_load_dotenv()

# --- Configuration ---
NETEASE_COOKIE = os.environ.get("NETEASE_COOKIE", "")
NETEASE_CSRF = os.environ.get("NETEASE_CSRF", "")
NETEASE_UID = os.environ.get("NETEASE_UID", "")  # optional; looked up automatically if empty
PORT = int(os.environ.get("MCP_PORT", "3456"))
HOST = os.environ.get("MCP_HOST", "0.0.0.0")
# Optional shared secret. When set, every MCP request needs `Authorization: Bearer <token>`.
# MCP_ACCESS_TOKEN is accepted as an alias used by Rainlxyl's OAuth implementation.
AUTH_TOKEN = (os.environ.get("MCP_AUTH_TOKEN") or os.environ.get("MCP_ACCESS_TOKEN") or "").strip()
ALLOW_UNAUTHENTICATED = os.environ.get("MCP_ALLOW_UNAUTHENTICATED", "false").lower() in ("1", "true", "yes", "on")
# Browser origins allowed to call the server (comma-separated, exact match such as
# https://chat.example.com). Requests without an Origin header (CLI clients, servers)
# are not affected; localhost origins are always allowed.
ALLOWED_ORIGINS = {o.strip().rstrip('/') for o in os.environ.get("MCP_ALLOWED_ORIGINS", "").split(',') if o.strip()}
# Only enable behind a reverse proxy you control: it makes the /authorize rate
# limiter use X-Forwarded-For instead of the proxy's address.
TRUST_PROXY = os.environ.get("MCP_TRUST_PROXY", "false").lower() in ("1", "true", "yes", "on")
LOG_LEVEL = os.environ.get("LOG_LEVEL", "INFO").upper()
try:
    TZ_OFFSET_HOURS = float(os.environ.get("NETEASE_TZ_OFFSET", "0"))  # timezone of timestamps in tool output
except ValueError:
    TZ_OFFSET_HOURS = 0.0

# --- OAuth / read-only configuration ---
# Set MCP_PUBLIC_URL and MCP_OAUTH_PASSWORD together to enable the browser OAuth
# flow used by ChatGPT and other hosted MCP clients. The static bearer token above
# keeps working for CLI clients.
PUBLIC_URL = os.environ.get("MCP_PUBLIC_URL", "").strip().rstrip("/")
OAUTH_PASSWORD = os.environ.get("MCP_OAUTH_PASSWORD", "")
OAUTH_SIGNING_KEY = os.environ.get("MCP_OAUTH_SIGNING_KEY", "").strip()
READ_ONLY = os.environ.get("MCP_READ_ONLY", "false").lower() in ("1", "true", "yes", "on")
PLAYER_ENABLED = os.environ.get("MCP_PLAYER_ENABLED", "false").lower() in ("1", "true", "yes", "on")
PLAYER_MPV = os.environ.get("MCP_PLAYER_MPV", "mpv")
PLAYER_AUDIO_OUTPUT = os.environ.get("MCP_PLAYER_AUDIO_OUTPUT", "")
PLAYER_LOG_HISTORY = os.environ.get("MCP_PLAYER_LOG_HISTORY", "true").lower() in ("1", "true", "yes", "on")
PLAYER_MAC_ENABLED = os.environ.get("MCP_PLAYER_MAC_ENABLED", "false").lower() in ("1", "true", "yes", "on")
PLAYBACK_BRIDGE_PORT = os.environ.get("MCP_PLAYBACK_BRIDGE_PORT", "").strip()
PLAYBACK_BRIDGE_TOKEN_FILE = os.environ.get("MCP_PLAYBACK_BRIDGE_TOKEN_FILE", "").strip()
AUTOMATION_ENABLED = os.environ.get("MCP_AUTOMATION_ENABLED", "false").lower() in ("1", "true", "yes", "on")
HOST_PLAYER = None
MAC_PLAYER = NetEaseMacPlayer()
REMOTE_PLAYBACK = None
MUSIC_SCHEDULER = None
MUSIC_METADATA = SongMetadata()
MUSIC_STATE = MusicState(os.environ.get("MCP_MUSIC_DB") or os.path.join(
    os.path.dirname(resolve_env_path()), "data", "music-agent.sqlite"))
PRIVATE_RADAR_ID = os.environ.get("NETEASE_PRIVATE_RADAR_ID", "3136952023").strip()
AUTO_REFRESH = os.environ.get("NETEASE_AUTO_REFRESH", "false").lower() in ("1", "true", "yes", "on")
try:
    AUTO_REFRESH_HOURS = max(1.0, min(168.0, float(os.environ.get("NETEASE_AUTO_REFRESH_HOURS", "24"))))
except ValueError:
    AUTO_REFRESH_HOURS = 24.0
def _derive_key(secret, purpose):
    """Stretch a configured secret into a fixed 32-byte HMAC key.

    Short legacy MCP_AUTH_TOKEN values therefore keep working, and the deployment
    password is never used directly as a token-signing key.
    """
    return hashlib.sha256((purpose + "\0" + secret).encode()).digest()

# One source secret for OAuth and stream tokens. MCP_OAUTH_SIGNING_KEY wins,
# then MCP_AUTH_TOKEN; purposes are domain-separated below. With neither set, a
# random per-process secret is used, so stream links die on restart.
SIGNING_SECRET = OAUTH_SIGNING_KEY or AUTH_TOKEN or secrets.token_hex(32)
OAUTH = None
OAUTH_SCOPES = (READ_SCOPE,) if READ_ONLY else DEFAULT_SCOPES
if PUBLIC_URL and OAUTH_PASSWORD:
    try:
        OAUTH = OAuthProvider(
            public_url=PUBLIC_URL,
            password=OAUTH_PASSWORD,
            signing_key=_derive_key(SIGNING_SECRET, "netease-music-studio/oauth/signing/v1"),
            scopes=OAUTH_SCOPES,
        )
        PUBLIC_URL = OAUTH.public_url
    except ValueError as exc:
        raise SystemExit(f"OAuth configuration error: {exc}") from None
STREAM_SIGNER = StreamTokenSigner(
    _derive_key(SIGNING_SECRET, "netease-music-studio/stream/signing/v1")
)
WEB_LOGIN = WebLoginManager(
    signing_key=secrets.token_bytes(32),
    oauth_provider=OAUTH,
    static_token=AUTH_TOKEN,
    secure_cookie=PUBLIC_URL.startswith("https://"),
)

def _web_login():
    """Keep WebLoginManager synchronized with live auth globals (also helps tests)."""
    WEB_LOGIN._oauth = OAUTH
    WEB_LOGIN._static_token = AUTH_TOKEN
    WEB_LOGIN._secure_cookie = PUBLIC_URL.startswith("https://")
    return WEB_LOGIN

logging.basicConfig(level=getattr(logging, LOG_LEVEL, logging.INFO),
                    format='%(asctime)s [%(levelname)s] %(message)s')
logger = logging.getLogger("mcp-netease")

# --- Cookie / CSRF helpers ---
# NetEase's web client always sends a full cookie jar (device ids, __csrf, ...), and its
# gateway may reject incomplete cookies on playlist create/update. Missing cookies are
# filled with defaults used by community NeteaseCloudMusicApi projects; whether this
# resolves a particular 403 still needs an authenticated live test.
# Whatever you put in NETEASE_COOKIE always wins; nothing you supplied is overridden.
_UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) '
       'Chrome/124.0.0.0 Safari/537.36')

def _parse_cookie(raw):
    """'a=1; b=2' -> {'a': '1', 'b': '2'}. A bare value without '=' is taken as MUSIC_U."""
    raw = (raw or '').strip()
    if raw and '=' not in raw:
        raw = 'MUSIC_U=' + raw
    jar = {}
    for part in raw.split(';'):
        key, sep, value = part.strip().partition('=')
        if sep and key:
            jar[key] = value.strip()
    return jar

_DEVICE = {}

def _device_cookies():
    """A fake-but-consistent device identity, generated once per process."""
    if not _DEVICE:
        nuid = secrets.token_hex(16)
        now_ms = int(time.time() * 1000)
        tag = ''.join(secrets.choice(string.ascii_lowercase) for _ in range(6))
        _DEVICE.update({
            '__remember_me': 'true', 'ntes_kaola_ad': '1',
            '_ntes_nuid': nuid, '_ntes_nnid': f'{nuid},{now_ms}',
            'WNMCID': f'{tag}.{now_ms}.01.0', 'WEVNSM': '1.0.0',
            'NMTID': '00O' + secrets.token_hex(19),
            'os': 'pc', 'appver': '3.1.17.204416',
            'osver': 'Microsoft-Windows-10-Professional-build-19045-64bit',
            'channel': 'netease',
        })
    return _DEVICE

_COOKIE_OVERRIDE = threading.local()
_COOKIE_STATE_LOCK = threading.Lock()
_ENV_WRITE_LOCK = threading.Lock()
_COOKIE_GENERATION = 0

def _cookie_state():
    """Return an atomic snapshot of the active primary cookie, CSRF and generation."""
    with _COOKIE_STATE_LOCK:
        return NETEASE_COOKIE, NETEASE_CSRF, _COOKIE_GENERATION

def current_cookie():
    """The account cookie in use. Normally NETEASE_COOKIE; inside `using_cookie(...)` it is
    that cookie instead, for this thread only (the Listen Together extension uses this to
    act as a second account without touching the normal tools)."""
    override = getattr(_COOKIE_OVERRIDE, 'value', None)
    return NETEASE_COOKIE if override is None else override

def apply_netease_cookie(cookie_str, csrf="", persist=True, env_path=None,
                         expected_generation=None):
    """Hot-reload NETEASE_COOKIE in memory, clear stale UID/account caches, and save .env."""
    global NETEASE_COOKIE, NETEASE_CSRF, NETEASE_UID, _COOKIE_GENERATION
    cookie_str = (cookie_str or "").strip()
    csrf = (csrf or "").strip()
    if (not cookie_str or not cookie_str.isascii()
            or any(ord(ch) < 0x20 or ord(ch) == 0x7f for ch in cookie_str)):
        raise ValueError("invalid cookie value")
    if not csrf.isascii() or any(ord(ch) < 0x20 or ord(ch) == 0x7f for ch in csrf):
        raise ValueError("invalid csrf value")
    jar = _parse_cookie(cookie_str)
    next_csrf = "" if "__csrf" in jar else csrf
    saved_path = None
    with _COOKIE_STATE_LOCK:
        if expected_generation is not None and expected_generation != _COOKIE_GENERATION:
            raise RuntimeError("active cookie changed during refresh")
        NETEASE_COOKIE = cookie_str
        NETEASE_CSRF = next_csrf
        NETEASE_UID = ""
        _COOKIE_GENERATION += 1
        applied_gen = _COOKIE_GENERATION
        os.environ["NETEASE_COOKIE"] = cookie_str
        if next_csrf:
            os.environ["NETEASE_CSRF"] = next_csrf
        else:
            os.environ.pop("NETEASE_CSRF", None)
        os.environ.pop("NETEASE_UID", None)
        with _UID_CACHE_LOCK:
            _UID_CACHE.clear()
        with _VERIFIED_ACCOUNT_LOCK:
            _VERIFIED_ACCOUNT.clear()
        with _STREAM_CACHE_LOCK:
            _STREAM_CACHE.clear()
        with _LYRIC_CACHE_LOCK:
            _LYRIC_CACHE.clear()
        with _CATEGORY_SONGS_LOCK:
            _CATEGORY_SONGS_CACHE.clear()
        _invalidate_account_caches()
    if persist:
        target_env = env_path or resolve_env_path()
        with _ENV_WRITE_LOCK:
            if _cookie_state()[2] == applied_gen:
                saved_path = save_cookie_to_env(target_env, cookie_str, next_csrf)
    return saved_path

def _active_cookie_and_csrf():
    """Return (cookie_str, csrf_fallback) consistently even across hot reloads."""
    override = getattr(_COOKIE_OVERRIDE, 'value', None)
    if override is not None:
        return override, getattr(_COOKIE_OVERRIDE, 'csrf', '')
    cookie, csrf, _ = _cookie_state()
    return cookie, csrf

class using_cookie:
    """Use the given credentials for requests in this thread until the block exits."""
    def __init__(self, cookie, csrf="", *, generation=None):
        self.cookie = cookie
        self.csrf = csrf
        self.generation = generation

    def __enter__(self):
        self.previous = (
            getattr(_COOKIE_OVERRIDE, 'value', None),
            getattr(_COOKIE_OVERRIDE, 'csrf', ''),
            getattr(_COOKIE_OVERRIDE, 'generation', None),
        )
        _COOKIE_OVERRIDE.value = self.cookie
        _COOKIE_OVERRIDE.csrf = self.csrf
        _COOKIE_OVERRIDE.generation = self.generation
        return self

    def __exit__(self, *exc):
        _COOKIE_OVERRIDE.value, _COOKIE_OVERRIDE.csrf, _COOKIE_OVERRIDE.generation = self.previous
        return False

@contextmanager
def _pinned_netease_cookie():
    """Keep multi-step writes on one account, including a possible route fallback."""
    override = getattr(_COOKIE_OVERRIDE, 'value', None)
    if override is not None:
        pinned_gen = getattr(_COOKIE_OVERRIDE, 'generation', None)
        if pinned_gen is not None:
            yield pinned_gen
            return
        cookie, _, cur_gen = _cookie_state()
        yield cur_gen if (override and override == cookie) else None
        return
    cookie, csrf, generation = _cookie_state()
    with using_cookie(cookie, csrf, generation=generation):
        yield generation

def build_cookie_header():
    cookie, csrf = _active_cookie_and_csrf()
    jar = _parse_cookie(cookie)
    if csrf and '__csrf' not in jar:
        jar['__csrf'] = csrf  # the csrf_token we send must also be present as a cookie
    for key, value in _device_cookies().items():
        jar.setdefault(key, value)
    return '; '.join(f'{k}={v}' for k, v in jar.items())

def get_csrf():
    cookie, csrf = _active_cookie_and_csrf()
    return _parse_cookie(cookie).get('__csrf') or csrf or ''

def _hint(*results):
    """Short, actionable explanation for the usual failure codes."""
    codes = {r.get('code') for r in results if isinstance(r, dict)}
    if 403 in codes:
        return ("403 illegal request: put the FULL Cookie header copied from music.163.com "
                "(DevTools > Network > any request > Cookie) into NETEASE_COOKIE; "
                "it must contain MUSIC_U and __csrf")
    if 301 in codes:
        return "Not logged in or session expired: refresh MUSIC_U / __csrf in NETEASE_COOKIE"
    if -460 in codes or 460 in codes:
        return "NetEase risk control flagged this server's IP or cookie; retry later or use the full browser cookie"
    return None

def _with_hint(result):
    hint = _hint(result)
    return dict(result, hint=hint) if hint else result

def _netease_result(value):
    if not isinstance(value, dict) or type(value.get('code')) is not int:
        return {"code": -1, "error": "Invalid response from NetEase"}
    return value

_MAX_API_JSON_BYTES = 8 * 1024 * 1024

def _read_bounded_bytes(resp, max_bytes=_MAX_API_JSON_BYTES):
    data = resp.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError("Upstream response exceeded size limit")
    return data

def _http_error_result(path, e):
    """Turn an HTTPError into a result dict that keeps structured NetEase error codes without echoing raw HTML."""
    try:
        with e:
            raw = e.read(16384).decode('utf-8', 'replace')
    except Exception:
        raw = ''
    logger.error("NetEase HTTP %s [%s]", e.code, path.split('?', 1)[0])
    try:
        body = json.loads(raw)
        if isinstance(body, dict):
            safe_body = {
                k: body[k]
                for k in ('code', 'msg', 'message')
                if k in body and isinstance(body[k], (int, str))
            }
            if type(safe_body.get('code')) is not int or safe_body['code'] == 200:
                safe_body['code'] = e.code
            safe_body['http_status'] = e.code
            return safe_body
    except ValueError:
        pass
    reason = _safe_header_value(str(getattr(e, 'reason', '') or ''), max_len=120) or "HTTP Error"
    return {"code": e.code, "http_status": e.code, "error": f"HTTP {e.code}: {reason}"}

# --- NetEase API Helper ---
_SSL_CONTEXT = None
_SSL_CONTEXT_LOCK = threading.Lock()
_SYSTEM_CA_FILES = ("/etc/ssl/cert.pem", "/etc/ssl/certs/ca-certificates.crt")

def _ssl_context():
    """Default TLS context with fallback to the OS CA store when OpenSSL loaded none
    (e.g. python.org macOS installers before Install Certificates.command is run)."""
    global _SSL_CONTEXT
    if _SSL_CONTEXT is not None:
        return _SSL_CONTEXT
    with _SSL_CONTEXT_LOCK:
        if _SSL_CONTEXT is not None:
            return _SSL_CONTEXT
        ctx = ssl.create_default_context()
        if not ctx.cert_store_stats().get("x509_ca"):
            for cafile in _SYSTEM_CA_FILES:
                if os.path.isfile(cafile):
                    try:
                        ctx.load_verify_locations(cafile=cafile)
                        break
                    except OSError:
                        continue
        _SSL_CONTEXT = ctx
        return _SSL_CONTEXT

def _trusted_netease_url(url):
    """True only for HTTPS URLs on music.163.com or its subdomains, with no userinfo."""
    if not isinstance(url, str) or not url or any(ord(ch) <= 0x20 or ord(ch) == 0x7f for ch in url):
        return False
    try:
        parsed = urllib.parse.urlsplit(url)
        port = parsed.port
    except ValueError:
        return False
    if parsed.scheme != 'https' or parsed.username is not None or parsed.password is not None:
        return False
    host = (parsed.hostname or '').lower().rstrip('.')
    if host != 'music.163.com' and not host.endswith('.music.163.com'):
        return False
    return port in (None, 443)

ALLOW_PRIVATE_MEDIA = os.environ.get("MCP_ALLOW_PRIVATE_MEDIA", "false").lower() in ("1", "true", "yes", "on")

_INTERNAL_HOST_SUFFIXES = (
    ".localhost", ".local", ".internal", ".home.arpa", ".localdomain", ".lan", ".corp",
)
_SAFE_AUDIO_CONTENT_TYPES = frozenset({
    "audio/mpeg", "audio/mp3", "audio/mp4", "audio/aac", "audio/flac",
    "audio/x-flac", "audio/ogg", "audio/wav", "audio/x-wav", "audio/webm",
    "audio/opus", "audio/x-m4a", "application/ogg", "application/octet-stream",
})


def _safe_media_content_type(raw):
    if not isinstance(raw, str):
        return "audio/mpeg"
    clean = raw.split(";", 1)[0].strip().lower()
    if clean in _SAFE_AUDIO_CONTENT_TYPES:
        return clean
    return "audio/mpeg"


def _safe_header_value(value, max_len=256):
    if not isinstance(value, str):
        return None
    if not value or len(value) > max_len or any(ord(ch) < 0x20 or ord(ch) == 0x7f for ch in value):
        return None
    return value.strip()


_NAT64_WELL_KNOWN = ipaddress.IPv6Network("64:ff9b::/96")
_NAT64_LOCAL_USE = ipaddress.IPv6Network("64:ff9b:1::/48")


def _is_public_unicast_ip(addr):
    """True only for globally routable unicast IPs (blocking multicast, mapped IPv4, and private NAT64)."""
    if isinstance(addr, str):
        addr = ipaddress.ip_address(addr)
    if addr.version == 6:
        if addr.ipv4_mapped is not None:
            addr = addr.ipv4_mapped
        elif addr in _NAT64_WELL_KNOWN or addr in _NAT64_LOCAL_USE:
            embedded = ipaddress.IPv4Address(int(addr) & 0xFFFFFFFF)
            return bool(embedded.is_global and not embedded.is_multicast)
    return bool(addr.is_global and not addr.is_multicast)


def _valid_media_url(url):
    """True only for plain HTTP/HTTPS media URLs with a public hostname and no userinfo."""
    if (not isinstance(url, str) or not url or not url.isascii()
            or any(ord(ch) <= 0x20 or ord(ch) == 0x7f for ch in url)):
        return False
    try:
        parsed = urllib.parse.urlsplit(url)
        port = parsed.port
    except ValueError:
        return False
    if port is not None and not 1 <= port <= 65535:
        return False
    if (parsed.scheme not in ('http', 'https') or not parsed.hostname
            or parsed.username is not None or parsed.password is not None):
        return False
    if not ALLOW_PRIVATE_MEDIA:
        if port not in (None, 80, 443):
            return False
        host = parsed.hostname.lower().rstrip('.')
        if not host or '%' in host or '\\' in host:
            return False
        if host in ('localhost', 'localhost.localdomain') or host.endswith(_INTERNAL_HOST_SUFFIXES):
            return False
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            # Reject BSD alternate IPv4 literals (127.1, 2130706433, 0x7f000001, 0177.0.0.1).
            try:
                packed = socket.inet_aton(host)
            except OSError:
                if ':' not in host and '.' not in host:
                    return False
            else:
                if not _is_public_unicast_ip(ipaddress.IPv4Address(packed)):
                    return False
        else:
            if not _is_public_unicast_ip(address):
                return False
    return True


def _resolve_validated_media_targets(host, port):
    """Resolve host:port once and verify every returned IP is public unicast."""
    clean_host = (host or "").strip().strip("[]").lower().rstrip(".")
    try:
        infos = socket.getaddrinfo(clean_host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise urllib.error.URLError(f"Could not resolve media host: {type(exc).__name__}") from None
    if not infos:
        raise urllib.error.URLError("Could not resolve media host")
    if not ALLOW_PRIVATE_MEDIA:
        for _, _, _, _, sockaddr in infos:
            ip_str = sockaddr[0].split("%", 1)[0]
            try:
                addr = ipaddress.ip_address(ip_str)
            except ValueError:
                raise urllib.error.URLError("Refused non-IP media target") from None
            if not _is_public_unicast_ip(addr):
                raise urllib.error.URLError("Refused private or non-global media address")
    return infos


def _check_media_host_dns(url):
    """Verify at connect/redirect time that all resolved IPs for a media host are globally routable."""
    if ALLOW_PRIVATE_MEDIA:
        return []
    parsed = urllib.parse.urlsplit(url)
    host = (parsed.hostname or "").lower().rstrip(".")
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    return _resolve_validated_media_targets(host, port)


def _connect_pinned_socket(host, port, timeout, source_address):
    """Resolve once, validate every IP against SSRF rules, and connect directly to the validated sockaddr."""
    infos = _resolve_validated_media_targets(host, port)
    last_err = None
    for af, socktype, proto, _, sa in infos:
        sock = None
        try:
            sock = socket.socket(af, socktype, proto)
            if timeout is not socket._GLOBAL_DEFAULT_TIMEOUT:
                sock.settimeout(timeout)
            if source_address:
                sock.bind(source_address)
            sock.connect(sa)
            return sock
        except OSError as err:
            last_err = err
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass
    if last_err is not None:
        raise last_err
    raise OSError("getaddrinfo returns an empty list")


class _PinnedHTTPConnection(http.client.HTTPConnection):
    """HTTPConnection that eliminates DNS-rebinding TOCTOU by connecting directly to the validated IP."""
    def connect(self):
        if self._tunnel_host:
            if not ALLOW_PRIVATE_MEDIA:
                _resolve_validated_media_targets(self._tunnel_host, self._tunnel_port or 80)
            return super().connect()
        self.sock = _connect_pinned_socket(self.host, self.port, self.timeout, self.source_address)
        try:
            self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError as exc:
            if exc.errno != errno.ENOPROTOOPT:
                raise


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPSConnection that pins the validated IP on connect while preserving TLS SNI/hostname verification."""
    def connect(self):
        if self._tunnel_host:
            if not ALLOW_PRIVATE_MEDIA:
                _resolve_validated_media_targets(self._tunnel_host, self._tunnel_port or 443)
            return super().connect()
        raw_sock = _connect_pinned_socket(self.host, self.port, self.timeout, self.source_address)
        try:
            raw_sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError as exc:
            if exc.errno != errno.ENOPROTOOPT:
                raw_sock.close()
                raise
        try:
            self.sock = self._context.wrap_socket(raw_sock, server_hostname=self.host)
        except Exception:
            try:
                raw_sock.close()
            except OSError:
                pass
            raise


class _PinnedHTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(_PinnedHTTPConnection, req)


class _PinnedHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(
            _PinnedHTTPSConnection, req,
            context=self._context, check_hostname=self._check_hostname,
        )


def _pinned_https_handler():
    return _PinnedHTTPSHandler(context=_ssl_context())


class _NetEaseRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Never forward NetEase account cookies across redirects to untrusted origins."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if fp is not None:
            try:
                fp.close()
            except Exception:
                pass
        if not _trusted_netease_url(newurl):
            raise urllib.error.URLError("Refused redirect to untrusted origin")
        return super().redirect_request(req, fp, code, msg, headers, newurl)

class _MediaRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Only allow HTTP/HTTPS redirects for the media proxy (never file://, ftp://, or private hosts)."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if fp is not None:
            try:
                fp.close()
            except Exception:
                pass
        if not _valid_media_url(newurl):
            raise urllib.error.URLError("Refused redirect to unsupported media URL")
        return super().redirect_request(req, fp, code, msg, headers, newurl)

def _build_strict_opener(*handlers):
    opener = urllib.request.OpenerDirector()
    for handler in handlers:
        opener.add_handler(handler)
    return opener

def _netease_urlopen(req, timeout=15):
    """Open a cookie-bearing NetEase API request without allowing untrusted redirects."""
    url = req.full_url if isinstance(req, urllib.request.Request) else str(req)
    if not _trusted_netease_url(url):
        raise urllib.error.URLError("Refused request to untrusted origin")
    opener = _build_strict_opener(
        urllib.request.ProxyHandler(),
        urllib.request.HTTPSHandler(context=_ssl_context()),
        _NetEaseRedirectHandler(),
        urllib.request.HTTPDefaultErrorHandler(),
        urllib.request.HTTPErrorProcessor(),
        urllib.request.UnknownHandler(),
    )
    return opener.open(req, timeout=timeout)

def _media_urlopen(req, timeout=20):
    """Open an unauthenticated media CDN request (HTTP/HTTPS only, single-lookup IP-pinned)."""
    url = req.full_url if isinstance(req, urllib.request.Request) else str(req)
    if not _valid_media_url(url):
        raise urllib.error.URLError("Unsupported media URL")
    opener = _build_strict_opener(
        urllib.request.ProxyHandler(),
        _PinnedHTTPHandler(),
        _pinned_https_handler(),
        _MediaRedirectHandler(),
        urllib.request.HTTPDefaultErrorHandler(),
        urllib.request.HTTPErrorProcessor(),
        urllib.request.UnknownHandler(),
    )
    return opener.open(req, timeout=timeout)

def netease_request(path, data=None, method='POST', *, timeout=15):
    """Plain /api/ request (body not encrypted). Fine for public/read endpoints."""
    url = f'https://music.163.com{path}'
    headers = {
        'Cookie': build_cookie_header(),
        'Content-Type': 'application/x-www-form-urlencoded',
        'User-Agent': _UA,
        'Referer': 'https://music.163.com/',
    }
    try:
        if data:
            body = urllib.parse.urlencode(data).encode()
        else:
            body = None
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        with _netease_urlopen(req, timeout=timeout) as resp:
            return _netease_result(json.loads(_read_bounded_bytes(resp)))
    except urllib.error.HTTPError as e:
        return _http_error_result(path, e)
    except Exception as e:
        logger.error("NetEase API error [%s]: %s", path.split('?', 1)[0], type(e).__name__)
        return {"code": -1, "error": f"{type(e).__name__}: upstream request failed"}

# --- weapi Encryption (pure Python, zero dependencies) ---
# Some endpoints (e.g. playlist creation) now reject plain /api/ requests.
# NetEase's web client uses "weapi": AES-128-CBC twice + RSA on the key.
# AES is implemented below in pure Python so the project stays dependency-free.

_WEAPI_PRESET_KEY = b'0CoJUm6Qyw8W8jud'
_WEAPI_IV = b'0102030405060708'
_WEAPI_PUB_E = 0x010001
_WEAPI_MODULUS = int(
    '00e0b509f6259df8642dbc35662901477df22677ec152b5ff68ace615bb7b725152b3ab17a876aea8a5aa76d2e417629ec'
    '4ee341f56135fccf695280104e0312ecbda92557c93870114af6c9d05c4f7f0c3685b7a46bee255932575cce10b424d8'
    '13cfe4875d3e82047b97ddef52741d546b8e289dc6935b3ece0462db0a22b8e7', 16)

def _rotl8(x, s):
    return ((x << s) | (x >> (8 - s))) & 0xFF

def _xtime(a):
    return ((a << 1) ^ 0x1B) & 0xFF if a & 0x80 else a << 1

def _build_sbox():
    sbox = [0] * 256
    p = q = 1
    while True:
        p = p ^ ((p << 1) & 0xFF) ^ (0x1B if p & 0x80 else 0)
        q ^= q << 1
        q ^= q << 2
        q ^= q << 4
        q &= 0xFF
        if q & 0x80:
            q ^= 0x09
        x = q ^ _rotl8(q, 1) ^ _rotl8(q, 2) ^ _rotl8(q, 3) ^ _rotl8(q, 4)
        sbox[p] = x ^ 0x63
        if p == 1:
            break
    sbox[0] = 0x63
    return sbox

_SBOX = _build_sbox()

def _expand_key(key):
    w = [list(key[i:i + 4]) for i in range(0, 16, 4)]
    rcon = 1
    for i in range(4, 44):
        t = list(w[i - 1])
        if i % 4 == 0:
            t = t[1:] + t[:1]
            t = [_SBOX[b] for b in t]
            t[0] ^= rcon
            rcon = _xtime(rcon)
        w.append([w[i - 4][j] ^ t[j] for j in range(4)])
    return [sum(w[r * 4:r * 4 + 4], []) for r in range(11)]

def _encrypt_block(block, rks):
    s = [b ^ k for b, k in zip(block, rks[0])]
    for r in range(1, 11):
        s = [_SBOX[b] for b in s]
        s = [s[((i // 4 + i % 4) % 4) * 4 + i % 4] for i in range(16)]
        if r != 10:
            m = []
            for c in range(4):
                a = s[c * 4:c * 4 + 4]
                t = a[0] ^ a[1] ^ a[2] ^ a[3]
                m += [a[i] ^ t ^ _xtime(a[i] ^ a[(i + 1) % 4]) for i in range(4)]
            s = m
        s = [b ^ k for b, k in zip(s, rks[r])]
    return s

def _aes_cbc_encrypt(data, key, iv):
    pad = 16 - len(data) % 16
    data = data + bytes([pad]) * pad
    rks = _expand_key(key)
    prev = list(iv)
    out = bytearray()
    for i in range(0, len(data), 16):
        prev = _encrypt_block([b ^ p for b, p in zip(data[i:i + 16], prev)], rks)
        out += bytes(prev)
    return bytes(out)

def weapi_encrypt(payload):
    """Encrypt a dict into weapi form fields {params, encSecKey}."""
    text = json.dumps(payload).encode()
    alphabet = string.ascii_letters + string.digits
    secret = ''.join(secrets.choice(alphabet) for _ in range(16)).encode()
    first = base64.b64encode(_aes_cbc_encrypt(text, _WEAPI_PRESET_KEY, _WEAPI_IV))
    params = base64.b64encode(_aes_cbc_encrypt(first, secret, _WEAPI_IV)).decode()
    rs = pow(int(secret[::-1].hex(), 16), _WEAPI_PUB_E, _WEAPI_MODULUS)
    return {'params': params, 'encSecKey': format(rs, 'x').zfill(256)}

def _weapi_request(path, payload=None):
    """Make an authenticated weapi request and return (json_dict, set_cookie_headers)."""
    csrf = get_csrf()
    payload = dict(payload or {}, csrf_token=csrf)
    url = f'https://music.163.com/weapi{path}?csrf_token={urllib.parse.quote(csrf, safe="")}'
    headers = {
        'Cookie': build_cookie_header(),
        'Content-Type': 'application/x-www-form-urlencoded',
        'User-Agent': _UA,
        'Referer': 'https://music.163.com/',
        'Origin': 'https://music.163.com',
    }
    try:
        body = urllib.parse.urlencode(weapi_encrypt(payload)).encode()
        req = urllib.request.Request(url, data=body, headers=headers, method='POST')
        with _netease_urlopen(req, timeout=15) as resp:
            set_cookies = resp.headers.get_all('Set-Cookie') or []
            return _netease_result(json.loads(_read_bounded_bytes(resp))), set_cookies
    except urllib.error.HTTPError as e:
        return _http_error_result(f'/weapi{path}', e), []
    except Exception as e:
        logger.error("NetEase weapi error [%s]: %s", path.split('?', 1)[0], type(e).__name__)
        return {"code": -1, "error": f"{type(e).__name__}: upstream request failed"}, []

def netease_weapi(path, payload=None):
    """Make an authenticated weapi (encrypted) request. path like '/playlist/create'."""
    return _weapi_request(path, payload)[0]

# --- eapi (the mobile/desktop client format; used by Listen Together and private messages) ---
_EAPI_KEY = b'e82ckenh8dichen8'
_EAPI_UA = 'NeteaseMusic 9.0.90/5038 (iPhone; iOS 16.2; zh_CN)'
_EAPI_DEVICE_ID = secrets.token_hex(26).upper()

def _aes_ecb_encrypt(data, key):
    pad = 16 - len(data) % 16
    data = data + bytes([pad]) * pad
    rks = _expand_key(key)
    out = bytearray()
    for i in range(0, len(data), 16):
        out += bytes(_encrypt_block(list(data[i:i + 16]), rks))
    return bytes(out)

def eapi_encrypt(api_path, payload):
    """Encrypt a dict for an eapi endpoint. api_path is the '/api/...' form of the route."""
    text = json.dumps(payload, ensure_ascii=False, separators=(',', ':'))
    digest = hashlib.md5(f'nobody{api_path}use{text}md5forencrypt'.encode()).hexdigest()
    data = f'{api_path}-36cd479b6b5-{text}-36cd479b6b5-{digest}'.encode()
    return {'params': _aes_ecb_encrypt(data, _EAPI_KEY).hex().upper()}

def netease_eapi(api_path, payload=None):
    """Make an eapi request. api_path like '/api/listen/together/heartbeat'."""
    cookie_str, csrf_fallback = _active_cookie_and_csrf()
    jar = _parse_cookie(cookie_str)
    csrf_val = jar.get('__csrf') or csrf_fallback or ''
    device = _device_cookies()
    now_ms = int(time.time() * 1000)
    header = {
        'osver': jar.get('osver', device['osver']), 'deviceId': _EAPI_DEVICE_ID,
        'os': jar.get('os', device['os']), 'appver': jar.get('appver', device['appver']),
        'versioncode': '140', 'mobilename': '', 'buildver': str(now_ms)[:10],
        'resolution': '1920x1080', '__csrf': csrf_val, 'channel': jar.get('channel', device['channel']),
        'requestId': f'{now_ms}_{secrets.randbelow(1000):04d}',
    }
    if jar.get('MUSIC_U'):
        header['MUSIC_U'] = jar['MUSIC_U']
    body = dict(payload or {}, header=header, e_r=False)
    url = 'https://interface.music.163.com/eapi/' + api_path[len('/api/'):]
    headers = {
        'Cookie': '; '.join(f'{urllib.parse.quote(k)}={urllib.parse.quote(str(v))}' for k, v in header.items()),
        'Content-Type': 'application/x-www-form-urlencoded',
        'User-Agent': _EAPI_UA,
    }
    try:
        data = urllib.parse.urlencode(eapi_encrypt(api_path, body)).encode()
        req = urllib.request.Request(url, data=data, headers=headers, method='POST')
        with _netease_urlopen(req, timeout=15) as resp:
            return _netease_result(json.loads(_read_bounded_bytes(resp)))
    except urllib.error.HTTPError as e:
        return _http_error_result(f'/eapi{api_path[4:]}', e)
    except Exception as e:
        logger.error("NetEase eapi error [%s]: %s", api_path, type(e).__name__)
        return {"code": -1, "error": f"{type(e).__name__}: upstream request failed"}

# Codes meaning "the gateway refused this route/format" (worth trying the other route),
# as opposed to business errors such as 502 "song already in playlist".
_ROUTE_FAILURES = {-1, 400, 403, 404, 405}

def _write_outcome_unknown(result):
    if not isinstance(result, dict):
        return False
    status = result.get('http_status')
    if result.get('code') in (-1, 408, 504) or (type(status) is int and 500 <= status < 600):
        return True
    legacy = result.get('legacy')
    return isinstance(legacy, dict) and _write_outcome_unknown(legacy)

def write_call(path, payload):
    """Write operation: encrypted weapi first, then the old plain /api/ route as fallback.

    On total failure returns {"code", "weapi", "legacy", "hint"} for the caller to report.
    """
    unknown_hint = "Write outcome unknown. Check NetEase before retrying."
    primary = _netease_result(netease_weapi(path, payload))
    if primary.get('code') == 200:
        return primary
    # A transport failure does not prove the write failed. Retrying through another
    # route could create the same playlist twice.
    if _write_outcome_unknown(primary):
        return dict(primary, hint=unknown_hint)
    if primary.get('code') not in _ROUTE_FAILURES:
        return _with_hint(primary)
    logger.warning(f"weapi {path} failed (code {primary.get('code')}), trying legacy route")
    csrf = get_csrf()
    legacy = _netease_result(netease_request(
        f'/api{path}?csrf_token={urllib.parse.quote(csrf, safe="")}', dict(payload, csrf_token=csrf)))
    if legacy.get('code') == 200:
        return legacy
    hint = unknown_hint if _write_outcome_unknown(legacy) else _hint(primary, legacy)
    return {"code": primary.get('code'), "weapi": primary, "legacy": legacy, "hint": hint}

def read_call(path, payload=None, legacy_get=None):
    """Read operation: weapi first; optionally fall back to a plain GET of the old route."""
    primary = _netease_result(netease_weapi(path, payload))
    if primary.get('code') == 200:
        return primary
    if legacy_get and primary.get('code') in _ROUTE_FAILURES:
        logger.warning(f"weapi {path} failed (code {primary.get('code')}), trying legacy route")
        legacy = _netease_result(netease_request(legacy_get, method='GET'))
        if legacy.get('code') == 200:
            return legacy
        return {"code": primary.get('code'), "weapi": primary, "legacy": legacy, "hint": _hint(primary, legacy)}
    return _with_hint(primary)

_UID_CACHE = {}
_UID_CACHE_LOCK = threading.Lock()

def _is_primary_account_context():
    """Return (is_primary, generation, configured_uid) atomically."""
    override = getattr(_COOKIE_OVERRIDE, 'value', None)
    pinned_gen = getattr(_COOKIE_OVERRIDE, 'generation', None)
    with _COOKIE_STATE_LOCK:
        if override is None:
            return True, _COOKIE_GENERATION, NETEASE_UID
        if pinned_gen is not None:
            is_primary = (pinned_gen == _COOKIE_GENERATION and override == NETEASE_COOKIE)
            return is_primary, (_COOKIE_GENERATION if is_primary else None), (NETEASE_UID if is_primary else "")
        if override and override == NETEASE_COOKIE:
            return True, _COOKIE_GENERATION, NETEASE_UID
        return False, None, ""

def get_uid():
    """Logged-in user id: NETEASE_UID if set, else looked up once and cached."""
    is_primary, generation, configured_uid = _is_primary_account_context()
    if not is_primary:
        return _lookup_uid()
    if configured_uid:
        return configured_uid
    with _UID_CACHE_LOCK:
        cached = _UID_CACHE.get('uid')
        if cached and cached[0] == generation:
            return cached[1]
    uid = _lookup_uid()
    if uid:
        with _COOKIE_STATE_LOCK:
            if generation == _COOKIE_GENERATION:
                with _UID_CACHE_LOCK:
                    _UID_CACHE['uid'] = (generation, uid)
                return uid
            current_uid = NETEASE_UID
        return current_uid or _lookup_uid()
    return uid

def _lookup_uid():
    attempts = (
        lambda: netease_weapi('/nuser/account/get', {}),
        lambda: netease_weapi('/w/nuser/account/get', {}),
        lambda: netease_request('/api/w/nuser/account/get', method='GET'),
    )
    for attempt in attempts:
        result = attempt()
        if result.get('code') == 200:
            uid = (_positive_int(_object(result.get('account')).get('id'))
                   or _positive_int(_object(result.get('profile')).get('userId')))
            if uid:
                return str(uid)
    return None

def _fmt_time(value):
    """Epoch seconds or milliseconds -> 'YYYY-MM-DD HH:MM UTC+8' ('?' if missing)."""
    try:
        ts = float(value)
        if ts <= 0:
            return '?'
        if ts > 1e11:
            ts /= 1000
        formatted = time.strftime('%Y-%m-%d %H:%M', time.gmtime(ts + TZ_OFFSET_HOURS * 3600))
    except (TypeError, ValueError, OverflowError, OSError):
        return '?'
    label = 'UTC' if TZ_OFFSET_HOURS == 0 else f'UTC{TZ_OFFSET_HOURS:+g}'
    return f'{formatted} {label}'

# --- Playback URLs / stream capability tokens ---
_STREAM_CACHE = {}
_STREAM_CACHE_LOCK = threading.Lock()
_STREAM_CACHE_TTL = 5 * 60

def _account_cache_generation():
    is_primary, generation, _ = _is_primary_account_context()
    return generation if is_primary else None

def _bounded_int(value, default, low, high):
    """Parse an optional numeric parameter and clamp it to [low, high]."""
    if value is None or value == '' or isinstance(value, bool):
        return default
    if isinstance(value, str):
        value = value.strip()
        if not value.isascii():
            return default
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return max(low, min(high, number))

def _positive_int(value):
    """Normalize an ID to a positive ASCII integer, or None if it is not one."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if 0 < value < 10 ** 20 else None
    if isinstance(value, str):
        text = value.strip()
        if len(text) > 20 or not (text.isascii() and text.isdigit()):
            return None
        number = int(text)
        return number if number > 0 else None
    return None

_positive_song_id = _positive_int

def _playback_base():
    """Absolute base for stream/player links; usable even without a public URL."""
    if PUBLIC_URL:
        return PUBLIC_URL
    host = HOST if HOST not in ("0.0.0.0", "::", "") else "127.0.0.1"
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    return f"http://{host}:{PORT}"

def resolve_song_url(song_id, level="standard"):
    """Resolve a temporary CDN URL for a song. Returns {url, br, size, type, ...} or {error}.

    NetEase rotates player URLs; cache them briefly so an <audio> element issuing
    several Range requests does not hit the API every time.
    """
    if level not in AUDIO_LEVELS:
        return {"error": f"level must be one of: {', '.join(AUDIO_LEVELS)}"}
    song_id = _positive_song_id(song_id)
    if song_id is None:
        return {"error": "song_id must be a positive integer"}
    cache_key = (song_id, level)
    now = time.time()
    generation = _account_cache_generation()
    if generation is not None:
        with _STREAM_CACHE_LOCK:
            cached = _STREAM_CACHE.get(cache_key)
            if (isinstance(cached, tuple) and len(cached) == 2
                    and cached[0] == generation and cached[1].get("expires", 0) > now):
                hit = dict(cached[1])
                hit["expires_in"] = max(1, int(hit["expires"] - now))
                return hit
    encoded_ids = urllib.parse.quote(json.dumps([song_id]))
    encode_type = "flac" if level in ("lossless", "hires") else "mp3"
    attempts = (
        lambda: netease_request(
            f'/api/song/enhance/player/url/v1?ids={encoded_ids}&level={level}&encodeType={encode_type}',
            method='GET'),
        lambda: netease_weapi('/song/enhance/player/url/v1',
                              {'ids': json.dumps([song_id]), 'level': level,
                               'encodeType': encode_type}),
        lambda: netease_request(
            f'/api/song/enhance/player/url?ids={encoded_ids}&br=320000', method='GET'),
    )
    detail = None
    for attempt in attempts:
        result = attempt()
        if not isinstance(result, dict):
            continue
        data = _record_list(result.get('data'))
        first = data[0] if data else {}
        if result.get('code') == 200 and first.get('url'):
            source_url = str(first['url'])
            if not _valid_media_url(source_url):
                detail = first or result
                continue
            url = source_url
            if PUBLIC_URL.startswith('https://') and source_url.startswith('http://'):
                url = 'https://' + source_url[len('http://'):]
            out = {
                "song_id": song_id,
                "url": url,
                "br": first.get('br'),
                "size": first.get('size'),
                "type": first.get('type'),
                "level": first.get('level') or level,
                "expires": now + _STREAM_CACHE_TTL,
                "expires_in": _STREAM_CACHE_TTL,
            }
            if url != source_url:
                # The server-side proxy should keep using the CDN's original
                # scheme; the HTTPS rewrite is only for direct client playback.
                out["source_url"] = source_url
            trial = first.get('freeTrialInfo')
            if trial:
                out["free_trial"] = True
                out["trial_info"] = trial
            if generation is not None:
                with _COOKIE_STATE_LOCK:
                    if generation == _COOKIE_GENERATION:
                        with _STREAM_CACHE_LOCK:
                            _STREAM_CACHE[cache_key] = (generation, out)
                            if len(_STREAM_CACHE) > 512:
                                _STREAM_CACHE.pop(next(iter(_STREAM_CACHE)))
            return dict(out)
        detail = first or result
    reason = "No playable URL returned"
    if isinstance(detail, dict):
        code = detail.get('code')
        if code in (-110, 403):
            reason = "This song is not playable for this account (VIP, copyright, or login required)"
        elif detail.get('freeTrialInfo'):
            reason = "Only a free-trial clip is available for this account"
    return {"error": reason, "detail": detail}

def stream_url_for(song_id, level="standard", ttl=3600):
    """A signed, short-lived URL for the Range-capable /stream proxy."""
    song_id = _positive_song_id(song_id)
    if song_id is None:
        return None, "song_id must be a positive integer"
    try:
        token = STREAM_SIGNER.sign(song_id, level, ttl)
    except ValueError as exc:
        return None, str(exc)
    path = f'/stream/{song_id}?token={urllib.parse.quote(token)}'
    return _playback_base() + path, None

def player_url_for(song_id, level="standard", title="", artist="", ttl=3600):
    song_id = _positive_song_id(song_id)
    if song_id is None:
        return None, "song_id must be a positive integer"
    try:
        token = STREAM_SIGNER.sign(song_id, level, ttl)
    except ValueError as exc:
        return None, str(exc)
    query = urllib.parse.urlencode({
        "song_id": str(song_id),
        "token": token,
        "title": title or "",
        "artist": artist or "",
    })
    return _playback_base() + "/player?" + query, None

def playback_payload(song_id, level="standard", title="", artist=""):
    """URLs and metadata for one song; used by play_music and get_song_url."""
    resolved = resolve_song_url(song_id, level)
    if resolved.get("error"):
        # Use the top-level `error` key so call_tool marks the MCP result isError.
        return {"error": resolved["error"], "detail": resolved.get("detail")}
    stream_url, stream_error = stream_url_for(song_id, level)
    player_url, player_error = player_url_for(song_id, level, title, artist)
    out = {
        "url": resolved["url"],
        "stream_url": stream_url,
        "player_url": player_url,
        "level": resolved.get("level", level),
        "br": resolved.get("br"),
        "size": resolved.get("size"),
        "type": resolved.get("type"),
        "expires_in": resolved.get("expires_in"),
    }
    if resolved.get("free_trial"):
        out["free_trial"] = True
        if resolved.get("trial_info") is not None:
            out["trial_info"] = resolved["trial_info"]
    if stream_error:
        out["stream_error"] = stream_error
    if player_error:
        out["player_error"] = player_error
    return out

# --- Tool Implementations ---

def _object(value):
    return value if isinstance(value, dict) else {}

def _record_list(value, *, id_key=None):
    """Keep usable rows and distinguish invalid responses from an empty list."""
    if not isinstance(value, list):
        return None
    records = [item for item in value if isinstance(item, dict)
               and (id_key is None or _positive_int(item.get(id_key)) is not None)]
    return records if records or not value else None

def _artist_names(artists):
    """Join artist names safely even when NetEase returns null entries or null names."""
    return ', '.join(str(artist.get('name') or '?') for artist in _artist_relation_artists(artists))

def _search_results(query, limit, search_type, field, count_field, *, offset=0, id_key='id'):
    params = urllib.parse.urlencode({'s': query, 'type': search_type, 'limit': limit, 'offset': offset})
    result = netease_request(f'/api/search/get?{params}', method='GET')
    if result.get('code') != 200:
        return None, None, {"error": "Search failed", "detail": result}
    payload = _object(result.get('result'))
    total = payload.get(count_field)
    raw_items = payload.get(field)
    entries = _record_list(raw_items, id_key=id_key)
    if entries is None and raw_items is None and type(total) is int and total == 0:
        entries = []
    if entries is None:
        return None, None, {"error": "Invalid search response from NetEase"}
    return entries[:limit], total if type(total) is int and total >= 0 else len(entries), None

def search_song(params):
    """Search songs by keyword."""
    raw_query = params.get('query')
    query = raw_query.strip() if isinstance(raw_query, str) else ''
    if not query:
        return {"error": "query required"}
    if len(query) > 200:
        return {"error": "query must be 200 characters or fewer"}
    limit = _bounded_int(params.get('limit'), 5, 1, 10)
    songs, _, error = _search_results(query, limit, 1, 'songs', 'songCount')
    if error:
        return error
    output = []
    for i, s in enumerate(songs, 1):
        artists = _artist_names(s.get('artists'))
        output.append(f"{i}. {s.get('name') or '?'} - {artists} (ID:{s.get('id')})")
    return {"results": output}

def play_music(params):
    """Search a song and return a playable URL plus a browser-player link."""
    raw_query = params.get('query')
    query = raw_query.strip() if isinstance(raw_query, str) else ''
    if not query:
        return {"error": "query required"}
    if len(query) > 200:
        return {"error": "query must be 200 characters or fewer"}
    songs, _, error = _search_results(query, 1, 1, 'songs', 'songCount')
    if error:
        return error
    if not songs:
        return {"error": "No songs found"}
    s = songs[0]
    artists = _artist_names(s.get('artists'))
    out = {
        "title": s.get('name') or '?',
        "artist": artists,
        "id": s.get('id'),
        "link": f"https://music.163.com/#/song?id={s.get('id')}",
    }
    out.update(playback_payload(s.get('id'), title=s.get('name') or '', artist=artists))
    return out

def get_play_history(params):
    """Get play history (weekly or all-time)."""
    all_time = str(params.get('all_time', 'false')).lower() == 'true'
    limit = _bounded_int(params.get('limit'), 30, 1, 500)
    uid = get_uid()
    if not uid:
        return {"error": "Cannot determine user ID (MUSIC_U missing or expired?)"}
    # This endpoint needs the uid and is served over weapi only (a plain GET answers 400);
    # it has no limit parameter, so `limit` is applied locally.
    result = netease_weapi('/v1/play/record', {'uid': uid, 'type': 0 if all_time else 1})
    if result.get('code') != 200:
        return {"error": "Failed to get play history", "detail": _with_hint(result)}
    records = _play_records(result, all_time)
    if records is None:
        return {"error": "Invalid play history response from NetEase"}
    output = []
    for i, r in enumerate(records[:limit], 1):
        song = r['song']
        artists = _artist_names(song.get('ar'))
        # playCount is the real number of plays; score is NetEase's 0-100 ranking weight
        output.append(f"{i}. {song.get('name') or '?'} - {artists} (plays: {r.get('playCount', 0)}, ID:{song.get('id')})")
    return {"history": output}

def _play_records(result, all_time):
    if _object(result).get('code') != 200:
        return None
    raw_records = result.get('allData' if all_time else 'weekData')
    if not isinstance(raw_records, list):
        return None
    records = [record for record in raw_records
               if _positive_int(_object(_object(record).get('song')).get('id')) is not None]
    return records if records or not raw_records else None

def get_listening_profile(params):
    """Summarise listening taste from the play-history rankings."""
    uid = get_uid()
    if not uid:
        return {"error": "Cannot determine user ID (MUSIC_U missing or expired?)"}
    top_n = _bounded_int(params.get('top'), 10, 1, 30)
    profile = {}
    for label, all_time in (('this_week', False), ('all_time', True)):
        result = netease_weapi('/v1/play/record', {'uid': uid, 'type': 0 if all_time else 1})
        if result.get('code') != 200:
            profile[label] = {"error": "Failed to get play history", "detail": _with_hint(result)}
            continue
        records = _play_records(result, all_time)
        profile[label] = ({"error": "Invalid play history response from NetEase"}
                          if records is None else summarise_play_records(records, top_n))
    return profile

def summarise_play_records(records, top_n=10):
    """Aggregate play-history records into top artists, albums and songs."""
    artists, albums = Counter(), Counter()
    songs = []
    total = 0
    for r in records:
        song = r['song']
        plays = _bounded_int(r.get('playCount'), 0, 0, 10 ** 9)
        total += plays
        for artist in _artist_relation_artists(song.get('ar')):
            name = artist.get('name')
            if isinstance(name, str) and name:
                artists[name] += plays
        album = _object(song.get('al')).get('name')
        if isinstance(album, str) and album:
            albums[album] += plays
        names = _artist_names(song.get('ar'))
        songs.append((plays, f"{song.get('name') or '?'} - {names}"))
    songs.sort(key=lambda item: -item[0])
    return {
        "songs_counted": len(records), "total_plays": total,
        "top_artists": [f"{name} ({n} plays)" for name, n in artists.most_common(top_n)],
        "top_albums": [f"{name} ({n} plays)" for name, n in albums.most_common(top_n)],
        "top_songs": [f"{title} ({n} plays)" for n, title in songs[:top_n]],
    }

def _recent_plays(limit):
    # `limit` must be in the (encrypted) request body; in the URL the server ignores it
    # and returns its default page, so the result is also trimmed locally.
    return read_call('/play-record/song/list', {'limit': limit},
                     legacy_get=f'/api/play-record/song/list?limit={limit}')

def _recent_records(result):
    if _object(result).get('code') != 200:
        return None
    raw_records = _object(result.get('data')).get('list')
    if not isinstance(raw_records, list):
        return None
    records = []
    for record in raw_records:
        if isinstance(record, dict):
            song = _object(record.get('data', record))
            if _positive_int(song.get('id')) is not None:
                records.append((record, song))
    return records if records or not raw_records else None

def get_recent_plays(params):
    """Get actual recent play events with timestamps."""
    limit = _bounded_int(params.get('limit'), 100, 1, 300)
    result = _recent_plays(limit)
    if result.get('code') != 200:
        return {"error": "Failed to get recent plays", "detail": result}
    records = _recent_records(result)
    if records is None:
        return {"error": "Invalid recent plays response from NetEase"}
    records = records[:limit]
    output = []
    without_time = 0
    for i, (r, song) in enumerate(records, 1):
        artists = _artist_names(song.get('ar'))
        play_time = event_timestamp(r)
        if play_time is None:
            without_time += 1
        output.append(f"{i}. {song.get('name', '?')} - {artists} (ID:{song.get('id')}) [{_fmt_time(play_time)}]")
    out = {"recent_plays": output}
    if records and without_time == len(records):
        # None of the known timestamp fields exist: report the real field names so it can be fixed
        out["debug_record_keys"] = sorted(records[0][0].keys())
    return out

def _listening_entry(song, song_id, timestamp, seconds=None):
    album = _object(song.get("al") or song.get("album")).get("name")
    return {"song_id": song_id, "at": timestamp, "seconds": seconds,
            "name": song.get("name") or f"Song {song_id}",
            "artists": tuple(dict.fromkeys(_song_artist_names(song))),
            "album": album if isinstance(album, str) else None}

def get_listening_report(params):
    """Compare calendar periods using timestamped NetEase rows and measured host starts."""
    period = params.get("period", "month")
    source = params.get("source", "both")
    if period not in ("month", "year"):
        return {"error": "period must be month or year"}
    if source not in ("both", "netease_recent", "mcp_host"):
        return {"error": "source must be both, netease_recent or mcp_host"}
    try:
        previous, current, end = period_bounds(period, params.get("date"), TZ_OFFSET_HOURS)
    except (ValueError, OSError) as error:
        return {"error": str(error)}
    start_ts, current_ts, end_ts = previous.timestamp(), current.timestamp(), end.timestamp()
    top = _bounded_int(params.get("top"), 10, 1, 30)
    generation = _account_cache_generation()
    sources = {}
    if source in ("both", "netease_recent"):
        records = _recent_records(_recent_plays(300))
        if records is None:
            sources["netease_recent"] = {"error": "NetEase recent plays are unavailable."}
        else:
            timed = [_listening_entry(song, _positive_int(song["id"]), timestamp)
                     for record, song in records[:300] if (timestamp := event_timestamp(record)) is not None]
            sources["netease_recent"] = {"entries": timed, "coverage": {
                "observations_fetched": min(len(records), 300), "timestamps_missing": min(len(records), 300) - len(timed),
                "oldest": min((entry["at"] for entry in timed), default=None),
                "newest": max((entry["at"] for entry in timed), default=None), "complete_period": False,
                "unit": "rows returned by the NetEase recent-play snapshot",
            }}
    if source in ("both", "mcp_host"):
        uid = _verified_playback_uid()
        if uid is None:
            sources["mcp_host"] = {"error": "An active NetEase account is required for host playback history."}
        else:
            try:
                rows, oldest, newest, limited = MUSIC_STATE.recent_plays(uid, start_ts, end_ts)
            except (OSError, sqlite3.Error):
                sources["mcp_host"] = {"error": "Host playback history is unavailable."}
            else:
                unique = list(dict.fromkeys(int(row["song_id"]) for row in rows))[:500]
                details = {int(song["id"]): song for song in _song_details(unique)}
                sources["mcp_host"] = {
                    "entries": [_listening_entry(details.get(int(row["song_id"]), {}), int(row["song_id"]),
                                                 row["started_at"], row["seconds"]) for row in rows],
                    "coverage": {"oldest": oldest, "newest": newest, "query_limit_reached": limited,
                                 "complete_period": False, "unit": "host playback starts",
                                 "starts_attributed_to": "period of start"},
                }
    song_frequency = Counter(entry["song_id"] for result in sources.values()
                             for entry in result.get("entries", []) if start_ts <= entry["at"] < end_ts)
    metadata = MUSIC_METADATA.get_many(_CORE_REF, [song_id for song_id, _ in song_frequency.most_common(8)])
    for name, result in sources.items():
        if "error" in result:
            continue
        entries = result.pop("entries")
        for field in ("oldest", "newest"):
            value = result["coverage"][field]
            result["coverage"][field] = _fmt_time(value) if value else None
        now_events = [entry for entry in entries if current_ts <= entry["at"] < end_ts]
        previous_events = [entry for entry in entries if start_ts <= entry["at"] < current_ts]
        summary, artists = summarize(now_events, current.tzinfo, metadata, top, measured=name == "mcp_host")
        earlier, prior_artists = summarize(previous_events, current.tzinfo, metadata, top,
                                            measured=name == "mcp_host")
        result.update(current=summary, previous=earlier, artist_share_change=artist_change(
            artists, prior_artists, len(now_events), len(previous_events), top))
    if _account_cache_generation() != generation:
        return {"error": "NetEase credentials changed during the listening report. Try again."}
    report = {"period": period, "start": current.isoformat(), "end_exclusive": end.isoformat(),
              "previous_start": previous.isoformat(), "sources": sources, "style_lookup_limit": 8}
    if all("error" in result for result in sources.values()):
        report["error"] = "None of the requested listening sources are available."
    return report

def _daily_songs(result):
    if _object(result).get('code') != 200:
        return None
    raw_songs = _object(result.get('data')).get('dailySongs', result.get('recommend'))
    return _record_list(raw_songs, id_key='id')

def daily_recommend(params):
    """Get daily personalized recommendations."""
    result = netease_request('/api/v3/discovery/recommend/songs', method='GET')
    if not result or result.get('code') != 200:
        return {"error": "Failed to get recommendations", "detail": result}
    songs = _daily_songs(result)
    if songs is None:
        return {"error": "Invalid daily recommendations response from NetEase"}
    output = []
    for i, s in enumerate(songs, 1):
        artists = _artist_names(s.get('ar'))
        output.append(f"{i}. {s.get('name') or '?'} - {artists} (ID:{s.get('id')})")
    return {"recommendations": output}

def list_my_playlists(params):
    """List all playlists of the logged-in user."""
    uid = get_uid()
    if not uid:
        return {"error": "Cannot determine user ID"}
    result = netease_request(
        f'/api/user/playlist?uid={urllib.parse.quote(str(uid), safe="")}&limit=1000&offset=0',
        method='GET')
    if not result or result.get('code') != 200:
        return {"error": "Failed to get playlists"}
    playlists = _record_list(result.get('playlist'), id_key='id')
    if playlists is None:
        return {"error": "Invalid playlist list returned by NetEase"}
    output = []
    for p in playlists:
        owner = "mine" if str(_object(p.get('creator')).get('userId')) == str(uid) else "collected"
        raw_privacy = p.get('privacy')
        vis = " [private]" if raw_privacy in (10, '10') else (" [public]" if raw_privacy in (0, '0') else "")
        description = p.get('description')
        suffix = f" | {description[:30]}" if isinstance(description, str) and description else ""
        output.append(f"ID:{p['id']} | {p.get('name') or '?'} | {p.get('trackCount', 0)} songs ({owner}){vis}{suffix}")
    return {"playlists": output}

def _parse_song_id_list(value, *, max_items=500):
    """Parse a comma-separated song ID list, returning None if any item is invalid or exceeds max_items."""
    if value in (None, '') or isinstance(value, (bool, list, dict)):
        return None
    raw_parts = str(value).split(',', max_items + 2)
    parts = [part.strip() for part in raw_parts if part.strip()]
    if not parts or len(parts) > max_items:
        return None
    ids = [_positive_int(part) for part in parts]
    if any(song_id is None for song_id in ids):
        return None
    return ids

def _id_array(value, limit=100):
    if not isinstance(value, list) or len(value) > limit:
        return None
    ids = [_positive_int(item) for item in value]
    return None if None in ids else ids

def _playlist_details(playlist_id):
    result = netease_request(f'/api/v6/playlist/detail?id={playlist_id}', method='GET')
    if not isinstance(result, dict) or result.get('code') != 200:
        return None, {"error": "Failed to get playlist detail", "detail": result}
    playlist = result.get('playlist')
    if not isinstance(playlist, dict) or ('id' in playlist and _positive_int(playlist['id']) != playlist_id):
        return None, {"error": "Invalid playlist detail returned by NetEase"}
    return playlist, None

def _extract_playlist_snapshot_ids(playlist):
    count = playlist.get('trackCount')
    tracks = playlist.get('trackIds', playlist.get('tracks'))
    if type(count) is not int or count < 0 or not isinstance(tracks, list) or len(tracks) != count:
        return None, {"error": "NetEase did not return a complete playlist track list"}
    ids = [_positive_int(track.get('id')) if isinstance(track, dict) else None for track in tracks]
    if None in ids:
        return None, {"error": "NetEase returned an invalid playlist track ID"}
    return ids, None

def _playlist_snapshot(playlist_id):
    """Read and validate the entire ordered track list before a playlist edit."""
    playlist, error = _playlist_details(playlist_id)
    if error:
        return None, error
    return _extract_playlist_snapshot_ids(playlist)

def _verify_playlist_owner(playlist):
    owner_id = _positive_int(playlist.get('userId'))
    creator_id = _positive_int(_object(playlist.get('creator')).get('userId'))
    uid = _positive_int(get_uid())
    owners = {owner for owner in (owner_id, creator_id) if owner is not None}
    if uid is None or owners != {uid}:
        return {"error": "Could not verify that this playlist belongs to the active NetEase account"}
    return None

def _owned_playlist(playlist_id):
    playlist, error = _playlist_details(playlist_id)
    if error:
        return None, error
    owner_error = _verify_playlist_owner(playlist)
    if owner_error:
        return None, owner_error
    return playlist, None

def _owned_playlist_snapshot(playlist_id):
    """Verify ownership and read track snapshot in a single /api/v6/playlist/detail call."""
    playlist, error = _owned_playlist(playlist_id)
    if error:
        return None, error
    return _extract_playlist_snapshot_ids(playlist)

_PLAYLIST_LOCKS = tuple(threading.Lock() for _ in range(64))

def _playlist_lock(playlist_id):
    return _PLAYLIST_LOCKS[playlist_id % len(_PLAYLIST_LOCKS)]

def _write_playlist_tracks(playlist_id, ids, operation, *, previous_ids=None, expected_generation=None):
    """Serialize submissions for the same playlist and reject a stale track list."""
    payload = {'pid': str(playlist_id), 'trackIds': json.dumps(ids), 'op': operation, 'imme': 'true'}
    with _playlist_lock(playlist_id), _pinned_netease_cookie() as generation:
        if previous_ids is not None:
            if generation != expected_generation:
                return {"error": "NetEase credentials changed before the edit. Read the playlist again."}
            latest_ids, error = _playlist_snapshot(playlist_id)
            if error:
                return error
            if latest_ids != previous_ids:
                return {"error": "Playlist tracks changed before the edit. Read the playlist again."}
            if generation is not None and _cookie_state()[2] != generation:
                return {"error": "NetEase credentials changed before the edit. Read the playlist again."}
        res = write_call('/playlist/manipulate/tracks', payload)
        if _object(res).get('code') == 200:
            _invalidate_owned_library_cache()
        return res

def _fetch_song_details(ids, *, strict=False, timeout=None):
    options = {"timeout": timeout} if timeout is not None else {}
    result = netease_request('/api/v3/song/detail', data={'c': json.dumps([{"id": song_id} for song_id in ids])},
                             **options)
    if result.get('code') != 200:
        return None, {"error": "Failed to get song details", "detail": result}
    raw_songs = result.get('songs')
    songs = _record_list(raw_songs, id_key='id')
    if songs is None or (strict and len(songs) != len(raw_songs)):
        return None, {"error": "Invalid song details returned by NetEase"}
    return songs, None

def _song_details(ids, *, strict=False):
    """Fetch songs in order. For writes, abort on any failed or malformed batch."""
    by_id = {}
    for start in range(0, len(ids), 500):
        songs, error = _fetch_song_details(ids[start:start + 500], strict=strict)
        if error:
            if strict:
                return None
            break
        by_id.update((_positive_int(song['id']), song) for song in songs)
    return [by_id[i] for i in ids if i in by_id]

def get_playlist_songs(params):
    """Get the songs in a playlist (up to `limit`, default 1000, optional `offset`)."""
    raw_pid = params.get('playlist_id')
    if raw_pid in (None, ''):
        return {"error": "playlist_id required"}
    pid = _positive_int(raw_pid)
    if pid is None:
        return {"error": "playlist_id must be a positive integer"}
    offset = _bounded_int(params.get('offset'), 0, 0, 100000)
    limit = _bounded_int(params.get('limit'), 1000, 1, 5000)
    playlist, error = _playlist_details(pid)
    if error:
        return error
    track_ids = _record_list(playlist.get('trackIds'), id_key='id')
    tracks = _record_list(playlist.get('tracks'), id_key='id')
    if track_ids is None and tracks is None:
        return {"error": "Invalid playlist tracks returned by NetEase"}
    ids = [_positive_int(track['id']) for track in (track_ids if track_ids is not None else tracks)]
    page = ids[offset:offset + limit]
    by_id = {_positive_int(track['id']): track for track in tracks or []}
    missing = [song_id for song_id in page if song_id not in by_id]
    if missing:
        by_id.update((_positive_int(song['id']), song) for song in _song_details(missing))
    output = []
    for idx, song_id in enumerate(page, offset + 1):
        track = by_id.get(song_id)
        if track is not None:
            artists = _artist_names(track.get('ar'))
            output.append(f"{idx}. {track.get('name') or '?'} - {artists} (ID:{song_id})")
    count = playlist.get('trackCount')
    total = max(len(ids), count) if type(count) is int else len(ids)
    out = {"name": playlist.get('name'), "total": total, "songs": output}
    if offset > 0:
        out["offset"] = offset
    if offset > 0 and output:
        out["note"] = f"Showing {offset + 1}-{offset + len(output)} of {total} songs"
    elif total > len(output):
        out["note"] = f"Showing {len(output)} of {total} songs"
    return out

def get_private_radar(params):
    """Private Radar: NetEase's personalised playlist (fixed playlist id by default)."""
    limit = _bounded_int(params.get('limit'), 100, 1, 5000)
    raw_radar_id = params.get('playlist_id')
    if raw_radar_id in (None, ''):
        raw_radar_id = PRIVATE_RADAR_ID
    radar_id = _positive_int(raw_radar_id)
    if radar_id is None:
        return {"error": "private radar playlist id must be a positive integer"}
    out = get_playlist_songs({'playlist_id': str(radar_id), 'limit': limit})
    if 'error' not in out:
        out = dict(out, source="private_radar", playlist_id=str(radar_id))
        out["name"] = out.get("name") or "私人雷达"
    return out

def create_playlist(params):
    """Create a new playlist."""
    raw_name = params.get('name', 'New Playlist')
    name = raw_name.strip() if isinstance(raw_name, str) else ''
    if not name:
        return {"error": "name must be a non-empty string"}
    if len(name) > 100:
        return {"error": "name must be 100 characters or fewer"}
    raw_privacy = params.get('privacy', 0)
    if isinstance(raw_privacy, bool):
        return {"error": "privacy must be 0 (public) or 10 (private)"}
    try:
        privacy = 0 if raw_privacy in (None, '') else int(raw_privacy)
    except (TypeError, ValueError, OverflowError):
        return {"error": "privacy must be 0 (public) or 10 (private)"}
    if privacy not in (0, 10):
        return {"error": "privacy must be 0 (public) or 10 (private)"}
    raw_desc = params.get('description', '')
    if raw_desc is not None and not isinstance(raw_desc, str):
        return {"error": "description must be a string"}
    desc = '' if raw_desc is None else raw_desc
    if len(desc) > 1000:
        return {"error": "description must be 1000 characters or fewer"}
    with _pinned_netease_cookie():
        result = write_call('/playlist/create', {'name': name, 'privacy': str(privacy), 'type': 'NORMAL'})
        if result.get('code') != 200:
            return {"error": "Failed to create playlist", "detail": result}
        _invalidate_owned_library_cache()
        playlist = result.get('playlist')
        raw_pid = result.get('id') or (playlist.get('id') if isinstance(playlist, dict) else None)
        pid = _positive_int(raw_pid)
        if pid is None:
            return {"error": "NetEase did not return the new playlist ID. Check your playlists before retrying."}
        desc_status = ""
        if desc:
            with _playlist_lock(pid):
                desc_result = write_call('/playlist/desc/update', {'id': str(pid), 'desc': desc})
            if desc_result.get('code') == 200:
                desc_status = " | Description: set"
            else:
                desc_status = f" | Description: failed (code {desc_result.get('code')})"
    return {"playlist_id": pid, "name": name, "status": f"created{desc_status}"}

def add_to_playlist(params):
    """Add songs to a playlist."""
    raw_pid = params.get('playlist_id')
    song_ids = params.get('song_ids', '')
    if raw_pid in (None, '') or song_ids in (None, ''):
        return {"error": "playlist_id and song_ids required"}
    pid = _positive_int(raw_pid)
    if pid is None:
        return {"error": "playlist_id must be a positive integer"}
    ids = _parse_song_id_list(song_ids, max_items=500)
    if ids is None:
        return {"error": "song_ids must be comma-separated positive integers"}
    result = _write_playlist_tracks(pid, ids, 'add')
    if result.get('code') != 200:
        return {"error": "Failed to add songs", "detail": result}
    return {"status": f"Added {len(ids)} song(s) to playlist {pid}"}

def remove_from_playlist(params):
    """Remove songs from a playlist."""
    raw_pid = params.get('playlist_id')
    song_ids = params.get('song_ids', '')
    if raw_pid in (None, '') or song_ids in (None, ''):
        return {"error": "playlist_id and song_ids required"}
    pid = _positive_int(raw_pid)
    if pid is None:
        return {"error": "playlist_id must be a positive integer"}
    ids = _parse_song_id_list(song_ids, max_items=500)
    if ids is None:
        return {"error": "song_ids must be comma-separated positive integers"}
    result = _write_playlist_tracks(pid, ids, 'del')
    if result.get('code') != 200:
        return {"error": "Failed to remove songs", "detail": result}
    return {"status": f"Removed {len(ids)} song(s) from playlist {pid}"}

def like_song(params):
    """Like or unlike a song."""
    raw_song_id = params.get('song_id')
    raw_like = params.get('like')
    if raw_like is None:
        like = True
    elif isinstance(raw_like, bool):
        like = raw_like
    elif isinstance(raw_like, str) and raw_like.strip().lower() in ('true', 'false'):
        like = raw_like.strip().lower() == 'true'
    else:
        return {"error": "like must be a boolean"}
    if raw_song_id in (None, ''):
        return {"error": "song_id required"}
    song_id = _positive_int(raw_song_id)
    if song_id is None:
        return {"error": "song_id must be a positive integer"}
    with _pinned_netease_cookie():
        csrf = urllib.parse.quote(get_csrf(), safe="")
        result = netease_request(
            f'/api/song/like?trackId={song_id}&like={str(like).lower()}&csrf_token={csrf}',
            method='GET',
        )
        if isinstance(result, dict) and result.get('code') in _ROUTE_FAILURES:
            weapi_res = netease_weapi('/song/like', {'trackId': str(song_id), 'like': like})
            if _object(weapi_res).get('code') == 200:
                result = weapi_res
        if not result or result.get('code') != 200:
            return {"error": "Failed to like/unlike song", "detail": result}
        _invalidate_owned_library_cache()
    action = "Liked" if like else "Unliked"
    if like:
        _record_implicit_action(_CORE_REF, "like", [song_id])
    return {"status": f"{action} song {song_id}"}

def update_playlist_description(params):
    """Update a playlist's description."""
    pid = _positive_int(params.get('playlist_id'))
    raw_desc = params.get('description', '')
    if raw_desc is not None and not isinstance(raw_desc, str):
        return {"error": "description must be a string"}
    desc = '' if raw_desc is None else raw_desc
    if len(desc) > 1000:
        return {"error": "description must be 1000 characters or fewer"}
    if not pid:
        return {"error": "playlist_id must be a positive integer"}
    with _playlist_lock(pid), _pinned_netease_cookie():
        result = write_call('/playlist/desc/update', {'id': str(pid), 'desc': desc})
    if result.get('code') != 200:
        return {"error": "Failed to update description", "detail": result}
    return {"status": f"Updated description for playlist {pid}"}

def check_reorder(current_ids, new_ids):
    """A reorder must contain exactly the playlist's songs, once each; otherwise refuse,
    because NetEase writes whatever list it gets and would drop or add songs."""
    new_counts = Counter(new_ids)
    duplicates = sorted(song_id for song_id, count in new_counts.items() if count > 1)
    if duplicates:
        return {"error": "song_ids contains duplicates", "duplicates": duplicates}
    current_set = set(current_ids)
    if len(current_set) != len(current_ids):
        return {"error": "Playlist contains duplicate songs. Run dedupe_playlist first."}
    missing = [song_id for song_id in current_ids if song_id not in new_counts]
    extra = [song_id for song_id in new_ids if song_id not in current_set]
    if missing or extra:
        return {"error": "song_ids must list every song in the playlist exactly once",
                "missing": missing[:50], "not_in_playlist": extra[:50],
                "expected_count": len(current_ids), "given_count": len(new_ids)}
    return None

def reorder_playlist_tracks(params):
    """Reorder all tracks in a playlist."""
    raw_pid = params.get('playlist_id')
    song_ids = params.get('song_ids', '')
    if raw_pid in (None, '') or not song_ids:
        return {"error": "playlist_id and song_ids required"}
    pid = _positive_int(raw_pid)
    if pid is None:
        return {"error": "playlist_id must be a positive integer"}
    ids = _parse_song_id_list(song_ids, max_items=10000)
    if ids is None:
        return {"error": "song_ids must be comma-separated positive integers"}
    generation = _account_cache_generation()
    current_ids, error = _playlist_snapshot(pid)
    if error:
        return error
    problem = check_reorder(current_ids, ids)
    if problem:
        return problem
    if current_ids == ids:
        return {"status": "Playlist is already in the requested order."}
    result = _write_playlist_tracks(pid, ids, 'update', previous_ids=current_ids, expected_generation=generation)
    if result.get('code') != 200:
        return {"error": "Failed to reorder", "detail": result}
    return {"status": f"Reordered {len(ids)} tracks in playlist {pid}"}

def rename_playlist(params):
    """Rename a playlist."""
    pid = _positive_int(params.get('playlist_id'))
    raw_name = params.get('name')
    name = raw_name.strip() if isinstance(raw_name, str) else ''
    if pid is None:
        return {"error": "playlist_id must be a positive integer"}
    if not name:
        return {"error": "name must be a non-empty string"}
    if len(name) > 100:
        return {"error": "name is longer than 100 characters"}
    with _playlist_lock(pid), _pinned_netease_cookie():
        result = write_call('/playlist/update/name', {'id': str(pid), 'name': name})
    if result.get('code') != 200:
        return {"error": "Failed to rename playlist", "detail": result}
    return {"playlist_id": pid, "name": name, "status": "renamed"}

def update_playlist_cover(params):
    """Upload an image and set it as the cover of a playlist owned by this account."""
    pid = _positive_int(params.get("playlist_id"))
    if pid is None:
        return {"error": "playlist_id must be a positive integer"}
    encoded, url = params.get("image_base64"), params.get("image_url")
    if (encoded is None) == (url is None):
        return {"error": "Provide exactly one of image_base64 or image_url."}
    with _playlist_lock(pid), _pinned_netease_cookie() as generation:
        _, error = _owned_playlist(pid)
        if error:
            return error
        try:
            image, extension, content_type = read_image(_CORE_REF, encoded, url)
            if generation is not None and _cookie_state()[2] != generation:
                return {"error": "NetEase credentials changed before uploading the image. Try again."}
            cover_id = upload_image(_CORE_REF, image, extension, content_type)
        except CoverError as failure:
            return {"error": str(failure)}
        if generation is not None and _cookie_state()[2] != generation:
            return {"error": "NetEase credentials changed after upload. The playlist cover was not changed.",
                    "cover_image_id": cover_id}
        result = write_call('/playlist/cover/update', {"id": str(pid), "coverImgId": str(cover_id)})
    if result.get("code") != 200:
        return {"error": "Image uploaded, but NetEase did not confirm the cover update.",
                "playlist_id": pid, "cover_image_id": cover_id, "detail": result}
    return {"playlist_id": pid, "cover_image_id": cover_id, "status": "updated"}

def delete_playlist(params):
    """Preview or delete a playlist owned by the logged-in account."""
    pid = _positive_int(params.get('playlist_id'))
    if pid is None:
        return {"error": "playlist_id must be a positive integer"}
    confirmed = params.get('confirm', False)
    if not isinstance(confirmed, bool):
        return {"error": "confirm must be a boolean"}
    with _playlist_lock(pid), _pinned_netease_cookie() as generation:
        playlist, error = _owned_playlist(pid)
        if error:
            if "belongs to the active NetEase account" in error.get("error", ""):
                return {
                    "error": error["error"] + ". Only playlists you created can be deleted; "
                             "to remove a collected playlist, call subscribe_playlist(subscribe=False).",
                }
            return error
        if playlist.get('specialType') == 5:
            return {"error": "The built-in Liked Songs playlist cannot be deleted."}
        name = playlist.get('name')
        if not isinstance(name, str) or not name.strip():
            return {"error": "NetEase did not return the playlist name"}
        if not confirmed:
            return {"status": "confirmation_required", "playlist_id": pid, "name": name}
        if generation is not None and _cookie_state()[2] != generation:
            return {"error": "NetEase credentials changed before deletion. Preview the playlist again."}
        payload = {'ids': json.dumps([pid])}
        result = write_call('/playlist/remove', payload)
        if result.get('code') != 200 and not _write_outcome_unknown(result):
            eapi_result = _netease_result(netease_eapi('/api/playlist/remove', payload))
            if eapi_result.get('code') == 200:
                result = eapi_result
            else:
                result = {"code": result.get('code'), "weapi": result, "eapi": eapi_result}
    if result.get('code') != 200:
        return {"error": "Failed to delete playlist", "detail": result}
    _invalidate_owned_library_cache()
    return {"playlist_id": pid, "status": "deleted"}

def update_playlist_privacy(params):
    """Switch an owned playlist between public (0) and private (10)."""
    pid = _positive_int(params.get('playlist_id'))
    if pid is None:
        return {"error": "playlist_id must be a positive integer"}
    raw_privacy = params.get('privacy')
    raw_public = params.get('public')
    if raw_privacy is not None and raw_public is not None:
        return {"error": "Provide either privacy (0/10 or 'public'/'private') or public (boolean), not both."}
    if raw_public is not None:
        if not isinstance(raw_public, bool):
            return {"error": "public must be a boolean"}
        target_privacy = 0 if raw_public else 10
    elif raw_privacy is not None:
        if isinstance(raw_privacy, bool):
            return {"error": "privacy must be 0 (public), 10 (private), 'public', or 'private'"}
        if isinstance(raw_privacy, str) and raw_privacy.strip().casefold() in ("public", "private"):
            target_privacy = 0 if raw_privacy.strip().casefold() == "public" else 10
        else:
            try:
                target_privacy = int(raw_privacy)
            except (TypeError, ValueError, OverflowError):
                return {"error": "privacy must be 0 (public), 10 (private), 'public', or 'private'"}
            if target_privacy not in (0, 10):
                return {"error": "privacy must be 0 (public) or 10 (private)"}
    else:
        return {"error": "Provide privacy (0=public, 10=private) or public (true/false)."}

    visibility = "public" if target_privacy == 0 else "private"
    with _playlist_lock(pid), _pinned_netease_cookie() as generation:
        playlist, error = _owned_playlist(pid)
        if error:
            return error
        if playlist.get('specialType') == 5:
            return {"error": "Privacy of the built-in Liked Songs playlist cannot be changed here."}
        name = playlist.get('name') or '?'
        current_privacy = playlist.get('privacy')
        if current_privacy in (target_privacy, str(target_privacy)):
            return {"playlist_id": pid, "name": name, "privacy": target_privacy,
                    "visibility": visibility, "status": "unchanged"}
        if generation is not None and _cookie_state()[2] != generation:
            return {"error": "NetEase credentials changed before updating privacy. Try again."}
        eapi_result = _netease_result(
            netease_eapi('/api/playlist/update/privacy', {'id': str(pid), 'privacy': target_privacy})
        )
        result = eapi_result
        if result.get('code') != 200 and not _write_outcome_unknown(result):
            fallback = write_call('/playlist/update/privacy', {'id': str(pid), 'privacy': str(target_privacy)})
            if fallback.get('code') == 200:
                result = fallback
            else:
                result = {"code": result.get('code'), "eapi": eapi_result, "weapi": fallback}
    if result.get('code') != 200:
        hint = (
            " Note: NetEase Cloud Music supports switching private playlists to public (privacy=0), "
            "but its backend may restrict converting an existing public playlist back to private (privacy=10). "
            "If NetEase rejects privacy=10, create a new private playlist with create_playlist(privacy=10) "
            "and copy tracks with merge_playlists."
            if target_privacy == 10 else ""
        )
        return {"error": "Failed to update playlist privacy." + hint, "playlist_id": pid, "detail": result}
    return {"playlist_id": pid, "name": name, "privacy": target_privacy,
            "visibility": visibility, "status": "updated"}

def dedupe_playlist(params):
    """Remove repeated song IDs from a playlist while preserving first occurrences."""
    pid = _positive_int(params.get('playlist_id'))
    if pid is None:
        return {"error": "playlist_id must be a positive integer"}
    generation = _account_cache_generation()
    current_ids, error = _playlist_snapshot(pid)
    if error:
        return error
    seen, unique_ids, duplicates = set(), [], []
    for song_id in current_ids:
        if song_id in seen:
            duplicates.append(song_id)
            continue
        seen.add(song_id)
        unique_ids.append(song_id)
    if not duplicates:
        return {"playlist_id": pid, "removed": 0, "status": "already deduplicated"}
    result = _write_playlist_tracks(pid, unique_ids, 'update', previous_ids=current_ids, expected_generation=generation)
    if result.get('code') != 200:
        return {"error": "Failed to deduplicate playlist", "detail": result}
    return {
        "playlist_id": pid,
        "removed": len(duplicates),
        "duplicates": sorted(set(duplicates)),
        "remaining": len(unique_ids),
        "status": "deduplicated",
    }

def move_playlist_tracks(params):
    """Move selected tracks before/after one anchor, or to the end."""
    pid = _positive_int(params.get('playlist_id'))
    if pid is None:
        return {"error": "playlist_id must be a positive integer"}
    moving_ids = _parse_song_id_list(params.get('song_ids'), max_items=10000)
    if moving_ids is None:
        return {"error": "song_ids must be comma-separated positive integers"}
    if len(set(moving_ids)) != len(moving_ids):
        return {"error": "song_ids contains duplicates"}
    raw_before = params.get('before_song_id')
    raw_after = params.get('after_song_id')
    before = _positive_int(raw_before) if raw_before not in (None, '') else None
    after = _positive_int(raw_after) if raw_after not in (None, '') else None
    if raw_before not in (None, '') and before is None:
        return {"error": "before_song_id must be a positive integer"}
    if raw_after not in (None, '') and after is None:
        return {"error": "after_song_id must be a positive integer"}
    if before and after:
        return {"error": "provide only one of before_song_id or after_song_id"}
    generation = _account_cache_generation()
    current_ids, error = _playlist_snapshot(pid)
    if error:
        return error
    current_set = set(current_ids)
    if len(current_set) != len(current_ids):
        return {"error": "playlist contains duplicate songs; run dedupe_playlist first"}
    missing = [song_id for song_id in moving_ids if song_id not in current_set]
    if missing:
        return {"error": "song_ids must all belong to the playlist", "missing": missing}
    anchor = before or after
    if anchor and anchor not in current_set:
        return {"error": "anchor song must belong to the playlist", "anchor": anchor}
    moving_set = set(moving_ids)
    if anchor in moving_set:
        return {"error": "anchor song cannot also be moved"}
    remaining = [song_id for song_id in current_ids if song_id not in moving_set]
    if before:
        position = remaining.index(before)
        new_ids = remaining[:position] + moving_ids + remaining[position:]
        position_label = f"before {before}"
    elif after:
        position = remaining.index(after) + 1
        new_ids = remaining[:position] + moving_ids + remaining[position:]
        position_label = f"after {after}"
    else:
        new_ids = remaining + moving_ids
        position_label = "at the end"
    if new_ids == current_ids:
        return {"playlist_id": pid, "moved": len(moving_ids), "status": "already in that position"}
    result = _write_playlist_tracks(pid, new_ids, 'update', previous_ids=current_ids, expected_generation=generation)
    if result.get('code') != 200:
        return {"error": "Failed to move tracks", "detail": result}
    return {"playlist_id": pid, "moved": len(moving_ids), "position": position_label, "status": "moved"}

def sort_playlist_tracks(params):
    """Sort a playlist by title, artist, album or release year."""
    pid = _positive_int(params.get('playlist_id'))
    if pid is None:
        return {"error": "playlist_id must be a positive integer"}
    sort_by = params.get('by', 'artist')
    sort_by = sort_by.strip().lower() if isinstance(sort_by, str) else ''
    if sort_by not in ('title', 'artist', 'album', 'year'):
        return {"error": "by must be one of: title, artist, album, year"}
    descending = str(params.get('descending', 'false')).lower() == 'true'
    generation = _account_cache_generation()
    current_ids, error = _playlist_snapshot(pid)
    if error:
        return error
    if len(set(current_ids)) != len(current_ids):
        return {"error": "Playlist contains duplicate songs. Run dedupe_playlist first."}
    if not current_ids:
        return {"playlist_id": pid, "songs": 0, "status": "playlist is empty"}
    details = _song_details(current_ids, strict=True)
    if details is None:
        return {"error": "Failed to load song metadata for sorting"}
    by_id = {_positive_int(song['id']): _song_summary(song) for song in details}
    if not by_id:
        return {"error": "Failed to load song metadata for sorting"}

    if sort_by == 'title':
        key = lambda song_id: str(by_id[song_id]['name']).casefold()
    elif sort_by == 'artist':
        key = lambda song_id: by_id[song_id]['artists'].casefold()
    elif sort_by == 'album':
        key = lambda song_id: (
            str(by_id[song_id]['album']).casefold(),
            _positive_int(by_id[song_id]['track_number']) or 0,
            str(by_id[song_id]['name']).casefold(),
        )
    else:
        key = lambda song_id: by_id[song_id]['year'] or ''

    known_ids = [song_id for song_id in current_ids if song_id in by_id]
    missing_ids = [song_id for song_id in current_ids if song_id not in by_id]
    known_ids.sort(key=key, reverse=descending)
    new_ids = known_ids + missing_ids
    if new_ids == current_ids:
        return {"playlist_id": pid, "status": "already sorted", "by": sort_by,
                "descending": descending, "missing_details": len(missing_ids)}
    result = _write_playlist_tracks(pid, new_ids, 'update', previous_ids=current_ids, expected_generation=generation)
    if result.get('code') != 200:
        return {"error": "Failed to sort playlist", "detail": result}
    return {"playlist_id": pid, "status": "sorted", "by": sort_by,
            "descending": descending, "songs": len(new_ids), "missing_details": len(missing_ids)}

def merge_playlists(params):
    """Append songs from one or more playlists into a target playlist, without duplicates."""
    target_id = _positive_int(params.get('target_playlist_id'))
    if target_id is None:
        return {"error": "target_playlist_id must be a positive integer"}
    source_ids = _parse_song_id_list(params.get('source_playlist_ids'), max_items=50)
    if source_ids is None:
        return {"error": "source_playlist_ids must be comma-separated positive integers"}
    if len(source_ids) > 20:
        return {"error": "at most 20 source playlists can be merged at once"}
    generation = _account_cache_generation()
    target_ids, error = _playlist_snapshot(target_id)
    if error:
        return error
    known = set(target_ids)
    added, skipped = [], 0
    loaded_sources = []
    for source_id in source_ids:
        source_tracks, source_error = _playlist_snapshot(source_id)
        if source_error:
            return {"error": f"Failed to read source playlist {source_id}", "detail": source_error}
        loaded_sources.append(source_id)
        for song_id in source_tracks:
            if song_id in known:
                skipped += 1
                continue
            known.add(song_id)
            added.append(song_id)
    if not added:
        return {"target_playlist_id": target_id, "sources": loaded_sources,
                "added": 0, "skipped_duplicates": skipped, "status": "no new songs"}
    expected_ids = list(target_ids)
    for start in range(0, len(added), 500):
        chunk = added[start:start + 500]
        result = _write_playlist_tracks(target_id, chunk, 'add',
                                        previous_ids=expected_ids if start == 0 else None,
                                        expected_generation=generation)
        if result.get('code') != 200:
            return {"error": "Failed to merge playlists", "detail": result, "added_before_error": start}
        expected_ids.extend(chunk)
    return {"target_playlist_id": target_id, "sources": loaded_sources,
            "added": len(added), "skipped_duplicates": skipped,
            "total": len(target_ids) + len(added), "status": "merged"}

def get_song_lyrics(params):
    """Get lyrics for a song."""
    raw_song_id = params.get('song_id')
    if raw_song_id in (None, ''):
        return {"error": "song_id required"}
    song_id = _positive_int(raw_song_id)
    if song_id is None:
        return {"error": "song_id must be a positive integer"}
    result = netease_request(f'/api/song/lyric?id={song_id}&lv=1&tv=1', method='GET')
    if not result or result.get('code') != 200:
        return {"error": "Failed to get lyrics", "detail": result}
    lrc_block = result.get('lrc') if isinstance(result.get('lrc'), dict) else {}
    tlyric_block = result.get('tlyric') if isinstance(result.get('tlyric'), dict) else {}
    lrc = lrc_block.get('lyric') or ''
    tlyric = tlyric_block.get('lyric') or ''
    return {"lyrics": lrc, "translation": tlyric if tlyric else None, "song_id": song_id}

_LYRIC_CACHE = {}
_LYRIC_CACHE_LOCK = threading.Lock()

def _timed_lyrics(song_id):
    generation = _account_cache_generation()
    now = time.monotonic()
    with _LYRIC_CACHE_LOCK:
        cache = _LYRIC_CACHE.get(song_id)
        if cache and generation is not None and cache[0] == generation and cache[1] > now:
            return cache[2]
    result = netease_request('/api/song/lyric/v1', {
        'id': song_id, 'cp': 'false', 'lv': 0, 'tv': 0, 'rv': 0, 'kv': 0, 'yv': 0, 'ytv': 0, 'yrv': 0,
    })
    if _object(result).get('code') == 200:
        values = [_object(result.get(field)).get("lyric") for field in ("lrc", "tlyric", "yrc", "ytlrc")]
    else:
        fallback = get_song_lyrics({"song_id": song_id})
        if "error" in fallback:
            return fallback
        values = [fallback["lyrics"], fallback["translation"], None, None]
    lines, precision = timed_lines(*values)
    if _account_cache_generation() != generation:
        return {"error": "NetEase credentials changed while loading lyrics. Try again."}
    out = {"song_id": song_id, "timing": precision if lines else None, "lines": lines}
    if generation is not None:
        with _LYRIC_CACHE_LOCK:
            _LYRIC_CACHE[song_id] = (generation, now + 300, out)
            if len(_LYRIC_CACHE) > 128:
                _LYRIC_CACHE.pop(next(iter(_LYRIC_CACHE)))
    return out

def get_timed_lyrics(params):
    """Read paged timestamped lyrics and translations in the same timeline."""
    song_id = _positive_int(params.get("song_id"))
    if song_id is None:
        return {"error": "song_id must be a positive integer"}
    offset = _bounded_int(params.get("offset"), 0, 0, 10000)
    limit = _bounded_int(params.get("limit"), 30, 1, 100)
    words = params.get("include_words", True)
    if type(words) is not bool:
        return {"error": "include_words must be a boolean"}
    result = _timed_lyrics(song_id)
    if "error" in result:
        return result
    total = len(result["lines"])
    lines = result["lines"][offset:offset + limit]
    if not words:
        lines = [{key: value for key, value in line.items() if key != "words"} for line in lines]
    return dict(result, lines=lines, offset=offset, total=total,
                next_offset=offset + limit if offset + limit < total else None)

def get_current_lyrics(params):
    """Locate the current lyric cue from the selected player's observed playhead."""
    first_state = _targeted_player_action(params, "state")
    if "error" in first_state:
        return first_state
    track = first_state.get("track")
    if not track or first_state["status"] not in ("paused", "playing"):
        return {"error": "The selected player is not reporting an active song."}
    song_id = track.get("song_id")
    if not song_id:
        return {"error": "The selected player's song could not be matched to a unique NetEase song ID."}
    resolved_target = (first_state.get("target") or params.get("target")
                       or ("mcp_host" if first_state.get("backend") == "mpv" else "macos"))
    result = _timed_lyrics(song_id)
    if "error" in result:
        return result
    state = _targeted_player_action({"target": resolved_target}, "state")
    if "error" in state:
        return state
    if _object(state.get("track")).get("song_id") != song_id or state["status"] not in ("paused", "playing"):
        return {"error": "Playback changed while loading lyrics. Read the current lyrics again."}
    position = state.get("position_seconds")
    if type(position) not in (int, float) or not math.isfinite(position):
        return {"error": "The player has not reported its playhead yet."}
    position_ms = int(position * 1000)
    before = _bounded_int(params.get("before"), 1, 0, 5)
    after = _bounded_int(params.get("after"), 3, 0, 5)
    current, word, context = lines_at(result["lines"], position_ms, before, after)
    response = {"song_id": song_id, "target": resolved_target,
                "status": state["status"], "position_ms": position_ms,
                "timing": result["timing"], "current_line": current, "current_word": word, "lines": context}
    if first_state.get("fallback_from"):
        response["fallback_from"] = first_state["fallback_from"]
        if first_state.get("fallback_reason"):
            response["fallback_reason"] = first_state["fallback_reason"]
    return response

def search_lyrics(params):
    """Search the NetEase lyric index by keyword or phrase."""
    raw_query = params.get("query")
    if not isinstance(raw_query, str) or not raw_query.strip() or len(raw_query) > 100:
        return {"error": "query must be a non-empty lyric phrase of up to 100 characters"}
    query = raw_query.strip()
    limit = _bounded_int(params.get("limit"), 10, 1, 30)
    offset = _bounded_int(params.get("offset"), 0, 0, 1000)
    songs, total, error = _search_results(query, limit, 1006, "songs", "songCount", offset=offset)
    if error:
        return error
    matches = []
    for song in songs:
        text = _object(song.get("lyrics")).get("txt")
        snippet = text.strip()[:200] if isinstance(text, str) and text.strip() else None
        matches.append(dict(_song_summary(song), matched_lyric=snippet))
    return {"query": query, "offset": offset, "total": total, "songs": matches,
            "more": offset + len(matches) < total and bool(matches)}

def find_lyrics_by_theme(params):
    """Rank tracks returned for a theme and the caller's related lyric keywords."""
    raw_theme = params.get("theme")
    keywords = params.get("keywords", [])
    raw_seed = params.get("seed_song_id")
    seed = _positive_int(raw_seed)
    if not isinstance(raw_theme, str) or not raw_theme.strip() or len(raw_theme) > 100:
        return {"error": "theme must be a non-empty string of up to 100 characters"}
    if (not isinstance(keywords, list) or len(keywords) > 4 or
            any(not isinstance(keyword, str) or not keyword.strip() or len(keyword) > 100 for keyword in keywords)):
        return {"error": "keywords must be an array of up to four lyric phrases, each at most 100 characters"}
    if raw_seed is not None and seed is None:
        return {"error": "seed_song_id must be a positive integer"}
    limit = _bounded_int(params.get("limit"), 10, 1, 25)
    theme = raw_theme.strip()
    queries = list(dict.fromkeys([theme, *(word.strip() for word in keywords)]))
    by_id, unavailable = {}, []
    for query in queries:
        result = search_lyrics({"query": query, "limit": limit})
        if "error" in result:
            unavailable.append(query)
            continue
        for rank, song in enumerate(result["songs"]):
            song_id = _positive_int(song["id"])
            if song_id == seed:
                continue
            match = by_id.setdefault(song_id, dict(song, id=song_id, matches=[], score=0))
            if any(entry["query"] == query for entry in match["matches"]):
                continue
            match["matches"].append({"query": query, "lyric": song["matched_lyric"]})
            match["score"] += 1 / (rank + 1)
    if len(unavailable) == len(queries):
        return {"error": "Lyric search is unavailable.", "unavailable_queries": unavailable}
    songs = sorted(by_id.values(), key=lambda item: (-len(item["matches"]), -item["score"], item["id"]))
    for song in songs:
        song.pop("score")
    return {"theme": theme, "songs": songs[:limit], "unavailable_queries": unavailable}

def get_song_url(params):
    """Resolve a playable CDN URL, signed stream proxy URL, and player page URL."""
    raw_song_id = params.get('song_id')
    if raw_song_id in (None, ''):
        return {"error": "song_id required"}
    song_id = _positive_song_id(raw_song_id)
    if song_id is None:
        return {"error": "song_id must be a positive integer"}
    raw_level = params.get('level')
    level = 'standard' if raw_level is None else str(raw_level)
    if level not in AUDIO_LEVELS:
        return {"error": f"level must be one of: {', '.join(AUDIO_LEVELS)}"}
    raw_title = params.get('title')
    raw_artist = params.get('artist')
    title = ('' if raw_title is None else str(raw_title))[:200]
    artist = ('' if raw_artist is None else str(raw_artist))[:200]
    out = {"song_id": song_id}
    out.update(playback_payload(song_id, level, title, artist))
    if out.get('error'):
        out["link"] = f"https://music.163.com/#/song?id={out['song_id']}"
    return out

def get_song_details(params):
    """Get detailed info for one or more songs (max 50)."""
    song_ids = params.get('song_ids', '')
    if not song_ids or isinstance(song_ids, (bool, list, dict)):
        return {"error": "song_ids required (comma-separated)"}
    raw_ids = [s.strip() for s in str(song_ids).split(',', 52) if s.strip()]
    if len(raw_ids) > 50:
        return {"error": "song_ids accepts at most 50 comma-separated positive integers"}
    ids = [_positive_int(i) for i in raw_ids]
    if not ids or any(i is None for i in ids):
        return {"error": "song_ids must be comma-separated positive integers"}
    songs, error = _fetch_song_details(ids)
    if error:
        return error
    output = []
    for s in songs:
        artists = _artist_names(s.get('ar'))
        track = playback_track(s)
        duration_ms = _bounded_int(s.get('dt'), 0, 0, 2 ** 63 - 1)
        duration_str = f"{duration_ms // 60000}:{(duration_ms % 60000) // 1000:02d}"
        year = _year_from_millis(s.get('publishTime')) or '?'
        output.append({"id": s.get('id'), "name": s.get('name') or '?', "artists": artists,
                       "album": track.get("album", "?"), "album_id": track.get("album_id"),
                       "cover_url": track.get("cover_url"), "duration": duration_str, "year": year})
    return {"songs": output}

def get_artist_hot_songs(params):
    """Get an artist's top/hot songs."""
    raw_artist_id = params.get('artist_id')
    if raw_artist_id in (None, ''):
        return {"error": "artist_id required"}
    artist_id = _positive_int(raw_artist_id)
    if artist_id is None:
        return {"error": "artist_id must be a positive integer"}
    result = netease_request(f'/api/artist/top/song?id={artist_id}&limit=20', method='GET')
    if not result or result.get('code') != 200:
        # Fallback to older API
        result = netease_request(f'/api/v1/artist/{artist_id}', method='GET')
        if not result or result.get('code') != 200:
            return {"error": "Failed to get artist songs", "detail": result}
        raw_songs = result.get('hotSongs')
    else:
        raw_songs = result.get('songs')
    songs = _record_list(raw_songs, id_key='id')
    if songs is None:
        return {"error": "Invalid artist songs returned by NetEase"}
    output = []
    for s in songs[:20]:
        artists = _artist_names(s.get('ar') or s.get('artists'))
        output.append(f"{len(output) + 1}. {s.get('name') or '?'} - {artists} (ID:{s.get('id')})")
    first_artists = (songs[0].get('ar') or songs[0].get('artists') or [{}]) if songs else [{}]
    if not isinstance(first_artists, list):
        first_artists = [{}]
    artist_name = (first_artists[0].get('name') if first_artists and isinstance(first_artists[0], dict) else None) or '?'
    return {"artist": artist_name, "hot_songs": output}

def _year_from_millis(value):
    """Return a four-digit year for an epoch-millisecond timestamp, or None."""
    try:
        timestamp = float(value)
        if timestamp == 0 or isinstance(value, bool):
            return None
        return time.strftime('%Y', time.gmtime(timestamp / 1000))
    except (TypeError, ValueError, OverflowError, OSError):
        return None

def _artist_summary(artist):
    """Normalize the artist shapes returned by search/detail/similar endpoints."""
    if not isinstance(artist, dict):
        return {}
    aliases = artist.get('alias') or artist.get('aliases') or []
    if not isinstance(aliases, list):
        aliases = [aliases]
    return {
        "id": artist.get('id'),
        "name": artist.get('name') or '?',
        "aliases": [str(alias) for alias in aliases if alias],
        "album_count": artist.get('albumSize'),
        "song_count": artist.get('musicSize'),
        "avatar_url": artist.get('picUrl') or artist.get('img1v1Url'),
    }

def _artist_relation_artists(value):
    if isinstance(value, list):
        return [artist for artist in value if isinstance(artist, dict)]
    if isinstance(value, dict):
        return [value]
    return []

def _artist_block(result):
    """Extract the artist object from either the modern or legacy detail response."""
    if not isinstance(result, dict):
        return {}
    data = result.get('data')
    if isinstance(data, dict) and isinstance(data.get('artist'), dict):
        return data['artist']
    if isinstance(result.get('artist'), dict):
        return result['artist']
    return {}

def _album_block(result):
    """Extract the album object from either album response shape."""
    if not isinstance(result, dict):
        return {}
    data = result.get('data')
    if isinstance(data, dict) and isinstance(data.get('album'), dict):
        return data['album']
    if isinstance(result.get('album'), dict):
        return result['album']
    return {}

def _album_summary(album):
    if not isinstance(album, dict):
        return {}
    artists = _artist_relation_artists(album.get('artists'))
    if not artists:
        artists = _artist_relation_artists(album.get('artist'))
    return {
        "id": album.get('id'),
        "name": album.get('name') or '?',
        "artists": _artist_names(artists) or '?',
        "track_count": album.get('size'),
        "publish_year": _year_from_millis(album.get('publishTime')),
        "company": album.get('company'),
        "cover_url": album.get('picUrl'),
    }

def _song_summary(song, fallback_album=None):
    if not isinstance(song, dict):
        return {}
    album = song.get('al') or song.get('album') or fallback_album or {}
    if not isinstance(album, dict):
        album = {}
    duration_ms = song.get('dt') or song.get('duration') or 0
    try:
        duration_ms = int(duration_ms)
    except (TypeError, ValueError, OverflowError):
        duration_ms = 0
    return {
        "id": song.get('id'),
        "name": song.get('name') or '?',
        "artists": _artist_names(song.get('ar') or song.get('artists')) or '?',
        "album": album.get('name') or '?',
        "duration": f"{duration_ms // 60000}:{(duration_ms % 60000) // 1000:02d}" if duration_ms > 0 else None,
        "year": _year_from_millis(song.get('publishTime') or album.get('publishTime')),
        "track_number": song.get('no'),
    }

def search_artist(params):
    """Search NetEase artists by keyword."""
    raw_query = params.get('query')
    query = raw_query.strip() if isinstance(raw_query, str) else ''
    if not query:
        return {"error": "query required"}
    if len(query) > 200:
        return {"error": "query must be 200 characters or fewer"}
    limit = _bounded_int(params.get('limit'), 5, 1, 20)
    artists, total, error = _search_results(query, limit, 100, 'artists', 'artistCount')
    if error:
        return error
    return {
        "total": total,
        "artists": [_artist_summary(artist) for artist in artists],
    }

def get_artist_details(params):
    """Get a NetEase artist profile."""
    raw_artist_id = params.get('artist_id')
    if raw_artist_id in (None, ''):
        return {"error": "artist_id required"}
    artist_id = _positive_int(raw_artist_id)
    if artist_id is None:
        return {"error": "artist_id must be a positive integer"}
    attempts = (
        lambda: netease_request(f'/api/artist/head/info/get?id={artist_id}', method='GET'),
        lambda: netease_weapi('/artist/head/info/get', {'id': str(artist_id)}),
        lambda: netease_request(f'/api/v1/artist/{artist_id}', method='GET'),
    )
    for attempt in attempts:
        result = attempt()
        artist = _artist_block(result)
        if _object(result).get('code') == 200 and artist:
            return dict(_artist_summary(artist),
                        description=artist.get('briefDesc') or artist.get('description'),
                        followed=artist.get('followed'))
    return {"error": "Failed to get artist details", "detail": result}

def get_artist_albums(params):
    """List an artist's albums with paging."""
    raw_artist_id = params.get('artist_id')
    if raw_artist_id in (None, ''):
        return {"error": "artist_id required"}
    artist_id = _positive_int(raw_artist_id)
    if artist_id is None:
        return {"error": "artist_id must be a positive integer"}
    offset = _bounded_int(params.get('offset'), 0, 0, 10000)
    limit = _bounded_int(params.get('limit'), 30, 1, 100)
    result = netease_request(
        f'/api/artist/albums/{artist_id}?limit={limit}&offset={offset}', method='GET')
    if not result or result.get('code') != 200:
        result = netease_weapi(f'/artist/albums/{artist_id}', {'limit': limit, 'offset': offset})
    if not result or result.get('code') != 200:
        return {"error": "Failed to get artist albums", "detail": result}
    data = _object(result.get('data'))
    albums = None
    for raw_albums in (result.get('hotAlbums'), result.get('albums'), data.get('hotAlbums'), data.get('albums')):
        albums = _record_list(raw_albums, id_key='id')
        if albums is not None:
            break
    if albums is None:
        return {"error": "Invalid artist albums returned by NetEase"}
    return {
        "artist_id": artist_id,
        "offset": offset,
        "limit": limit,
        "more": bool(result.get('more', data.get('more', False))),
        "albums": [_album_summary(album) for album in albums[:limit]],
    }

def _album_tracks(result):
    songs = _record_list(result.get('songs'), id_key='id')
    if songs is None:
        songs = _record_list(_object(result.get('data')).get('songs'), id_key='id')
    return songs

def _get_album_response(album_id, *, require_songs=False):
    attempts = (
        lambda: netease_request(f'/api/v1/album/{album_id}', method='GET'),
        lambda: netease_request(f'/api/album/{album_id}', method='GET'),
        lambda: netease_weapi(f'/v1/album/{album_id}', {'id': str(album_id)}),
    )
    for attempt in attempts:
        result = attempt()
        if _object(result).get('code') != 200 or not _album_block(result):
            continue
        if not require_songs or _album_tracks(result) is not None:
            break
    return _object(result)

def get_album_details(params):
    """Get album metadata."""
    raw_album_id = params.get('album_id')
    if raw_album_id in (None, ''):
        return {"error": "album_id required"}
    album_id = _positive_int(raw_album_id)
    if album_id is None:
        return {"error": "album_id must be a positive integer"}
    result = _get_album_response(album_id)
    album = _album_block(result)
    if result.get('code') != 200 or not album:
        return {"error": "Failed to get album details", "detail": result}
    data = _album_summary(album)
    data.update({
        "description": album.get('description'),
        "publish_date": _fmt_time(album.get('publishTime')),
    })
    data["album_id"] = album_id
    return data

def get_album_songs(params):
    """List songs on an album."""
    raw_album_id = params.get('album_id')
    if raw_album_id in (None, ''):
        return {"error": "album_id required"}
    album_id = _positive_int(raw_album_id)
    if album_id is None:
        return {"error": "album_id must be a positive integer"}
    limit = _bounded_int(params.get('limit'), 100, 1, 500)
    result = _get_album_response(album_id, require_songs=True)
    album = _album_block(result)
    songs = _album_tracks(result)
    if result.get('code') != 200 or not album or songs is None:
        return {"error": "Failed to get album songs", "detail": result}
    out = {
        "album_id": album_id,
        "album": album.get('name') or '?',
        "total": len(songs),
        "songs": [_song_summary(song, album) for song in songs[:limit]],
    }
    if len(songs) > limit:
        out["note"] = f"Showing {limit} of {len(songs)} songs"
    return out

def get_artist_similar(params):
    """Get artists similar to a given artist."""
    raw_artist_id = params.get('artist_id')
    if raw_artist_id in (None, ''):
        return {"error": "artist_id required"}
    artist_id = _positive_int(raw_artist_id)
    if artist_id is None:
        return {"error": "artist_id must be a positive integer"}
    result = netease_request(f'/api/discovery/simiArtist?artistid={artist_id}', method='GET')
    if not result or result.get('code') != 200:
        result = netease_weapi('/discovery/simiArtist', {'artistid': str(artist_id)})
    if not result or result.get('code') != 200:
        message = ("Similar artists require an active NetEase login." if _object(result).get('code') == 301
                   else "Failed to get similar artists")
        return {"error": message, "detail": result}
    artists = _record_list(result.get('artists'), id_key='id')
    if artists is None:
        artists = _record_list(_object(result.get('data')).get('artists'), id_key='id')
    if artists is None:
        return {"error": "Invalid similar artists returned by NetEase"}
    return {
        "artist_id": artist_id,
        "similar": [_artist_summary(artist) for artist in artists],
    }

def get_personal_fm(params):
    """Get personal FM recommendations."""
    result = read_call('/v1/radio/get', {}, legacy_get='/api/v1/radio/get')
    if result.get('code') != 200:
        return {"error": "Failed to get personal FM", "detail": result}
    songs = _record_list(result.get('data'), id_key='id')
    if songs is None:
        return {"error": "Invalid personal FM response from NetEase"}
    output, seen = [], set()
    for s in songs:
        song_id = _positive_int(s['id'])
        if song_id in seen:
            continue
        seen.add(song_id)
        artists = _artist_names(s.get('artists') or s.get('ar'))
        album = _object(s.get('album') or s.get('al')).get('name') or '?'
        output.append(f"{len(output) + 1}. {s.get('name') or '?'} - {artists} | Album: {album} (ID:{song_id})")
    return {"personal_fm": output}

def _liked_songs_result(uid):
    return netease_request(f'/api/song/like/get?{urllib.parse.urlencode({"uid": uid})}', method='GET')

def _liked_ids(result):
    if _object(result).get('code') != 200 or not isinstance(result.get('ids'), list):
        return None
    ids = [song_id for value in result['ids'] if (song_id := _positive_int(value)) is not None]
    return ids if ids or not result['ids'] else None

def get_liked_songs(params):
    """Get the red-heart (liked) songs, optionally with track details."""
    uid = get_uid()
    if not uid:
        return {"error": "Cannot determine user ID"}
    result = _liked_songs_result(uid)
    if not result or result.get('code') != 200:
        return {"error": "Failed to get liked songs", "detail": result}
    ids = _liked_ids(result)
    if ids is None:
        return {"error": "Invalid liked-song IDs returned by NetEase"}
    offset = _bounded_int(params.get('offset'), 0, 0, 10 ** 6)
    limit = _bounded_int(params.get('limit'), 100, 1, 500)
    details = str(params.get('details', 'true')).lower() != 'false'
    page = ids[offset:offset + limit]
    out = {
        "count": len(ids),
        "offset": offset,
        "limit": limit,
        "song_ids": page,
    }
    if details and page:
        songs = _song_details(page)
        by_id = {_positive_int(song['id']): song for song in songs}
        lines = []
        for i, song_id in enumerate(page, offset + 1):
            s = by_id.get(song_id)
            if not s:
                lines.append(f"{i}. (details unavailable, ID:{song_id})")
                continue
            artists = _artist_names(s.get('ar'))
            album = _object(s.get('al')).get('name') or '?'
            lines.append(f"{i}. {s.get('name') or '?'} - {artists} | Album: {album} (ID:{song_id})")
        out["songs"] = lines
    if offset + len(page) < len(ids):
        out["note"] = f"Showing {offset + 1}-{offset + len(page)} of {len(ids)} liked songs"
    return out

def account_status(params):
    """Is the cookie still logged in, and as whom."""
    jar = _parse_cookie(current_cookie())
    out = {"has_MUSIC_U": 'MUSIC_U' in jar, "has_csrf": bool(get_csrf())}
    result = netease_weapi('/nuser/account/get', {})
    if result.get('code') != 200:
        return dict(out, logged_in=False, error="Account check failed", detail=_with_hint(result))
    account, profile = _object(result.get('account')), _object(result.get('profile'))
    if not account.get('id') or not profile:
        return dict(out, logged_in=False,
                    hint="Not logged in or session expired: refresh MUSIC_U / __csrf in NETEASE_COOKIE")
    return dict(out, logged_in=True, uid=account.get('id'), nickname=profile.get('nickname'),
                vip_type=account.get('vipType'))

def _fmt_comment(c):
    user = _object(c.get('user')).get('nickname', '?')
    return {"user": user, "content": c.get('content', ''), "likes": c.get('likedCount', 0),
            "time": _fmt_time(c.get('time'))}

def get_song_comments(params):
    """Hot (or latest) comments of a song."""
    raw_song_id = params.get('song_id')
    if raw_song_id in (None, ''):
        return {"error": "song_id required"}
    song_id = _positive_int(raw_song_id)
    if song_id is None:
        return {"error": "song_id must be a positive integer"}
    limit = _bounded_int(params.get('limit'), 10, 1, 50)
    hot = str(params.get('hot', 'true')).lower() != 'false'
    kind = 'hotcomments' if hot else 'comments'
    result = netease_request(f'/api/v1/resource/{kind}/R_SO_4_{song_id}?limit={limit}&offset=0', method='GET')
    if result.get('code') != 200:
        return {"error": "Failed to get comments", "detail": _with_hint(result)}
    comments = _record_list(result.get('hotComments') if hot else result.get('comments'))
    if comments is None:
        return {"error": "Invalid song comments returned by NetEase"}
    return {"song_id": song_id, "total": result.get('total'),
            "comments": [_fmt_comment(c) for c in comments[:limit]]}

def _similar_songs(song_id):
    result = netease_request(f'/api/v1/discovery/simiSong?songid={song_id}&limit=10&offset=0', method='GET')
    if _object(result).get('code') != 200:
        return None, {"error": "Failed to get similar songs", "detail": _with_hint(result)}
    songs = _record_list(result.get('songs'), id_key='id')
    if songs is None:
        return None, {"error": "Invalid similar songs returned by NetEase"}
    return songs[:10], None

def get_similar_songs(params):
    """Songs NetEase considers similar to the given one."""
    raw_song_id = params.get('song_id')
    if raw_song_id in (None, ''):
        return {"error": "song_id required"}
    song_id = _positive_int(raw_song_id)
    if song_id is None:
        return {"error": "song_id must be a positive integer"}
    songs, error = _similar_songs(song_id)
    if error:
        return error
    output = []
    for i, s in enumerate(songs, 1):
        artists = _artist_names(s.get('artists') or s.get('ar'))
        output.append(f"{i}. {s.get('name') or '?'} - {artists} (ID:{s.get('id')})")
    return {"similar": output}

def _rank_play_records(records):
    """Return (artist counts, songs by id, play counts) from play-history records."""
    artists = Counter()
    songs_by_id, play_counts = {}, {}
    for record in records:
        song = record['song']
        song_id = _positive_int(song['id'])
        songs_by_id.setdefault(song_id, song)
        plays = _bounded_int(record.get('playCount'), 0, 0, 10 ** 9)
        if plays:
            play_counts[song_id] = max(play_counts.get(song_id, 0), plays)
            for name in _song_artist_names(song):
                artists[name] += plays
    return artists, songs_by_id, play_counts

def _song_artist_names(song):
    artists = _artist_relation_artists(song.get('ar') or song.get('artists'))
    return [name.strip() for artist in artists
            if isinstance(name := artist.get('name'), str) and name.strip()]

_CATEGORY_SONGS_CACHE = {}
_CATEGORY_SONGS_LOCK = threading.Lock()
_CATEGORY_SONGS_TTL = 900.0

def _category_songs(genre):
    """Read a small set of tracks attributed to NetEase's playlist category (cached 15m)."""
    gen = _account_cache_generation()
    now = time.monotonic()
    if gen is not None:
        with _CATEGORY_SONGS_LOCK:
            cached = _CATEGORY_SONGS_CACHE.get((gen, genre))
            if cached and cached[0] > now:
                return list(cached[1])
    query = urllib.parse.urlencode({"cat": genre, "order": "hot", "limit": 3, "offset": 0})
    result = read_call('/playlist/list', {"cat": genre, "order": "hot", "limit": 3, "offset": 0, "total": True},
                       legacy_get=f'/api/playlist/list?{query}')
    playlists = _record_list(_object(result).get("playlists"), id_key="id")
    if _object(result).get("code") != 200 or playlists is None:
        return None
    top_playlists = playlists[:3]
    if not top_playlists:
        return []
    cookie, csrf = _active_cookie_and_csrf()
    pinned_gen = getattr(_COOKIE_OVERRIDE, 'generation', None)

    def _load_pl(pl):
        pid = _positive_int(pl["id"])
        with using_cookie(cookie, csrf, generation=pinned_gen):
            detail, error = _playlist_details(pid)
        return pl, pid, detail, error

    if len(top_playlists) > 1:
        with ThreadPoolExecutor(max_workers=len(top_playlists)) as pool:
            loaded = list(pool.map(_load_pl, top_playlists))
    else:
        loaded = [_load_pl(top_playlists[0])]
    output = []
    observed = False
    for playlist, pid, detail, error in loaded:
        if error:
            continue
        tracks = _record_list(detail.get("tracks"), id_key="id")
        if tracks is not None:
            observed = True
            output.extend((song, playlist.get("name"), pid) for song in tracks[:20])
    if not observed:
        return None
    if gen is not None and output and _account_cache_generation() == gen:
        with _CATEGORY_SONGS_LOCK:
            _CATEGORY_SONGS_CACHE.pop((gen, genre), None)
            _CATEGORY_SONGS_CACHE[(gen, genre)] = (now + _CATEGORY_SONGS_TTL, tuple(output))
            while len(_CATEGORY_SONGS_CACHE) > 64:
                _CATEGORY_SONGS_CACHE.pop(next(iter(_CATEGORY_SONGS_CACHE)))
    return output

def recommend_music(params, *, similar_only=False, exclude_ids=(), allow_feedback_write=True):
    """Build an explainable, self-evolving recommendation list with LLM co-reasoning support."""
    return _recommend_music_impl(
        _CORE_REF, params, similar_only=similar_only, exclude_ids=exclude_ids,
        allow_feedback_write=allow_feedback_write,
    )

def record_recommendation_feedback(params):
    """Record single or batch structured taste feedback so the recommendation engine adapts over time."""
    return _record_recommendation_feedback_impl(_CORE_REF, params)

def get_taste_memory(params):
    """Inspect learned recommendation weights, taste notes, blocks, and feedback stats."""
    return _get_taste_memory_impl(_CORE_REF, params)

def get_candidate_evidence(params):
    """Read structured candidate_evidence for specific song ID(s)."""
    return _get_candidate_evidence_impl(_CORE_REF, params)

def get_listening_evidence(params):
    """Read explainable multi-tier listening match evidence for song ID(s)."""
    return _get_listening_evidence_impl(_CORE_REF, params)

def get_recommendation_history(params):
    """Read historical recommendation batches and exposure lifecycle ledger."""
    return _get_recommendation_history_impl(_CORE_REF, params)

def get_feedback_history(params):
    """Read structured feedback ledger with audit provenance."""
    return _get_feedback_history_impl(_CORE_REF, params)

def get_listening_sessions(params):
    """Read chronological listening sessions and style transition analysis."""
    return _get_listening_sessions_impl(_CORE_REF, params)

def get_candidate_relations(params):
    """Read Top-K or full pairwise musical relations among songs or a batch."""
    return _get_candidate_relations_impl(_CORE_REF, params)

def get_user_taste_profile(params):
    """Read unified long-term, short-term, explicit & implicit taste profile plus offline eval."""
    return _get_user_taste_profile_impl(_CORE_REF, params)

def save_recommendations(params, *, expected_generation=None, before_write=None, implicit_save=True):
    """Save a selected set of song IDs to an owned playlist, private by default."""
    song_ids = _id_array(params.get("song_ids"))
    if not song_ids:
        return {"error": "song_ids must be an array of 1 to 100 positive song IDs"}
    ids = list(dict.fromkeys(song_ids))
    endorse = params.get("endorse", False)
    if type(endorse) is not bool:
        return {"error": "endorse must be a boolean"}
    track_impressions = params.get("track_impressions", True)
    if type(track_impressions) is not bool:
        return {"error": "track_impressions must be a boolean"}
    raw_agent = params.get("source_agent")
    if raw_agent is not None and (not isinstance(raw_agent, str) or len(raw_agent.strip()) > 60):
        return {"error": "source_agent must be a string of up to 60 characters"}
    source_agent = normalize_agent_name(raw_agent) if isinstance(raw_agent, str) and raw_agent.strip() else None
    raw_req_id = params.get("request_id")
    if raw_req_id is not None and (not isinstance(raw_req_id, str) or len(raw_req_id.strip()) > 80):
        return {"error": "request_id must be a string of up to 80 characters"}
    request_id = raw_req_id.strip() if isinstance(raw_req_id, str) and raw_req_id.strip() else None
    target = params.get("playlist_id")
    name = params.get("name")
    if target is not None:
        if name is not None or (pid := _positive_int(target)) is None:
            return {"error": "Provide a positive playlist_id or a new playlist name."}
    elif not isinstance(name, str) or not name.strip() or len(name.strip()) > 100:
        return {"error": "A new playlist name of 1 to 100 characters is required."}
    with _pinned_netease_cookie() as generation:
        generation = expected_generation if expected_generation is not None else generation
        if generation is not None and _cookie_state()[2] != generation:
            return {"error": "NetEase credentials changed before saving songs."}
        if target is None:
            created = create_playlist({"name": name, "privacy": 10})
            if "error" in created:
                return created
            pid = created["playlist_id"]
        with _playlist_lock(pid):
            if generation is not None and _cookie_state()[2] != generation:
                return {"error": "NetEase credentials changed before adding songs.", "playlist_id": pid}
            if target is None:
                existing = set()
            else:
                previous, error = _owned_playlist_snapshot(pid)
                if error:
                    return dict(error, playlist_id=pid)
                existing = set(previous)
            missing = [song_id for song_id in ids if song_id not in existing]
            if missing:
                if generation is not None and _cookie_state()[2] != generation:
                    return {"error": "NetEase credentials changed before adding songs.", "playlist_id": pid}
                if before_write is not None and not before_write():
                    return {"error": "The music schedule is no longer authorized to write.", "playlist_id": pid}
                result = write_call('/playlist/manipulate/tracks', {
                    'pid': str(pid), 'trackIds': json.dumps(missing), 'op': 'add', 'imme': 'true',
                })
                if result.get("code") != 200:
                    return {"error": "NetEase did not confirm adding the songs.", "playlist_id": pid, "detail": result}
                _invalidate_owned_library_cache()
    if implicit_save:
        if endorse:
            _record_implicit_action(_CORE_REF, "save", ids, source_agent=source_agent, request_id=request_id)
        elif track_impressions:
            _record_implicit_action(
                _CORE_REF, "impression", ids, dedupe_window=300.0,
                source_agent=source_agent, request_id=request_id,
            )
    return {"playlist_id": pid, "status": "saved", "added": len(missing),
            "already_present": len(ids) - len(missing), "song_ids": ids}

def _contains_listen_together(node, depth=0):
    if depth > 6:
        return False
    if isinstance(node, dict):
        return ("listenTogether" in node
                or any(isinstance(k, str) and "listenTogether" in k for k in node)
                or any(_contains_listen_together(v, depth + 1) for v in node.values()))
    if isinstance(node, list):
        return any(_contains_listen_together(item, depth + 1) for item in node[:16])
    return isinstance(node, str) and "listenTogether" in node

def _private_text(raw):
    """A private message's `msg` is JSON; pull out readable text and any song/invite."""
    if isinstance(raw, str) and len(raw) > 65536:
        raw = raw[:65536]
    try:
        body = json.loads(raw) if isinstance(raw, str) else (raw or {})
    except (ValueError, RecursionError):
        return raw if isinstance(raw, str) else '[non-text message]'
    if not isinstance(body, dict):
        return str(body)
    raw_msg = body.get('msg')
    text = raw_msg if isinstance(raw_msg, str) else ''
    song = _object(body.get('song'))
    if song.get('name'):
        text = (text + ' ' if text else '') + f"[song: {song['name']} (ID:{song.get('id')})]"
    if not text and _contains_listen_together(body):
        text = '[Listen Together invitation]'
    title = body.get('title')
    return text or (title if isinstance(title, str) else '') or '[non-text message]'

def get_private_messages(params):
    """Recent private-message conversations, or the history with one user."""
    user_id = params.get('user_id')
    limit = _bounded_int(params.get('limit'), 20, 1, 100)
    if user_id not in (None, ''):
        user_id = _positive_int(user_id)
        if user_id is None:
            return {"error": "user_id must be a positive integer"}
    if not user_id:
        result = netease_weapi('/msg/private/users', {'offset': 0, 'limit': limit, 'total': 'true'})
        if result.get('code') != 200:
            return {"error": "Failed to get conversations", "detail": _with_hint(result)}
        out = []
        for m in (_record_list(result.get('msgs')) or []):
            peer = _object(m.get('fromUser'))
            out.append({"user_id": peer.get('userId'), "nickname": peer.get('nickname'),
                        "last": _private_text(m.get('lastMsg')), "time": _fmt_time(m.get('lastMsgTime')),
                        "unread": m.get('newMsgCount', 0)})
        return {"conversations": out}
    result = netease_weapi('/msg/private/history', {'userId': str(user_id), 'limit': limit, 'time': 0, 'total': 'true'})
    if result.get('code') != 200:
        return {"error": "Failed to get messages", "detail": _with_hint(result)}
    out = []
    rows = _record_list(result.get('msgs')) or []
    rows.sort(key=lambda m: m['time'] if isinstance(m.get('time'), (int, float)) and not isinstance(m.get('time'), bool) else 0)
    for m in rows:
        sender = _object(m.get('fromUser'))
        out.append({"from": sender.get('nickname') or sender.get('userId'), "text": _private_text(m.get('msg')),
                    "time": _fmt_time(m.get('time'))})
    return {"user_id": user_id, "messages": out}

def send_private_message(params):
    """Send a text private message to one user."""
    raw_user_id = params.get('user_id')
    raw_text = params.get('text')
    text = raw_text.strip() if isinstance(raw_text, str) else ''
    if raw_user_id in (None, '') or not text:
        return {"error": "user_id and text required"}
    user_id = _positive_int(raw_user_id)
    if user_id is None:
        return {"error": "user_id must be a positive integer"}
    if len(text) > 500:
        return {"error": "text is longer than 500 characters"}
    result = netease_eapi('/api/msg/private/send', {'type': 'text', 'msg': text, 'userIds': f'[{int(user_id)}]'})
    if result.get('code') != 200:
        return {"error": "Failed to send message", "detail": _with_hint(result)}
    return {"status": f"Sent to {user_id}"}

def search_users(params):
    """Search public NetEase user profiles."""
    query = params.get("query")
    if not isinstance(query, str) or not query.strip() or len(query) > 100:
        return {"error": "query must be a non-empty user name of up to 100 characters"}
    limit = _bounded_int(params.get("limit"), 10, 1, 30)
    offset = _bounded_int(params.get("offset"), 0, 0, 10000)
    rows, total, error = _search_results(query.strip(), limit, 1002, "userprofiles", "userprofileCount",
                                         offset=offset, id_key="userId")
    if error:
        return error
    users = [{"user_id": _positive_int(row["userId"]), "nickname": row.get("nickname"),
              "avatar_url": row.get("avatarUrl"), "signature": row.get("signature")} for row in rows]
    return {"users": users, "total": total, "offset": offset, "more": bool(users) and offset + len(users) < total}

def _public_playlist(row):
    creator = _object(row.get("creator"))
    return {"playlist_id": _positive_int(row["id"]), "name": row.get("name") or "?",
            "description": row.get("description"), "cover_url": row.get("coverImgUrl"),
            "track_count": row.get("trackCount"),
            "creator_id": _positive_int(creator.get("userId") or row.get("userId")),
            "creator": creator.get("nickname")}

def search_playlists(params):
    """Search NetEase's public playlist index."""
    query = params.get("query")
    if not isinstance(query, str) or not query.strip() or len(query) > 100:
        return {"error": "query must be a non-empty playlist query of up to 100 characters"}
    limit = _bounded_int(params.get("limit"), 10, 1, 30)
    offset = _bounded_int(params.get("offset"), 0, 0, 10000)
    rows, total, error = _search_results(query.strip(), limit, 1000, "playlists", "playlistCount", offset=offset)
    if error:
        return error
    playlists = [_public_playlist(row) for row in rows if row.get("privacy") in (None, 0, "0")]
    return {"playlists": playlists, "total": total, "offset": offset, "more": bool(rows) and offset + len(rows) < total}

def get_user_public_playlists(params):
    """List playlists shared publicly by a NetEase user."""
    uid = _positive_int(params.get("user_id"))
    if uid is None:
        return {"error": "user_id must be a positive integer"}
    limit = _bounded_int(params.get("limit"), 30, 1, 100)
    offset = _bounded_int(params.get("offset"), 0, 0, 10000)
    query = urllib.parse.urlencode({"uid": uid, "limit": limit, "offset": offset})
    with using_cookie(""):
        result = netease_request(f'/api/user/playlist?{query}', method='GET')
    rows = _record_list(_object(result).get("playlist"), id_key="id")
    if _object(result).get("code") != 200 or rows is None:
        return {"error": "Could not read this user's public playlists."}
    return {"user_id": uid, "offset": offset, "more": bool(result.get("more")),
            "playlists": [_public_playlist(row) for row in rows[:limit] if row.get("privacy") in (None, 0, "0")]}

def follow_user(params):
    """Follow or unfollow a NetEase user."""
    uid, follow = _positive_int(params.get("user_id")), params.get("follow", True)
    if uid is None or type(follow) is not bool:
        return {"error": "Provide a positive user_id and an optional follow boolean."}
    action = "follow" if follow else "delfollow"
    result = write_call(f"/user/{action}/{uid}", {})
    if result.get("code") != 200:
        return {"error": "Could not update the user follow status.", "detail": result}
    return {"user_id": uid, "following": follow}

def follow_artist(params):
    """Follow or unfollow a NetEase artist."""
    artist_id, follow = _positive_int(params.get("artist_id")), params.get("follow", True)
    if artist_id is None or type(follow) is not bool:
        return {"error": "Provide a positive artist_id and an optional follow boolean."}
    path = "/artist/sub" if follow else "/artist/unsub"
    result = write_call(path, {"artistId": str(artist_id), "artistIds": json.dumps([artist_id])})
    if result.get("code") != 200:
        return {"error": "Could not update the artist follow status.", "detail": result}
    return {"artist_id": artist_id, "following": follow}

def subscribe_playlist(params):
    """Collect or uncollect a NetEase playlist."""
    pid, subscribe = _positive_int(params.get("playlist_id")), params.get("subscribe", True)
    if pid is None or type(subscribe) is not bool:
        return {"error": "Provide a positive playlist_id and an optional subscribe boolean."}
    path = "/playlist/subscribe" if subscribe else "/playlist/unsubscribe"
    result = write_call(path, {"id": str(pid)})
    if result.get("code") != 200:
        return {"error": "Could not update the playlist collection status.", "detail": result}
    return {"playlist_id": pid, "subscribed": subscribe}

_SOCIAL_RESOURCES = {"song": "R_SO_4_", "playlist": "A_PL_0_"}

def _social_submission_error(result, label):
    if _write_outcome_unknown(_netease_result(result)):
        return {"error": f"{label} outcome unknown. Check NetEase before retrying."}
    return {"error": f"NetEase rejected the {label.lower()}.", "detail": {"code": result.get("code")}}

def share_music(params):
    """Share a track or playlist with one named NetEase user via private message."""
    kind, rid = params.get("resource_type"), _positive_int(params.get("resource_id"))
    uid, message = _positive_int(params.get("user_id")), params.get("text", "")
    if kind not in ("song", "playlist") or rid is None or uid is None:
        return {"error": "Provide resource_type (song or playlist), a positive resource_id and a positive user_id."}
    if not isinstance(message, str) or len(message) > 500:
        return {"error": "text must be a string of up to 500 characters"}
    result = netease_eapi("/api/msg/private/send", {
        "type": kind, "id": str(rid), "msg": message.strip(), "userIds": json.dumps([uid]),
    })
    if result.get("code") != 200:
        return _social_submission_error(result, "Share")
    return {"status": "shared", "resource_type": kind, "resource_id": rid, "user_id": uid}

def post_comment(params):
    """Publish a comment on a track or playlist."""
    kind, rid = params.get("resource_type"), _positive_int(params.get("resource_id"))
    raw_text = params.get("text")
    if kind not in ("song", "playlist") or rid is None:
        return {"error": "Provide resource_type (song or playlist) and a positive resource_id."}
    if not isinstance(raw_text, str) or not raw_text.strip() or len(raw_text.strip()) > 500:
        return {"error": "text must be a non-empty comment of up to 500 characters"}
    result = netease_eapi("/api/resource/comments/add", {
        "threadId": f"{_SOCIAL_RESOURCES[kind]}{rid}", "content": raw_text.strip(),
    })
    if result.get("code") != 200:
        return _social_submission_error(result, "Comment")
    comment = _object(result.get("comment")) or _object(_object(result.get("data")).get("comment"))
    return {"status": "posted", "resource_type": kind, "resource_id": rid,
            "comment_id": _positive_int(comment.get("commentId") or result.get("commentId"))}

_WORKFLOW_FIELDS = {
    "discover": {
        "limit", "mode", "genre", "seed_song_id", "seed_query", "include_heard",
        "track_impressions", "exclude_song_ids", "novelty", "wildcard_slots",
        "moods", "languages", "decades", "tempo", "focus_artists", "avoid_artists",
        "source_agent",
    },
    "organize_likes": {"limit", "group_by"},
    "listening_report": {"period", "date", "source", "top"},
}
_WORKFLOW_LIMITS = {"discover": 30, "organize_likes": 50}

def _workflow_options(workflow, options):
    if workflow not in WORKFLOWS:
        return {"error": "workflow must be discover, organize_likes or listening_report"}
    if not isinstance(options, dict) or set(options) - _WORKFLOW_FIELDS[workflow]:
        return {"error": f"Invalid options for {workflow}."}
    for key, maximum in (("limit", _WORKFLOW_LIMITS.get(workflow, 30)), ("top", 30)):
        if key in options and (type(options[key]) is not int or not 1 <= options[key] <= maximum):
            return {"error": f"{key} must be an integer from 1 to {maximum}."}
    if workflow == "organize_likes" and options.get("group_by", "style") not in ("style", "artist", "decade"):
        return {"error": "group_by must be style, artist or decade."}
    if workflow == "listening_report":
        period, source = options.get("period", "month"), options.get("source", "both")
        if period not in ("month", "year") or source not in ("both", "netease_recent", "mcp_host"):
            return {"error": "Invalid listening report period or source."}
        try:
            period_bounds(period, options.get("date"), TZ_OFFSET_HOURS)
        except (ValueError, OSError) as error:
            return {"error": str(error)}
    if workflow == "discover":
        if options.get("mode", "balanced") not in ("familiar", "balanced", "explore"):
            return {"error": "mode must be familiar, balanced or explore."}
        for key, maximum in (("genre", 40), ("seed_query", 200), ("source_agent", 60)):
            if key in options and (not isinstance(options[key], str) or
                                   not 0 < len(options[key].strip()) <= maximum):
                return {"error": f"{key} must be a non-empty string of up to {maximum} characters."}
        if "seed_song_id" in options and _positive_int(options["seed_song_id"]) is None:
            return {"error": "seed_song_id must be a positive integer."}
        if len({"seed_song_id", "seed_query", "genre"}.intersection(options)) > 1:
            return {"error": "Choose one of seed_song_id, seed_query or genre."}
        if "include_heard" in options and type(options["include_heard"]) is not bool:
            return {"error": "include_heard must be a boolean."}
        if "track_impressions" in options and type(options["track_impressions"]) is not bool:
            return {"error": "track_impressions must be a boolean."}
        if "exclude_song_ids" in options:
            ex = options["exclude_song_ids"]
            if not isinstance(ex, list) or len(ex) > 100 or any(_positive_int(x) is None for x in ex):
                return {"error": "exclude_song_ids must be an array of up to 100 positive integers."}
        if "novelty" in options and (isinstance(options["novelty"], bool)
                                     or not isinstance(options["novelty"], (int, float))
                                     or not 0.0 <= float(options["novelty"]) <= 1.0):
            return {"error": "novelty must be a number between 0 and 1."}
        if "wildcard_slots" in options and (type(options["wildcard_slots"]) is not int
                                            or not 0 <= options["wildcard_slots"] <= 5):
            return {"error": "wildcard_slots must be an integer from 0 to 5."}
        if "tempo" in options and options["tempo"] not in _TEMPO_BANDS:
            return {"error": "tempo must be slow, medium or fast."}
        for key, max_items, max_len in (("moods", 5, 24), ("languages", 3, 24),
                                        ("decades", 4, 10), ("focus_artists", 5, 60), ("avoid_artists", 10, 60)):
            if key in options:
                val = options[key]
                if (not isinstance(val, list) or len(val) > max_items or
                        any(not isinstance(item, str) or not 0 < len(item.strip()) <= max_len for item in val)):
                    return {"error": f"{key} must be an array of up to {max_items} non-empty strings."}
    return None

def _organize_likes(options):
    uid = get_uid()
    if not uid:
        return {"error": "An active NetEase account is required to organize liked songs."}
    ids = _liked_ids(_liked_songs_result(uid))
    if ids is None:
        return {"error": "Could not read liked songs."}
    ids = list(dict.fromkeys(ids))[:options.get("limit", 20)]
    details = {_positive_int(song["id"]): song for song in _song_details(ids)}
    group_by = options.get("group_by", "style")
    metadata = MUSIC_METADATA.get_many(_CORE_REF, ids[:12]) if group_by == "style" else {}
    groups = {}
    for song_id in ids:
        song = details.get(song_id, {})
        summary = dict(_song_summary(song), id=song_id)
        if group_by == "style":
            labels = metadata.get(song_id, {}).get("styles", [])
        elif group_by == "artist":
            labels = _song_artist_names(song)
        else:
            year = summary.get("year")
            labels = [f"{int(year) // 10 * 10}s"] if year else []
        name = labels[0] if labels else "未分类"
        group = groups.setdefault(name, {"name": name, "song_ids": [], "songs": []})
        group["song_ids"].append(song_id)
        group["songs"].append(summary)
    result = {"group_by": group_by, "input_count": len(ids),
              "groups": list(groups.values()), "order": "NetEase liked-song list order"}
    if group_by == "style":
        result["style_lookup_limit"] = 12
    return result

def _run_music_workflow(workflow, options, *, exclude_ids=(), allow_feedback_write=True):
    if workflow == "listening_report":
        return get_listening_report(options)
    if workflow == "organize_likes":
        return _organize_likes(options)
    options = dict(options)
    query = options.pop("seed_query", None)
    if query:
        songs, _, error = _search_results(query.strip(), 1, 1, "songs", "songCount")
        if error or not songs:
            return error or {"error": "No song matched seed_query."}
        options["seed_song_id"] = _positive_int(songs[0]["id"])
    similar_only = bool(options.get("seed_song_id") and options.get("mode", "balanced") != "explore")
    kwargs = {"similar_only": similar_only, "exclude_ids": exclude_ids}
    if not allow_feedback_write:
        kwargs["allow_feedback_write"] = False
    return recommend_music(options, **kwargs)

def run_music_workflow(params, *, allow_feedback_write=True):
    """Run a discovery, liked-song organization, or listening-report workflow."""
    raw_opts = params.get("options")
    workflow, options = params.get("workflow"), ({} if raw_opts is None else raw_opts)
    error = _workflow_options(workflow, options)
    if error:
        return error
    with _pinned_netease_cookie() as generation:
        result = _run_music_workflow(workflow, options, allow_feedback_write=allow_feedback_write)
    if generation is not None and _cookie_state()[2] != generation:
        return {"error": "NetEase credentials changed during the workflow. Try again."}
    return result

def _workflow_song_ids(workflow, result, group=None):
    if workflow == "discover":
        return result.get("song_ids") or []
    if group is None:
        return [song_id for item in result["groups"] for song_id in item["song_ids"]]
    return next((item["song_ids"] for item in result["groups"] if item["name"] == group), [])

def build_music_playlist(params):
    """Run a music workflow and save the selected output in one MCP call."""
    raw_opts = params.get("options")
    workflow, options = params.get("workflow"), ({} if raw_opts is None else raw_opts)
    if workflow not in ("discover", "organize_likes"):
        return {"error": "Building a playlist requires discover or organize_likes."}
    error = _workflow_options(workflow, options)
    if error:
        return error
    group = params.get("group")
    if group is not None and (workflow != "organize_likes" or not isinstance(group, str) or not group.strip()):
        return {"error": "group must be the name of one organize_likes group."}
    raw_playlist_id, name = params.get("playlist_id"), params.get("name")
    playlist_id = _positive_int(raw_playlist_id)
    if raw_playlist_id is not None:
        if playlist_id is None or name is not None:
            return {"error": "Provide a positive playlist_id or a new playlist name."}
    elif not isinstance(name, str) or not name.strip() or len(name.strip()) > 100:
        return {"error": "A new playlist name of 1 to 100 characters is required."}
    with _pinned_netease_cookie() as generation:
        existing = ()
        if workflow == "discover" and playlist_id is not None:
            existing, error = _playlist_snapshot(playlist_id)
            if error:
                return error
        result = _run_music_workflow(workflow, options, exclude_ids=existing)
        if "error" in result:
            return result
        ids = _workflow_song_ids(workflow, result, group)
        if not ids:
            return {"error": "No songs were returned for the requested playlist."}
        saved = save_recommendations({"song_ids": ids, "playlist_id": playlist_id, "name": name},
                                     expected_generation=generation, implicit_save=False)
    return dict(saved, workflow=workflow)

_VERIFIED_ACCOUNT_LOCK = threading.Lock()
_VERIFIED_ACCOUNT = {}

def _verified_account_identity():
    """Identify the current Cookie account without trusting a configured UID override."""
    cookie, csrf, generation = _cookie_state()
    if not _parse_cookie(cookie).get("MUSIC_U"):
        return None
    now = time.monotonic()
    with _VERIFIED_ACCOUNT_LOCK:
        cached = _VERIFIED_ACCOUNT.get("identity")
        if cached and cached[0] == generation and cached[1] > now:
            uid = cached[2]
            hit = True
        else:
            hit = False
    if not hit:
        with using_cookie(cookie, csrf):
            uid = _positive_int(_lookup_uid())
        with _COOKIE_STATE_LOCK:
            if _COOKIE_GENERATION != generation:
                return None
            with _VERIFIED_ACCOUNT_LOCK:
                _VERIFIED_ACCOUNT["identity"] = (generation, time.monotonic() + (300 if uid else 30), uid)
    if uid is None or _cookie_state()[2] != generation:
        return None
    return uid, generation

def _verified_playback_uid():
    override = getattr(_COOKIE_OVERRIDE, 'value', None)
    if override is not None:
        cookie, _, _ = _cookie_state()
        if override != cookie:
            if not _parse_cookie(override).get("MUSIC_U"):
                return None
            return _positive_int(_lookup_uid())
    identity = _verified_account_identity()
    return identity[0] if identity else None

def _scheduled_workflow(scheduler, row, identity):
    try:
        options = json.loads(row["options"]) if row["options"] else {}
    except (TypeError, ValueError):
        return {"error": "Stored schedule options are corrupted."}
    if not isinstance(options, dict):
        return {"error": "Stored schedule options must be a JSON object."}
    workflow = row["workflow"]
    if READ_ONLY or not AUTOMATION_ENABLED or scheduler.closed.is_set():
        return {"error": "Music automation has been disabled."}
    if workflow == "discover" and not options.get("source_agent"):
        options["source_agent"] = "scheduler"
    if workflow == "listening_report" and not options.get("date"):
        period = options.get("period", "month")
        previous, _, _ = period_bounds(period, None, TZ_OFFSET_HOURS)
        options["date"] = previous.strftime("%Y-%m" if period == "month" else "%Y")
    with _pinned_netease_cookie() as generation:
        if generation != identity[1]:
            return {"error": "The active NetEase account changed before the scheduled run."}
        existing = ()
        if workflow == "discover" and row["playlist_id"] is not None:
            existing, error = _playlist_snapshot(int(row["playlist_id"]))
            if error:
                return {"error": error["error"]}
        result = _run_music_workflow(workflow, options, exclude_ids=existing)
        result = {key: value for key, value in result.items() if key != "detail"}
        if _cookie_state()[2] != generation:
            return {"error": "The active NetEase account changed during the scheduled run."}
        if "error" in result or row["playlist_id"] is None:
            return result
        ids = _workflow_song_ids(workflow, result)
        if not ids:
            return dict(result, playlist={"status": "empty", "playlist_id": int(row["playlist_id"])})

        def may_write():
            return (not READ_ONLY and AUTOMATION_ENABLED and not scheduler.closed.is_set()
                    and scheduler.can_write(row["id"], row["run_id"]))

        saved = save_recommendations({"song_ids": ids, "playlist_id": int(row["playlist_id"])},
                                     expected_generation=generation, before_write=may_write, implicit_save=False)
    saved.pop("detail", None)
    return dict(result, playlist=saved, **({"error": saved["error"]} if "error" in saved else {}))

def _schedule_tool(method, *args):
    if not AUTOMATION_ENABLED or MUSIC_SCHEDULER is None:
        return {"error": "Music automation is disabled. Set MCP_AUTOMATION_ENABLED on the MCP server."}
    identity = _verified_account_identity()
    if identity is None:
        return {"error": "Could not verify the active NetEase account for music schedules."}
    try:
        return method(identity, *args)
    except (OSError, sqlite3.Error) as error:
        logger.warning("Could not access music schedules (%s)", type(error).__name__)
        return {"error": "Music schedule storage is unavailable."}

def _create_music_schedule(identity, workflow, options, playlist_id, cadence, anchor, next_run):
    with _pinned_netease_cookie() as generation:
        if generation != identity[1]:
            return {"error": "The active NetEase account changed. Try again."}
        if playlist_id is not None:
            _, error = _owned_playlist(playlist_id)
            if error:
                return error
        if _cookie_state()[2] != generation:
            return {"error": "The active NetEase account changed. Try again."}
        return MUSIC_SCHEDULER.create(identity[0], workflow, options, playlist_id, cadence, anchor, next_run)

def create_music_schedule(params):
    """Schedule a durable music workflow and optionally append its songs to an owned playlist."""
    raw_opts = params.get("options")
    workflow, options = params.get("workflow"), ({} if raw_opts is None else raw_opts)
    error = _workflow_options(workflow, options)
    if error:
        return error
    cadence = params.get("cadence", "weekly")
    if cadence not in CADENCES:
        return {"error": "cadence must be daily, weekly or monthly."}
    raw_playlist = params.get("playlist_id")
    playlist_id = _positive_int(raw_playlist)
    if raw_playlist is not None and (playlist_id is None or workflow == "listening_report"):
        return {"error": "Only discovery and organization schedules accept a positive playlist_id."}
    now = datetime.now(timezone.utc)
    start_at = params.get("start_at")
    if start_at is None:
        anchor = now.isoformat()
        next_run = next_occurrence(anchor, cadence, now.timestamp())
    else:
        try:
            if not isinstance(start_at, str) or len(start_at) > 64:
                raise ValueError
            start = datetime.fromisoformat(start_at.replace("Z", "+00:00"))
            if start.tzinfo is None or not 1970 <= start.year <= 9998:
                raise ValueError
            anchor, next_run = start.isoformat(), start.timestamp()
        except (ValueError, OSError, OverflowError):
            return {"error": "start_at must be an ISO 8601 date and time with an explicit timezone."}
    return _schedule_tool(_create_music_schedule, workflow, options, playlist_id, cadence, anchor, next_run)

def _schedule_id(params):
    value = params.get("schedule_id")
    return value if isinstance(value, str) and re.fullmatch(r"[0-9a-f]{32}", value) else None

def list_music_schedules(params):
    """List saved schedules for the active NetEase account."""
    return _schedule_tool(lambda identity: {"schedules": MUSIC_SCHEDULER.list(identity[0])})

def get_music_schedule(params):
    """Read the latest saved result and next run for a schedule."""
    schedule_id = _schedule_id(params)
    if schedule_id is None:
        return {"error": "A valid schedule_id is required."}
    return _schedule_tool(lambda identity: MUSIC_SCHEDULER.get(identity[0], schedule_id))

def manage_music_schedule(params):
    """Pause, resume, run immediately, or remove an owned music schedule."""
    schedule_id, action = _schedule_id(params), params.get("action")
    if schedule_id is None or action not in ("pause", "resume", "run", "remove"):
        return {"error": "Provide a valid schedule_id and action (pause, resume, run or remove)."}
    if action == "run":
        result = _schedule_tool(lambda identity: MUSIC_SCHEDULER.run(identity, schedule_id))
        if result.get("last_status") == "failed":
            result["error"] = result["last_result"]["error"]
        return result
    return _schedule_tool(lambda identity: MUSIC_SCHEDULER.set_enabled(identity[0], schedule_id, action))

def _start_music_automation():
    """Start the durable worker only on a write-capable, opted-in MCP server."""
    global MUSIC_SCHEDULER
    if not AUTOMATION_ENABLED or READ_ONLY:
        return
    MUSIC_SCHEDULER = MusicScheduler(MUSIC_STATE, _verified_account_identity, _scheduled_workflow)
    MUSIC_SCHEDULER.start()

def _start_host_playback(address):
    """Set up host playback using the MCP listener's actual address and stream proxy."""
    global HOST_PLAYER
    if not PLAYER_ENABLED or READ_ONLY:
        return
    host, port = address[0], address[1]
    if host == "0.0.0.0":
        host = "127.0.0.1"
    elif host == "::":
        host = "::1"
    host_fmt = f"[{host}]" if ":" in host and not host.startswith("[") else host

    def source_for(song_id, level):
        resolved = resolve_song_url(song_id, level)
        if resolved.get("error"):
            raise PlaybackError(resolved["error"])
        token = STREAM_SIGNER.sign(song_id, level, ttl=86400)
        url = f"http://{host_fmt}:{port}/stream/{song_id}?token={urllib.parse.quote(token)}"
        media = {"free_trial": bool(resolved.get("free_trial")),
                 "resolved_level": resolved.get("level") or level}
        return url, media

    HOST_PLAYER = HostPlayer(source_for, _account_cache_generation,
                             executable=PLAYER_MPV, audio_output=PLAYER_AUDIO_OUTPUT,
                             record=_record_host_play if PLAYER_LOG_HISTORY else None)

def _record_host_play(owner, event_id, song_id, started_at, seconds):
    try:
        MUSIC_STATE.record_play(owner, event_id, song_id, started_at, seconds)
    except (OSError, sqlite3.Error) as error:
        logger.warning("Could not save host listening history (%s)", type(error).__name__)
        return False
    return True

def _player_action(method, *args, **kwargs):
    if HOST_PLAYER is None:
        return {"error": "Host playback is disabled. Enable MCP_PLAYER_ENABLED on the audio host."}
    return getattr(HOST_PLAYER, method)(*args, **kwargs)

_PLAYBACK_TARGETS = ("macos", "mcp_host", "ios")
_MAC_PLAYER_DISABLED = "Mac app playback is disabled. Set MCP_PLAYER_MAC_ENABLED=true on the Mac."
_PLAYBACK_DISABLED = (
    "Playback is disabled. Enable MCP_PLAYER_MAC_ENABLED on the Mac or "
    "MCP_PLAYER_ENABLED on the audio host."
)
_MAC_QUEUE_READ_ONLY = "MCP can read but cannot edit the NetEase app's local playback queue."
_MAC_SINGLE_MODE = "NetEase Music uses a single playback mode. Choose shuffle or repeat."
_HOST_ACTIVE_FALLBACK = "mpv (mcp_host) is the active playback session."

def _with_host_target(result, *, fallback_reason=None):
    if not isinstance(result, dict):
        return result
    annotated = dict(result, target="mcp_host")
    if fallback_reason:
        annotated["fallback_from"] = "macos"
        annotated["fallback_reason"] = fallback_reason
    return annotated

def _host_active_status():
    return HOST_PLAYER.active_status() if HOST_PLAYER is not None else None

def _host_has_queue():
    return HOST_PLAYER.has_queue() if HOST_PLAYER is not None else False

def _stop_host_if_active():
    if _host_active_status() is not None:
        HOST_PLAYER.stop()

def _mac_is_playing():
    if not PLAYER_MAC_ENABLED:
        return False
    try:
        return MAC_PLAYER.state().get("status") == "playing"
    except PlaybackError:
        return False

def _pause_mac_if_playing():
    if _mac_is_playing():
        try:
            MAC_PLAYER.control("pause")
        except PlaybackError:
            pass

def _run_mac_action(params, method, *args):
    if method == "state":
        return MAC_PLAYER.state()
    if method == "queue_state":
        offset = _bounded_int(params.get("offset"), 0, 0, 4000)
        limit = _bounded_int(params.get("limit"), 30, 1, 100)
        return MAC_PLAYER.queue_state(offset, limit)
    if method == "pause":
        return MAC_PLAYER.control("pause" if args[0] else "resume")
    if method == "step":
        return MAC_PLAYER.control("next" if args[0] == 1 else "previous")
    if method == "seek":
        return MAC_PLAYER.control("seek", args[0])
    if method == "set_volume":
        return MAC_PLAYER.control("volume", args[0])
    if method == "stop":
        return MAC_PLAYER.control("stop")
    if method == "set_mode":
        repeat, shuffle = args
        if shuffle and repeat not in (None, "off"):
            raise PlaybackError(_MAC_SINGLE_MODE)
        mode = "random" if shuffle else {"song": "single", "queue": "cycle"}.get(repeat, "order")
        return MAC_PLAYER.control("mode", mode)
    raise PlaybackError(_MAC_QUEUE_READ_ONLY)

def _can_fallback_control_to_host(method):
    if HOST_PLAYER is None:
        return False
    if method in ("state", "enqueue") or sys.platform != "darwin":
        return True
    if method in ("queue_state", "step", "set_volume", "set_mode"):
        return _host_has_queue()
    return False

def _targeted_player_action(params, method, *args, **kwargs):
    if "target" in params:
        target = params["target"]
        if target not in _PLAYBACK_TARGETS:
            return {"error": "target must be macos, mcp_host or ios"}
        if target == "mcp_host":
            return _with_host_target(_player_action(method, *args, **kwargs))
        if target == "ios":
            return {"target": target, "error": "MCP cannot control the iPhone app. Use its own playback controls."}
        if not PLAYER_MAC_ENABLED:
            return {"target": target, "error": _MAC_PLAYER_DISABLED}
        try:
            return _run_mac_action(params, method, *args)
        except PlaybackError as exc:
            return {"target": target, "error": str(exc)}
    if not PLAYER_MAC_ENABLED:
        if HOST_PLAYER is None:
            return {"error": _PLAYBACK_DISABLED}
        return _with_host_target(_player_action(method, *args, **kwargs))
    if method == "enqueue":
        if HOST_PLAYER is not None:
            return _with_host_target(_player_action(method, *args, **kwargs),
                                     fallback_reason=_MAC_QUEUE_READ_ONLY)
        return {"target": "macos", "error": _MAC_QUEUE_READ_ONLY}
    host_status = _host_active_status()
    if host_status == "playing" or (host_status is not None and not _mac_is_playing()):
        return _with_host_target(_player_action(method, *args, **kwargs),
                                 fallback_reason=_HOST_ACTIVE_FALLBACK)
    try:
        return _run_mac_action(params, method, *args)
    except PlaybackError as exc:
        if _can_fallback_control_to_host(method):
            return _with_host_target(_player_action(method, *args, **kwargs),
                                     fallback_reason=str(exc))
        return {"target": "macos", "error": str(exc)}

def _player_tracks(value, level):
    ids = _id_array(value)
    return [{"song_id": song_id, "level": level} for song_id in ids] if ids is not None else None

def _resolve_playback_track(params):
    raw_id = params.get("song_id")
    query = params.get("query")
    if raw_id is not None and query is None:
        song_id = _positive_int(raw_id)
        if song_id is None:
            return None, {"error": "song_id must be a positive integer"}
        return {"song_id": song_id}, None
    if raw_id is None and isinstance(query, str) and query.strip() and len(query) <= 200:
        songs, _, error = _search_results(query.strip(), 1, 1, "songs", "songCount")
        if error or not songs:
            return None, error or {"error": "No songs found"}
        match = songs[0]
        return {"song_id": _positive_int(match["id"]), "title": match.get("name"),
                "artist": _artist_names(match.get("artists"))}, None
    return None, {"error": "Provide either song_id or a non-empty query (max 200 characters)."}

def _fill_playback_tracks(tracks):
    ids = list(dict.fromkeys(track["song_id"] for track in tracks))
    if not ids:
        return
    with using_cookie("", ""):
        songs, error = _fetch_song_details(ids, timeout=3)
    if error:
        return
    by_id = {_positive_int(song["id"]): playback_track(song) for song in songs}
    for track in tracks:
        track.update(by_id.get(track["song_id"], {}))

def get_app_playback_link(params):
    """Prepare links the user can open on their own device without starting host playback."""
    track, error = _resolve_playback_track(params)
    if error:
        return error
    _fill_playback_tracks([track])
    return {"target": "ios", "status": "awaiting_user", "track": track,
            "requires_user_action": True, "playback_verified": False,
            **iphone_song_links(track["song_id"]),
            "note": "Use the plugin card's button when it is available. Otherwise present url unchanged as "
                    "'Open in NetEase Music'; web_url is a browser-only fallback. If the client blocks the link, "
                    "the user can copy url into iPhone Notes, long-press it, and choose NetEase Music if offered. "
                    "A tap is required; MCP has not started or verified playback."}

def _play_on_host(tracks, *, generation, start_paused, fallback_reason=None):
    owner = _verified_playback_uid() if PLAYER_LOG_HISTORY else None
    result = _player_action("play", tracks, owner=owner, expected_generation=generation,
                            start_paused=start_paused)
    return _with_host_target(result, fallback_reason=fallback_reason)

def play_song(params):
    """Play in the NetEase Mac app by default, with mpv as fallback, or route to an explicit target."""
    explicit = "target" in params
    if explicit:
        target = params["target"]
        if target not in _PLAYBACK_TARGETS:
            return {"error": "target must be macos, mcp_host or ios"}
    else:
        target = "macos"
    start_paused = params.get("start_paused", False)
    if type(start_paused) is not bool:
        return {"error": "start_paused must be a boolean"}
    if explicit and target != "mcp_host":
        if start_paused:
            return {"error": "start_paused is only supported by the mcp_host target."}
        if params.get("queue_song_ids", []) != [] or params.get("level", "standard") != "standard":
            return {"error": "Queue and quality settings are only supported by the mcp_host target."}
        if target == "ios":
            return get_app_playback_link(params)
        if not PLAYER_MAC_ENABLED:
            return {"target": target, "error": _MAC_PLAYER_DISABLED}
        track, error = _resolve_playback_track(params)
        if error:
            return error
        _fill_playback_tracks([track])
        try:
            return MAC_PLAYER.play(track)
        except PlaybackError as exc:
            return {"error": str(exc), "target": "macos"}
    if explicit and target == "mcp_host":
        if HOST_PLAYER is None:
            return _with_host_target(_player_action("play"))
        generation = _account_cache_generation()
        level = params.get("level", "standard")
        if level not in AUDIO_LEVELS:
            return {"error": f"level must be one of: {', '.join(AUDIO_LEVELS)}"}
        pending = _player_tracks(params.get("queue_song_ids", []), level)
        if pending is None:
            return {"error": "queue_song_ids must be an array of up to 100 positive song IDs"}
        track, error = _resolve_playback_track(params)
        if error:
            return error
        track["level"] = level
        tracks = [track, *pending]
        _fill_playback_tracks(tracks)
        return _play_on_host(tracks, generation=generation, start_paused=start_paused)
    if not PLAYER_MAC_ENABLED and HOST_PLAYER is None:
        return {"error": _PLAYBACK_DISABLED}
    generation = _account_cache_generation()
    level = params.get("level", "standard")
    if level not in AUDIO_LEVELS:
        return {"error": f"level must be one of: {', '.join(AUDIO_LEVELS)}"}
    pending = _player_tracks(params.get("queue_song_ids", []), level)
    if pending is None:
        return {"error": "queue_song_ids must be an array of up to 100 positive song IDs"}
    mpv_only_reason = None
    if start_paused:
        mpv_only_reason = "start_paused is only supported by the mcp_host target."
    elif pending or level != "standard":
        mpv_only_reason = "Queue and quality settings are only supported by the mcp_host target."
    if mpv_only_reason and HOST_PLAYER is None:
        return {"error": mpv_only_reason}
    track, error = _resolve_playback_track(params)
    if error:
        return error
    if PLAYER_MAC_ENABLED and not mpv_only_reason:
        _fill_playback_tracks([track])
        try:
            result = MAC_PLAYER.play(track)
        except PlaybackError as exc:
            if HOST_PLAYER is None:
                return {"error": str(exc), "target": "macos"}
            track["level"] = level
            return _play_on_host([track], generation=generation, start_paused=False,
                                 fallback_reason=str(exc))
        _stop_host_if_active()
        return result
    track["level"] = level
    tracks = [track, *pending]
    _fill_playback_tracks(tracks)
    result = _play_on_host(
        tracks, generation=generation, start_paused=start_paused,
        fallback_reason=mpv_only_reason if PLAYER_MAC_ENABLED else None,
    )
    if PLAYER_MAC_ENABLED and not start_paused and "error" not in result:
        _pause_mac_if_playing()
    return result

def queue_songs(params):
    """Append tracks to the mpv queue without interrupting playback."""
    generation = _account_cache_generation()
    level = params.get("level", "standard")
    if level not in AUDIO_LEVELS:
        return {"error": f"level must be one of: {', '.join(AUDIO_LEVELS)}"}
    tracks = _player_tracks(params.get("song_ids"), level)
    if not tracks:
        return {"error": "song_ids must be an array of 1 to 100 positive song IDs"}
    host_available = HOST_PLAYER is not None and ("target" not in params or params["target"] == "mcp_host")
    if host_available:
        _fill_playback_tracks(tracks)
    owner = _verified_playback_uid() if host_available and PLAYER_LOG_HISTORY else None
    return _targeted_player_action(params, "enqueue", tracks, owner=owner, expected_generation=generation)

def _player_number(params, name, limit):
    value = params.get(name)
    if type(value) not in (int, float) or not 0 <= value <= limit:
        return None
    return value

def seek_song(params):
    """Seek to an absolute position in the current song."""
    seconds = _player_number(params, "position_seconds", 86400)
    if seconds is None:
        return {"error": "position_seconds must be a number between 0 and 86400"}
    return _targeted_player_action(params, "seek", seconds)

def set_volume(params):
    """Set the selected player's volume on a 0 to 100 scale."""
    volume = _player_number(params, "volume", 100)
    if volume is None:
        return {"error": "volume must be a number between 0 and 100"}
    return _targeted_player_action(params, "set_volume", volume)

def set_playback_mode(params):
    """Update queue shuffle or repeat mode."""
    repeat, shuffle = params.get("repeat"), params.get("shuffle")
    if repeat not in (None, "off", "song", "queue"):
        return {"error": "repeat must be off, song or queue"}
    if shuffle is not None and type(shuffle) is not bool:
        return {"error": "shuffle must be a boolean"}
    if repeat is None and shuffle is None:
        return {"error": "Provide repeat or shuffle."}
    return _targeted_player_action(params, "set_mode", repeat, shuffle)

# --- Tool Registry ---
def _tool_spec(name, description, properties=None, required=(), *, read_only=False, destructive=False):
    schema = {"type": "object", "properties": properties or {}}
    if required:
        schema["required"] = list(required)
    annotations = {"readOnlyHint": read_only, "destructiveHint": destructive}
    return {"name": name, "description": description, "inputSchema": schema,
            "annotations": annotations}

_PLAYER_QUALITY = {"type": "string", "enum": list(AUDIO_LEVELS), "default": "standard"}
_PLAYER_IDS = {"type": "array", "items": {"type": "integer", "minimum": 1}, "maxItems": 100}
_PLAYER_CONTROL_TARGET = {
    "type": "string", "enum": ["macos", "mcp_host"],
    "description": "Optional. Omit to control the Mac NetEase app by default or automatically follow "
                   "an active mpv fallback session. Pass macos to require the Mac app without fallback, "
                   "or mcp_host to target mpv.",
}
_PLAYER_CONTROL_INPUT = {"target": _PLAYER_CONTROL_TARGET}
_PLAYBACK_TRACK_INPUT = {
    "song_id": {"type": "integer", "minimum": 1},
    "query": {"type": "string", "maxLength": 200},
}
_PAGE_SEARCH = {"query": {"type": "string", "maxLength": 100},
                "limit": {"type": "integer", "minimum": 1, "maximum": 30, "default": 10},
                "offset": {"type": "integer", "minimum": 0}}
_SOCIAL_ID = {"type": "integer", "minimum": 1}
_SOCIAL_ITEM = {"resource_type": {"type": "string", "enum": ["song", "playlist"]},
                "resource_id": _SOCIAL_ID, "text": {"type": "string", "maxLength": 500}}
_WORKFLOW_SCHEMA = {
    "workflow": {"type": "string", "enum": list(WORKFLOWS)},
    "options": {"type": "object", "description": "discover: limit, mode (familiar, balanced, explore), novelty, "
                "wildcard_slots, genre, moods, languages, decades, tempo, focus_artists, avoid_artists, "
                "seed_song_id or seed_query, include_heard. organize_likes: limit, group_by (style, artist, decade). "
                "listening_report: period, date, source, top.", "properties": {
                    "limit": {"type": "integer", "minimum": 1, "maximum": 50},
                    "mode": {"type": "string", "enum": ["familiar", "balanced", "explore"]},
                    "novelty": {"type": "number", "minimum": 0, "maximum": 1},
                    "wildcard_slots": {"type": "integer", "minimum": 0, "maximum": 5},
                    "genre": {"type": "string", "maxLength": 40},
                    "moods": {"type": "array", "items": {"type": "string", "maxLength": 24}, "maxItems": 5},
                    "languages": {"type": "array", "items": {"type": "string", "maxLength": 24}, "maxItems": 3},
                    "decades": {"type": "array", "items": {"type": "string", "pattern": "^[12][0-9]{2}0s$"}, "maxItems": 4},
                    "tempo": {"type": "string", "enum": list(_TEMPO_BANDS)},
                    "focus_artists": {"type": "array", "items": {"type": "string", "maxLength": 60}, "maxItems": 5},
                    "avoid_artists": {"type": "array", "items": {"type": "string", "maxLength": 60}, "maxItems": 10},
                    "seed_song_id": _SOCIAL_ID, "seed_query": {"type": "string", "maxLength": 200},
                    "include_heard": {"type": "boolean"},
                    "track_impressions": {"type": "boolean"},
                    "exclude_song_ids": {"type": "array", "items": {"type": "integer", "minimum": 1}, "maxItems": 100},
                    "source_agent": {"type": "string", "maxLength": 60},
                    "group_by": {"type": "string", "enum": ["style", "artist", "decade"]},
                    "period": {"type": "string", "enum": ["month", "year"]},
                    "date": {"type": "string", "maxLength": 7},
                    "source": {"type": "string", "enum": ["both", "netease_recent", "mcp_host"]},
                    "top": {"type": "integer", "minimum": 1, "maximum": 30},
                }, "additionalProperties": False},
}
_SCHEDULE_ID_SCHEMA = {"type": "string", "pattern": "^[0-9a-f]{32}$"}
_FEEDBACK_ITEM_PROPS = {
    "action": {"type": "string", "enum": sorted(_FEEDBACK_WEIGHTS),
               "description": "love, like, okay, dislike, veto, skip, more_like_this, less_like_this, "
                              "save, play, impression (record delivered exposure without taste bias), "
                              "audition (mark neutral preview listen), block_song, block_artist, or unblock. "
                              "Optional if rating is given."},
    "rating": {"type": "integer", "minimum": 1, "maximum": 5,
               "description": "Structured 1-5 rating (5=love, 4=like, 3=okay, 2=dislike, 1=veto)."},
    "tier": {"type": "string", "description": "Alias for action/rating (e.g. very_like, like, okay, dislike, veto)."},
    "song_id": {"type": "integer", "minimum": 1},
    "artist": {"type": "string", "maxLength": 100},
    "artists": {"type": "array", "items": {"type": "string", "maxLength": 100}, "maxItems": 5},
    "styles": {"type": "array", "items": {"type": "string", "maxLength": 40}, "maxItems": 5},
    "moods": {"type": "array", "items": {"type": "string", "maxLength": 24}, "maxItems": 5},
    "reason_tags": {"type": "array", "items": {"type": "string", "maxLength": 32}, "maxItems": 8,
                    "description": "Structured short reason tags (e.g. 抓耳, 不吵, 旋律说唱, 太成熟, 编曲过重)."},
    "language": {"type": "string", "maxLength": 40},
    "decade": {"type": "string", "pattern": "^[12][0-9]{2}0s$"},
    "sources": {"type": "array", "items": {"type": "string", "enum": list(_RECALL_SOURCES)}, "maxItems": 5},
    "scope": {"type": "string", "enum": ["song", "vibe", "full"],
              "description": "song: penalize only this song/tags/source without down-ranking its genre/artist; "
                             "vibe: gentle genre/artist nudge (default for song dislikes); full: full update."},
    "note": {"type": "string", "maxLength": 300,
             "description": "Short natural-language preference note remembered for future LLM co-reasoning."},
    "idempotency_key": {"type": "string", "maxLength": 120,
                        "description": "Optional deduplication key so retrying the same feedback never double-counts."},
    "request_id": {"type": "string", "maxLength": 80,
                   "description": "Optional recommendation request_id linking this feedback/exposure to its batch."},
    "impression_id": {"type": "string", "maxLength": 80,
                      "description": "Optional per-item impression_id from recommend_music linking feedback to exact exposure."},
    "source_agent": {"type": "string", "maxLength": 60,
                     "description": "Optional calling agent identifier (e.g. chatgpt, gemini, claude, muse, dot)."},
    "source_channel": {"type": "string", "maxLength": 40,
                       "description": "Optional retrieval channel attribution."},
    "event_origin": {"type": "string", "enum": sorted(_EVENT_ORIGINS),
                     "description": "Audit origin (user_explicit, user_skip, user_complete, user_repeat, user_save, agent_judgment, system_cleanup, playlist_rotation)."},
}

_RO_ANNOT = {"readOnlyHint": True, "destructiveHint": False}
_WR_ANNOT = {"readOnlyHint": False, "destructiveHint": False}
_DEST_ANNOT = {"readOnlyHint": False, "destructiveHint": True}

TOOLS = [
    {"name": "search_song", "description": "Search songs by keyword. Returns a list of matching songs with IDs.",
     "annotations": _RO_ANNOT,
     "inputSchema": {"type": "object", "properties": {"query": {"type": "string", "description": "Search keyword"}, "limit": {"type": "integer", "description": "Max results (1-10, default 5)"}}, "required": ["query"]}},
    {"name": "search_artist", "description": "Search artists by keyword. Returns artist IDs for album and details exploration.",
     "annotations": _RO_ANNOT,
     "inputSchema": {"type": "object", "properties": {"query": {"type": "string", "description": "Artist name or keyword"}, "limit": {"type": "integer", "description": "Max results (1-20, default 5)"}}, "required": ["query"]}},
    {"name": "play_music", "description": "Search and play a song. Returns the top match with playback link.",
     "annotations": _RO_ANNOT,
     "inputSchema": {"type": "object", "properties": {"query": {"type": "string", "description": "Song name or artist"}}, "required": ["query"]}},
    _tool_spec("play_song", "Provide one song ID or search query. By default (when target is omitted), plays in "
               "the official NetEase Music app on the local or paired Mac, and automatically falls back to mpv "
               "(mcp_host) if the Mac app is unavailable or when mpv-only options (queue_song_ids, non-standard "
               "level, or start_paused) are used. Pass target=macos only to require the Mac app without fallback, "
               "target=mcp_host to force mpv, or target=ios for links without the card. For iPhone, prefer the "
               "read-only get_app_playback_link tool for the tappable app card. Use track.cover_url for the "
               "official cover; omit target on follow-up controls to follow the active player automatically.", {
                   **_PLAYBACK_TRACK_INPUT, "level": _PLAYER_QUALITY,
                   "queue_song_ids": _PLAYER_IDS,
                   "start_paused": {"type": "boolean", "default": False,
                                    "description": "Load in mpv without starting audio (triggers mpv fallback if target is omitted)"},
                   "target": {"type": "string", "enum": list(_PLAYBACK_TARGETS),
                              "description": "Optional. Omit for default Mac NetEase app with automatic mpv fallback; "
                                             "macos: strictly require the official Mac app without fallback; "
                                             "mcp_host: force mpv; ios: return an app-opening link for the user's iPhone"},
               }),
    {
        **_tool_spec("get_app_playback_link", "Render a NetEase Music song card with a user-tapped iPhone app "
                     "link in compatible hosts. Provide one song ID or search query. If the card renders, use "
                     "its button rather than recreating a chat link. In text-only hosts, use url unchanged; "
                     "web_url is only a browser fallback. Does not start any player.",
                     _PLAYBACK_TRACK_INPUT, read_only=True),
        "title": "Open in NetEase Music on iPhone",
        "annotations": {"readOnlyHint": True, "openWorldHint": True, "destructiveHint": False,
                        "idempotentHint": True},
        "outputSchema": HANDOFF_OUTPUT_SCHEMA,
        "_meta": WIDGET_TOOL_META,
    },
    _tool_spec("pause_song", "Pause the active player (Mac NetEase app by default, or active mpv fallback).",
               _PLAYER_CONTROL_INPUT),
    _tool_spec("resume_song", "Resume the active player (Mac NetEase app by default, or active mpv fallback).",
               _PLAYER_CONTROL_INPUT),
    _tool_spec("next_song", "Play the next song in the active player and return the track and its cover.",
               _PLAYER_CONTROL_INPUT),
    _tool_spec("previous_song", "Play the previous song in the active player and return the track and its cover.",
               _PLAYER_CONTROL_INPUT),
    _tool_spec("stop_song", "Pause and rewind the current song in the Mac NetEase app (default) or stop mpv.",
               _PLAYER_CONTROL_INPUT),
    _tool_spec("seek_song", "Seek within the active player's current song.",
               {**_PLAYER_CONTROL_INPUT, "position_seconds": {"type": "number", "minimum": 0}}, ("position_seconds",)),
    _tool_spec("set_volume", "Set the active player's volume, not the system volume. Mac reports dispatch only.",
               {**_PLAYER_CONTROL_INPUT, "volume": {"type": "number", "minimum": 0, "maximum": 100}}, ("volume",)),
    _tool_spec("get_playback_state", "Read the active player's observed state, song, cover and playhead "
               "(Mac NetEase app by default, or active mpv fallback).",
               _PLAYER_CONTROL_INPUT, read_only=True),
    _tool_spec("get_playback_queue", "Read the Mac app's queue snapshot in display order (default) or mpv's "
               "playback order when mpv is active/selected. offset and limit page the Mac snapshot.", {
                   **_PLAYER_CONTROL_INPUT, "offset": {"type": "integer", "minimum": 0},
                   "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 30},
               }, read_only=True),
    _tool_spec("queue_songs", "Append songs to mpv without interrupting or starting playback. When target is omitted, "
               "automatically falls back to mpv since the Mac app's queue is read-only; explicit target=macos is rejected.", {
                   **_PLAYER_CONTROL_INPUT, "song_ids": dict(_PLAYER_IDS, minItems=1), "level": _PLAYER_QUALITY,
               }, ("song_ids",)),
    _tool_spec("set_playback_mode", "Update shuffle and repeat. The Mac app (default) supports one mode at a time "
               "and reports dispatch only; mpv supports both simultaneously.", {
        **_PLAYER_CONTROL_INPUT,
        "shuffle": {"type": "boolean"}, "repeat": {"type": "string", "enum": ["off", "song", "queue"]},
    }),
    {"name": "get_play_history", "description": "Get play history rankings (weekly or all-time).",
     "annotations": _RO_ANNOT,
     "inputSchema": {"type": "object", "properties": {"all_time": {"type": "boolean", "description": "true=all time, false=this week"}, "limit": {"type": "integer", "description": "Number of records (default 30)"}}}},
    {"name": "get_recent_plays", "description": "Get actual recent play events with timestamps.",
     "annotations": _RO_ANNOT,
     "inputSchema": {"type": "object", "properties": {"limit": {"type": "integer", "description": "Number of events (1-300, default 100)"}}}},
    {"name": "daily_recommend", "description": "Get today's personalized song recommendations.",
     "annotations": _RO_ANNOT,
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "list_my_playlists", "description": "List all playlists of the logged-in user.",
     "annotations": _RO_ANNOT,
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "get_playlist_songs", "description": "Get the songs in a playlist, in order (big playlists included).",
     "annotations": _RO_ANNOT,
     "inputSchema": {"type": "object", "properties": {"playlist_id": {"type": "integer", "description": "Playlist ID"}, "offset": {"type": "integer", "description": "Start offset (default 0)"}, "limit": {"type": "integer", "description": "Max songs (default 1000, max 5000)"}}, "required": ["playlist_id"]}},
    {"name": "get_private_radar", "description": "Get the songs in your Private Radar (private personalised playlist).",
     "annotations": _RO_ANNOT,
     "inputSchema": {"type": "object", "properties": {"limit": {"type": "integer", "description": "Max songs (default 100, max 5000)"}, "playlist_id": {"type": "integer", "description": "Override the radar playlist ID (optional)"}}}},
    {"name": "create_playlist", "description": "Create a new playlist.",
     "annotations": _WR_ANNOT,
     "inputSchema": {"type": "object", "properties": {"name": {"type": "string", "description": "Playlist name"}, "description": {"type": "string", "description": "Playlist description"}, "privacy": {"type": "integer", "description": "0=public, 10=private"}}, "required": ["name"]}},
    {"name": "add_to_playlist", "description": "Add songs to a playlist.",
     "annotations": _WR_ANNOT,
     "inputSchema": {"type": "object", "properties": {"playlist_id": {"type": "integer", "description": "Playlist ID"}, "song_ids": {"type": "string", "description": "Comma-separated song IDs"}}, "required": ["playlist_id", "song_ids"]}},
    {"name": "remove_from_playlist", "description": "Remove songs from a playlist.",
     "annotations": _DEST_ANNOT,
     "inputSchema": {"type": "object", "properties": {"playlist_id": {"type": "integer", "description": "Playlist ID"}, "song_ids": {"type": "string", "description": "Comma-separated song IDs"}}, "required": ["playlist_id", "song_ids"]}},
    {"name": "like_song", "description": "Like or unlike a song.",
     "annotations": _WR_ANNOT,
     "inputSchema": {"type": "object", "properties": {"song_id": {"type": "integer", "description": "Song ID"}, "like": {"type": "boolean", "description": "true=like, false=unlike"}}, "required": ["song_id"]}},
    {"name": "update_playlist_description", "description": "Update a playlist's description.",
     "annotations": _WR_ANNOT,
     "inputSchema": {"type": "object", "properties": {"playlist_id": {"type": "integer", "description": "Playlist ID"}, "description": {"type": "string", "description": "New description"}}, "required": ["playlist_id", "description"]}},
    {"name": "reorder_playlist_tracks", "description": "Reorder all tracks in a playlist. Provide complete list of song IDs in desired order.",
     "annotations": _WR_ANNOT,
     "inputSchema": {"type": "object", "properties": {"playlist_id": {"type": "integer", "description": "Playlist ID"}, "song_ids": {"type": "string", "description": "All song IDs in desired order, comma-separated"}}, "required": ["playlist_id", "song_ids"]}},
    {"name": "rename_playlist", "description": "Rename a playlist owned by the logged-in account.",
     "annotations": _WR_ANNOT,
     "inputSchema": {"type": "object", "properties": {"playlist_id": {"type": "integer", "description": "Playlist ID"}, "name": {"type": "string", "description": "New playlist name (max 100 characters)"}}, "required": ["playlist_id", "name"]}},
    _tool_spec("update_playlist_cover", "Set an owned playlist's cover from base64 JPEG/PNG or a NetEase cover URL. "
               "Provide one image source (maximum 700 KiB).", {
                   "playlist_id": {"type": "integer", "minimum": 1},
                   "image_base64": {"type": "string", "description": "Base64-encoded JPEG or PNG, without a prefix."},
                   "image_url": {"type": "string", "description": "HTTPS URL on pN.music.126.net, for example from get_album_details."},
               }, ("playlist_id",)),
    {"name": "delete_playlist",
     "description": "Permanently delete a playlist you own. First preview with confirm omitted or false. "
                    "Show the playlist name and ID to the account owner and use confirm=true only after they confirm deletion.",
     "annotations": _DEST_ANNOT,
     "inputSchema": {"type": "object", "properties": {"playlist_id": {"type": "integer", "description": "Playlist ID"},
                     "confirm": {"type": "boolean", "default": False, "description": "True confirms permanent deletion"}},
                     "required": ["playlist_id"]}},
    _tool_spec("update_playlist_privacy", "Switch an owned playlist between public (privacy=0 / public=true) "
               "and private (privacy=10 / public=false). Note: NetEase always allows private->public; "
               "public->private depends on NetEase backend policy for that playlist.", {
                   "playlist_id": {"type": "integer", "minimum": 1, "description": "Owned playlist ID"},
                   "privacy": {"type": "integer", "enum": [0, 10], "description": "0=public, 10=private"},
                   "public": {"type": "boolean", "description": "Alternative to privacy: true=public, false=private"},
               }, ("playlist_id",)),
    {"name": "dedupe_playlist", "description": "Remove repeated song IDs from a playlist, keeping the first occurrence.",
     "annotations": _DEST_ANNOT,
     "inputSchema": {"type": "object", "properties": {"playlist_id": {"type": "integer", "description": "Playlist ID"}}, "required": ["playlist_id"]}},
    {"name": "move_playlist_tracks", "description": "Move songs before/after an anchor song, or append them to the end. Omit both anchors to append.",
     "annotations": _WR_ANNOT,
     "inputSchema": {"type": "object", "properties": {"playlist_id": {"type": "integer", "description": "Playlist ID"}, "song_ids": {"type": "string", "description": "Comma-separated song IDs to move"}, "before_song_id": {"type": "integer", "description": "Insert before this song ID"}, "after_song_id": {"type": "integer", "description": "Insert after this song ID"}}, "required": ["playlist_id", "song_ids"]}},
    {"name": "sort_playlist_tracks", "description": "Sort a playlist by title, artist, album or release year using track metadata.",
     "annotations": _WR_ANNOT,
     "inputSchema": {"type": "object", "properties": {"playlist_id": {"type": "integer", "description": "Playlist ID"}, "by": {"type": "string", "description": "title, artist, album or year (default artist)"}, "descending": {"type": "boolean", "description": "true for descending order"}}, "required": ["playlist_id"]}},
    {"name": "merge_playlists", "description": "Append songs from one or more playlists into a target playlist, skipping duplicates.",
     "annotations": _WR_ANNOT,
     "inputSchema": {"type": "object", "properties": {"target_playlist_id": {"type": "integer", "description": "Destination playlist ID"}, "source_playlist_ids": {"type": "string", "description": "Comma-separated source playlist IDs (max 20)"}}, "required": ["target_playlist_id", "source_playlist_ids"]}},
    {"name": "get_song_lyrics", "description": "Get lyrics (and translation if available) for a song.",
     "annotations": _RO_ANNOT,
     "inputSchema": {"type": "object", "properties": {"song_id": {"type": "integer", "description": "Song ID"}}, "required": ["song_id"]}},
    _tool_spec("get_timed_lyrics", "Read lyric timestamps and aligned translations for a song. "
               "Returns word timings when NetEase publishes them.", {
                   "song_id": {"type": "integer", "minimum": 1},
                   "offset": {"type": "integer", "minimum": 0},
                   "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 30},
                   "include_words": {"type": "boolean", "default": True},
               }, ("song_id",), read_only=True),
    _tool_spec("get_current_lyrics", "Read the current lyric line and word at the selected player's playhead.", {
        **_PLAYER_CONTROL_INPUT,
        "before": {"type": "integer", "minimum": 0, "maximum": 5},
        "after": {"type": "integer", "minimum": 0, "maximum": 5},
    }, read_only=True),
    _tool_spec("search_lyrics", "Find songs by a lyric phrase and return NetEase's matching lyric excerpt.", {
        "query": {"type": "string", "maxLength": 100}, "offset": {"type": "integer", "minimum": 0},
        "limit": {"type": "integer", "minimum": 1, "maximum": 30, "default": 10},
    }, ("query",), read_only=True),
    _tool_spec("find_lyrics_by_theme", "Find songs for a lyric theme and related phrases. "
               "When inspired by a specific song, read its lyrics and supply descriptive keywords and its ID.", {
                   "theme": {"type": "string", "maxLength": 100},
                   "keywords": {"type": "array", "maxItems": 4, "items": {"type": "string", "maxLength": 100}},
                   "seed_song_id": {"type": "integer", "minimum": 1},
                   "limit": {"type": "integer", "minimum": 1, "maximum": 25, "default": 10},
               }, ("theme",), read_only=True),
    {"name": "get_song_url", "description": "Get a playable CDN URL and a signed stream/player URL for a song. Levels: standard, higher, exhigh, lossless, hires.",
     "annotations": _RO_ANNOT,
     "inputSchema": {"type": "object", "properties": {"song_id": {"type": "integer", "description": "Song ID"}, "level": {"type": "string", "description": "Audio quality (default standard)"}, "title": {"type": "string", "description": "Optional title for the player page"}, "artist": {"type": "string", "description": "Optional artist for the player page"}}, "required": ["song_id"]}},
    {"name": "get_song_details", "description": "Get song and album IDs, official cover URLs, duration and release year. Max 50 songs per call.",
     "annotations": _RO_ANNOT,
     "inputSchema": {"type": "object", "properties": {"song_ids": {"type": "string", "description": "Comma-separated song IDs (max 50)"}}, "required": ["song_ids"]}},
    {"name": "get_artist_hot_songs", "description": "Get an artist's top 20 hot songs.",
     "annotations": _RO_ANNOT,
     "inputSchema": {"type": "object", "properties": {"artist_id": {"type": "integer", "description": "Artist ID"}}, "required": ["artist_id"]}},
    {"name": "get_artist_details", "description": "Get an artist profile, aliases, counts and description.",
     "annotations": _RO_ANNOT,
     "inputSchema": {"type": "object", "properties": {"artist_id": {"type": "integer", "description": "Artist ID"}}, "required": ["artist_id"]}},
    {"name": "get_artist_albums", "description": "List an artist's albums with paging.",
     "annotations": _RO_ANNOT,
     "inputSchema": {"type": "object", "properties": {"artist_id": {"type": "integer", "description": "Artist ID"}, "offset": {"type": "integer", "description": "Start offset (default 0)"}, "limit": {"type": "integer", "description": "Max albums (1-100, default 30)"}}, "required": ["artist_id"]}},
    {"name": "get_album_details", "description": "Get album metadata, release date, description and cover.",
     "annotations": _RO_ANNOT,
     "inputSchema": {"type": "object", "properties": {"album_id": {"type": "integer", "description": "Album ID"}}, "required": ["album_id"]}},
    {"name": "get_album_songs", "description": "List songs on an album with duration and release year.",
     "annotations": _RO_ANNOT,
     "inputSchema": {"type": "object", "properties": {"album_id": {"type": "integer", "description": "Album ID"}, "limit": {"type": "integer", "description": "Max songs (1-500, default 100)"}}, "required": ["album_id"]}},
    {"name": "get_artist_similar", "description": "Find artists similar to a given artist.",
     "annotations": _RO_ANNOT,
     "inputSchema": {"type": "object", "properties": {"artist_id": {"type": "integer", "description": "Artist ID"}}, "required": ["artist_id"]}},
    {"name": "get_personal_fm", "description": "Get personal FM recommendations (algorithmically curated).",
     "annotations": _RO_ANNOT,
     "inputSchema": {"type": "object", "properties": {}}},
    _tool_spec("recommend_music", "LLM-oriented music recommendation decision infrastructure (v4.0). Combines "
               "7 recall channels with structured candidate_evidence (unified song identity, per-channel retrieval_evidence "
               "with rank/raw_score/seed/playlist_id/co_occurrence, 8-state listening_evidence, provenance-tagged "
               "music_features, preference_evidence, exposure_history, and ranking/MMR notes), Top-K candidate relations, "
               "session_context, and decision_context brief. Supports evidence_level ('compact'|'standard'|'verbose') to "
               "control token budget, plus steering constraints (moods, styles, tempo, tempo_range, languages, decades, "
               "focus_artists, avoid_artists, exclude_recent_exposures, llm_candidates).", {
                   "limit": {"type": "integer", "minimum": 1, "maximum": 30, "default": 10},
                   "seed_song_id": {"type": "integer", "minimum": 1},
                   "seed_song_ids": {"type": "array", "items": {"type": "integer", "minimum": 1}, "minItems": 1, "maxItems": 5,
                                     "description": "Optional multiple seed song IDs chosen by the user or calling LLM."},
                   "include_heard": {"type": "boolean", "default": False},
                   "track_impressions": {"type": "boolean", "default": True,
                                         "description": "Set false during agent evaluation/testing or multi-pass "
                                                        "candidate gathering so neither exposure ledger nor cooldowns advance."},
                   "evidence_level": {"type": "string", "enum": sorted(_EVIDENCE_LEVELS), "default": "standard",
                                      "description": "compact=minimal summary; standard=full candidate_evidence on picks + Top-3 relations; verbose=full evidence on candidate_pool + full relation matrix + session events."},
                   "include_session_context": {"type": "boolean",
                                               "description": "Include recent listening session analysis (default true for standard/verbose)."},
                   "include_relations": {"type": "boolean",
                                         "description": "Include Top-K candidate musical relations and cluster/bridge summary (default true for standard/verbose)."},
                   "include_exposure_history": {"type": "boolean",
                                                "description": "Include prior exposure & feedback history per candidate (default true for standard/verbose)."},
                   "exclude_recent_exposures": {"type": "boolean", "default": False,
                                                "description": "Hard-exclude songs shown within the last 72h that remain unrated."},
                   "exclude_song_ids": {"type": "array", "items": {"type": "integer", "minimum": 1}, "maxItems": 100,
                                        "description": "Explicit song IDs to exclude from this batch (ideal for cross-round deduplication when track_impressions=false)."},
                   "mode": {"type": "string", "enum": ["familiar", "balanced", "explore"], "default": "balanced"},
                   "novelty": {"type": "number", "minimum": 0, "maximum": 1,
                               "description": "0=stay close to familiar taste, 1=maximize discovery & new artists."},
                   "wildcard_slots": {"type": "integer", "minimum": 0, "maximum": 5,
                                      "description": "Explicit quota of out-of-circle wildcard picks (default: 0 familiar, 1-2 balanced, 1/3 explore)."},
                   "genre": {"type": "string", "maxLength": 40,
                             "description": "NetEase playlist category such as 爵士, 电子, 民谣, 摇滚."},
                   "styles": {"type": "array", "items": {"type": "string", "maxLength": 40}, "maxItems": 5,
                              "description": "Target music styles/subgenres (e.g. 旋律说唱, Alternative R&B, Midwest Emo)."},
                   "moods": {"type": "array", "items": {"type": "string", "maxLength": 24}, "maxItems": 5,
                             "description": "Target mood/vibe tags inferred from the conversation (e.g. 安静, 治愈, 夜晚)."},
                   "languages": {"type": "array", "items": {"type": "string", "maxLength": 24}, "maxItems": 3,
                                 "description": "Preferred vocal/music languages (e.g. 日语, 英语, 国语, 纯音乐)."},
                   "decades": {"type": "array", "items": {"type": "string", "pattern": "^[12][0-9]{2}0s$"}, "maxItems": 4,
                               "description": "Preferred release decades (e.g. 1990s, 2000s, 2020s)."},
                   "tempo": {"type": "string", "enum": list(_TEMPO_BANDS),
                             "description": "Target tempo band: slow (<92 BPM), medium (88-128), or fast (>122)."},
                   "tempo_range": {"type": "array", "items": {"type": "number", "minimum": 30, "maximum": 250},
                                   "minItems": 2, "maxItems": 2,
                                   "description": "Optional explicit [min_bpm, max_bpm] range (e.g. [75, 115])."},
                   "focus_artists": {"type": "array", "items": {"type": "string", "maxLength": 60}, "maxItems": 5,
                                     "description": "Artists to prioritize and sample around."},
                   "avoid_artists": {"type": "array", "items": {"type": "string", "maxLength": 60}, "maxItems": 10,
                                     "description": "Artists to exclude from this recommendation."},
                   "source_agent": {"type": "string", "maxLength": 60,
                                    "description": "Optional calling agent identifier logged on the recommendation batch."},
                   "strategy_variant": {"type": "string", "enum": sorted(_STRATEGY_VARIANTS),
                                        "description": "Experiment arm tag: mcp_raw, llm_reranked, or llm_curated."},
                   "llm_candidates": {
                       "type": "array", "maxItems": 15,
                       "description": "Optional songs proposed by the calling LLM (resolve IDs with search_song first) "
                                      "to verify against heard history/blocks and fuse with NetEase recall.",
                       "items": {
                           "type": "object",
                           "properties": {
                               "song_id": {"type": "integer", "minimum": 1},
                               "reason": {"type": "string", "maxLength": 240},
                               "confidence": {"type": "number", "minimum": 0.5, "maximum": 1.5, "default": 1.0},
                           },
                           "required": ["song_id"],
                       },
                   },
                   "feedback": {
                       "type": "array", "maxItems": 30,
                       "description": "Optional batch of structured user ratings/feedback to apply to the bandit "
                                      "before computing this recommendation (requires netease.write).",
                       "items": {"type": "object", "properties": _FEEDBACK_ITEM_PROPS},
                   },
                   "candidate_pool_size": {"type": "integer", "minimum": 0, "maximum": 40,
                                           "description": "Number of extra scored runners-up (default: 0 compact, 8 standard, 20 verbose)."},
               }, read_only=False),
    _tool_spec("record_recommendation_feedback", "Record single/batch structured user taste feedback, exposure "
               "lifecycle events (delivered/impression/audition), or historical corrections (correct_feedback_id). "
               "Links feedback to request_id/impression_id/source_agent/event_origin, deduplicates replays within 24h, "
               "and cleanly rebuilds bandit state on revisions or corrections.", {
                   **_FEEDBACK_ITEM_PROPS,
                   "batch_id": {"type": "string", "maxLength": 80,
                                "description": "Optional batch identifier (e.g. '2026-12-04-batch3') for idempotent replay safety."},
                   "correct_feedback_id": {"type": "integer", "minimum": 1,
                                           "description": "Historical feedback_id to correct or delete (rebuilds bandit deterministically)."},
                   "delete": {"type": "boolean", "default": False,
                              "description": "Used with correct_feedback_id to delete an erroneous historical feedback row."},
                   "items": {
                       "type": "array", "minItems": 1, "maxItems": 30,
                       "description": "Batch of structured feedback entries (e.g. all 10 reviewed tracks in one call).",
                       "items": {"type": "object", "properties": _FEEDBACK_ITEM_PROPS},
                   },
               }),
    _tool_spec("get_taste_memory", "Inspect the user's evolving recommendation memory: time-decayed bandit channel "
               "weights, learned favorite/disliked styles, moods, artists, languages, decades, blocked items, "
               "recent taste notes, feedback counts, and quality_metrics (hit rate, conversion rate, style coverage, "
               "and chronological prequential offline_eval AUC). Call before curating or steering recommendations.", {
                   "top": {"type": "integer", "minimum": 1, "maximum": 30, "default": 10},
                   "include_recent_feedback": {"type": "boolean", "default": True},
               }, read_only=True),
    _tool_spec("get_candidate_evidence", "Read full structured candidate_evidence by song_id/song_ids, request_id, "
               "or recommendation_batch_id: unified song identity (canonical_id, version_tag, aliases, honest ISRC), "
               "stored retrieval_evidence, 8-state listening_evidence with search_coverage and negative_match_confidence, "
               "provenance/trust-tier music_features, preference_evidence, exposure_history, and optional relations.", {
                   "song_id": {"type": "integer", "minimum": 1},
                   "song_ids": {"type": "array", "items": {"type": "integer", "minimum": 1}, "minItems": 1, "maxItems": 20},
                   "request_id": {"type": "string", "maxLength": 80},
                   "recommendation_batch_id": {"type": "string", "maxLength": 80},
                   "include_relations": {"type": "boolean", "default": True},
               }, read_only=True),
    _tool_spec("get_listening_evidence", "Read explainable multi-tier listening match evidence for 1-30 song IDs "
               "(exact_id, isrc_match, canonical_match, title_artist_match, version_match, probable_match, unheard, "
               "unknown) with confidence, matched track, play_count, last_played_at, liked, owned playlists, and version consistency.", {
                   "song_id": {"type": "integer", "minimum": 1},
                   "song_ids": {"type": "array", "items": {"type": "integer", "minimum": 1}, "minItems": 1, "maxItems": 30},
               }, read_only=True),
    _tool_spec("get_recommendation_history", "Query historical recommendation batches and exposure lifecycle ledger "
               "(candidate/generated/delivered/impression/played/feedback) with linked feedback, repeat exposure counts, "
               "cross-agent filtering (source_agent / exclude_source_agent), unrated_only filtering, time bounds, and pagination.", {
                   "since": {"type": "string", "description": "Unix timestamp or ISO-8601 start time."},
                   "until": {"type": "string", "description": "Unix timestamp or ISO-8601 end time."},
                   "song_id": {"type": "integer", "minimum": 1},
                   "request_id": {"type": "string", "maxLength": 80},
                   "batch_id": {"type": "string", "maxLength": 80},
                   "stage": {"type": "string", "enum": list(_EXPOSURE_STAGES)},
                   "source_agent": {"type": "string", "maxLength": 60,
                                    "description": "Filter batches and exposures to one normalized agent (e.g. muse, dot, chatgpt)."},
                   "exclude_source_agent": {"type": "string", "maxLength": 60,
                                            "description": "Exclude batches and exposures created by this agent to inspect other agents' activity."},
                   "unrated_only": {"type": "boolean", "default": False},
                   "include_candidates": {"type": "boolean", "default": False},
                   "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
                   "offset": {"type": "integer", "minimum": 0, "default": 0},
               }, read_only=True),
    _tool_spec("get_feedback_history", "Query the unified multi-agent feedback audit ledger with feedback_id, cached song title, "
               "request_id, impression_id, action, rating, scope, reason_tags, note, source_agent, source_channel, origin, "
               "event_origin, incremental since_feedback_id / since_updated_at cursor sync, exclude_source_agent, and pagination.", {
                   "since": {"type": "string", "description": "Unix timestamp or ISO-8601 start time."},
                   "until": {"type": "string", "description": "Unix timestamp or ISO-8601 end time."},
                   "since_feedback_id": {"type": "integer", "minimum": 0,
                                         "description": "Incremental cursor: return feedback rows with feedback_id > since_feedback_id (ascending)."},
                   "since_updated_at": {"type": ["number", "string"],
                                        "description": "Revision-aware cursor (Unix timestamp or ISO-8601): return rows created or updated strictly after this timestamp."},
                   "song_id": {"type": "integer", "minimum": 1},
                   "request_id": {"type": "string", "maxLength": 80},
                   "impression_id": {"type": "string", "maxLength": 80},
                   "action": {"type": "string", "enum": sorted(_FEEDBACK_WEIGHTS)},
                   "origin": {"type": "string", "enum": ["explicit", "implicit"]},
                   "event_origin": {"type": "string", "enum": sorted(_EVENT_ORIGINS)},
                   "source_agent": {"type": "string", "maxLength": 60},
                   "exclude_source_agent": {"type": "string", "maxLength": 60,
                                            "description": "Exclude rows from this agent to pull only other agents' feedback."},
                   "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 30},
                   "offset": {"type": "integer", "minimum": 0, "default": 0},
               }, read_only=True),
    _tool_spec("get_listening_sessions", "Analyze recent chronological listening sessions (combining measured local "
               "playback and NetEase recent snapshots without fabricating play durations), including in-session style "
               "transitions, skip_status, completion_ratio, and conservative confidence-tagged session context.", {
                   "since": {"type": "string", "description": "Unix timestamp or ISO-8601 start time."},
                   "until": {"type": "string", "description": "Unix timestamp or ISO-8601 end time."},
                   "gap_minutes": {"type": "integer", "minimum": 5, "maximum": 120, "default": 30},
                   "include_events": {"type": "boolean", "default": True},
                   "limit": {"type": "integer", "minimum": 1, "maximum": 30, "default": 10},
                   "offset": {"type": "integer", "minimum": 0, "default": 0},
               }, read_only=True),
    _tool_spec("get_candidate_relations", "Compute Top-K or full pairwise musical relations (same_artist, same_album, "
               "same_genre, same_subgenre, similar_mood, similar_features, similar_song_link, recording_version) and "
               "diversity/cluster/bridge summary for song_ids, a request_id, or a recommendation_batch_id.", {
                   "song_ids": {"type": "array", "items": {"type": "integer", "minimum": 1}, "minItems": 2, "maxItems": 40},
                   "request_id": {"type": "string", "maxLength": 80},
                   "recommendation_batch_id": {"type": "string", "maxLength": 80},
                   "top_k": {"type": "integer", "minimum": 1, "maximum": 20, "default": 5},
                   "full_matrix": {"type": "boolean", "default": False},
               }, read_only=True),
    _tool_spec("get_user_taste_profile", "Read the unified long-term, short-term, explicit & implicit user taste "
               "profile (4-layer stratified styles/moods/languages/decades/BPM, rising artists, learned preferences, "
               "recent sessions summary, and 11-metric offline evaluation + strategy variant comparison).", {
                   "top": {"type": "integer", "minimum": 1, "maximum": 30, "default": 10},
                   "include_sessions": {"type": "boolean", "default": True},
                   "include_offline_eval": {"type": "boolean", "default": True},
                   "include_recent_feedback": {"type": "boolean", "default": True},
               }, read_only=True),
    _tool_spec("save_recommendations", "Save explicitly selected song IDs to an owned playlist, skipping duplicates. "
               "Provide an existing playlist_id or a name to create a private playlist. Records neutral delivery "
               "exposure by default (deduped within 5 minutes) instead of prematurely inflating taste weights.", {
                   "song_ids": dict(_PLAYER_IDS, minItems=1), "playlist_id": {"type": "integer", "minimum": 1},
                   "name": {"type": "string", "maxLength": 100},
                   "endorse": {"type": "boolean", "default": False,
                               "description": "Set true only if the user already likes/endorses these songs (+0.6 save boost)."},
                   "track_impressions": {"type": "boolean", "default": True,
                                         "description": "Record saved tracks as delivered user exposures (default true)."},
                   "request_id": {"type": "string", "maxLength": 80,
                                  "description": "Optional recommend_music request_id linking saved songs to their exposure batch."},
                   "source_agent": {"type": "string", "maxLength": 60,
                                    "description": "Optional calling agent identifier (auto-detected from MCP/OAuth client if omitted)."},
               }, ("song_ids",)),
    {"name": "get_liked_songs", "description": "Get liked (red-heart) songs; by default includes track details. Use offset/limit to page.",
     "annotations": _RO_ANNOT,
     "inputSchema": {"type": "object", "properties": {"offset": {"type": "integer", "description": "Start offset (default 0)"}, "limit": {"type": "integer", "description": "Max songs (1-500, default 100)"}, "details": {"type": "boolean", "description": "Include title/artist/album (default true)"}}}},
    {"name": "account_status", "description": "Check whether the NetEase cookie is still logged in, and as which account.",
     "annotations": _RO_ANNOT,
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "get_listening_profile", "description": "Summarise listening taste: top artists, albums and songs this week and of all time.",
     "annotations": _RO_ANNOT,
     "inputSchema": {"type": "object", "properties": {"top": {"type": "integer", "description": "How many of each to list (1-30, default 10)"}}}},
    _tool_spec("get_listening_report", "Compare monthly or yearly listening, artist preference changes, repeats, "
               "known styles and daytime patterns. Separates NetEase's recent snapshot from measured host playback.", {
                   "period": {"type": "string", "enum": ["month", "year"], "default": "month"},
                   "date": {"type": "string", "description": "YYYY-MM for a month or YYYY for a year. Defaults to current."},
                   "source": {"type": "string", "enum": ["both", "netease_recent", "mcp_host"], "default": "both"},
                   "top": {"type": "integer", "minimum": 1, "maximum": 30, "default": 10},
               }, read_only=True),
    {"name": "get_song_comments", "description": "Read a song's hot comments (or the latest ones).",
     "annotations": _RO_ANNOT,
     "inputSchema": {"type": "object", "properties": {"song_id": {"type": "integer", "description": "Song ID"}, "hot": {"type": "boolean", "description": "true=hot comments (default), false=latest"}, "limit": {"type": "integer", "description": "Number of comments (1-50, default 10)"}}, "required": ["song_id"]}},
    {"name": "get_similar_songs", "description": "Find songs similar to a given song.",
     "annotations": _RO_ANNOT,
     "inputSchema": {"type": "object", "properties": {"song_id": {"type": "integer", "description": "Song ID"}}, "required": ["song_id"]}},
    {"name": "get_private_messages", "description": "List recent private-message conversations, or read the messages with one user.",
     "annotations": _RO_ANNOT,
     "inputSchema": {"type": "object", "properties": {"user_id": {"type": "integer", "description": "Other user's ID; omit to list conversations"}, "limit": {"type": "integer", "description": "Max items (1-100, default 20)"}}}},
    {"name": "send_private_message", "description": "Send a text private message to a NetEase user. Only send when the account owner asked for it.",
     "annotations": _WR_ANNOT,
     "inputSchema": {"type": "object", "properties": {"user_id": {"type": "integer", "description": "Recipient user ID"}, "text": {"type": "string", "description": "Message text (max 500 characters)"}}, "required": ["user_id", "text"]}},
    _tool_spec("search_users", "Search public NetEase user profiles by nickname.", _PAGE_SEARCH, ("query",), read_only=True),
    _tool_spec("search_playlists", "Search public NetEase playlists by keyword.", _PAGE_SEARCH, ("query",), read_only=True),
    _tool_spec("get_user_public_playlists", "List the public playlists visible for a NetEase user.", {
        "user_id": _SOCIAL_ID, "limit": {"type": "integer", "minimum": 1, "maximum": 100},
        "offset": {"type": "integer", "minimum": 0},
    }, ("user_id",), read_only=True),
    _tool_spec("follow_user", "Follow or unfollow a specific NetEase user.", {
        "user_id": _SOCIAL_ID, "follow": {"type": "boolean", "default": True},
    }, ("user_id",)),
    _tool_spec("follow_artist", "Follow or unfollow a specific NetEase artist.", {
        "artist_id": _SOCIAL_ID, "follow": {"type": "boolean", "default": True},
    }, ("artist_id",)),
    _tool_spec("subscribe_playlist", "Collect or uncollect a specific NetEase playlist.", {
        "playlist_id": _SOCIAL_ID, "subscribe": {"type": "boolean", "default": True},
    }, ("playlist_id",)),
    _tool_spec("share_music", "Send a song or playlist to one NetEase user via private message. "
               "Only send when the account owner explicitly asks.", {
                   **_SOCIAL_ITEM, "user_id": _SOCIAL_ID,
               }, ("resource_type", "resource_id", "user_id")),
    _tool_spec("post_comment", "Publish a comment on a NetEase song or playlist. "
               "Only publish the specified text and target when the account owner explicitly asks.",
               _SOCIAL_ITEM, ("resource_type", "resource_id", "text")),
    _tool_spec("run_music_workflow", "Discover unheard music by genre or seed, group liked songs, "
               "or generate a monthly/yearly listening report.", _WORKFLOW_SCHEMA, ("workflow",), read_only=False),
    _tool_spec("build_music_playlist", "Run a discovery or organize_likes workflow and save its output. "
               "Provide an existing owned playlist ID or a name to create a private playlist.", {
                   **_WORKFLOW_SCHEMA,
                   "workflow": {"type": "string", "enum": ["discover", "organize_likes"]},
                   "playlist_id": {"type": "integer", "minimum": 1},
                   "name": {"type": "string", "maxLength": 100},
                   "group": {"type": "string", "description": "Optional organize_likes group name from a preview."},
               }, ("workflow",)),
    _tool_spec("create_music_schedule", "Schedule a music workflow on the server. Optionally append the output "
               "to one existing playlist owned by the account. Requires the owner's explicit schedule request.", {
                   **_WORKFLOW_SCHEMA,
                   "cadence": {"type": "string", "enum": list(CADENCES), "default": "weekly"},
                   "start_at": {"type": "string", "format": "date-time", "description": "First run with timezone."},
                   "playlist_id": {"type": "integer", "minimum": 1},
               }, ("workflow",)),
    _tool_spec("list_music_schedules", "List scheduled music workflows for the active account.", read_only=True),
    _tool_spec("get_music_schedule", "Read a schedule's next run, last status and last result.",
               {"schedule_id": _SCHEDULE_ID_SCHEMA}, ("schedule_id",), read_only=True),
    _tool_spec("manage_music_schedule", "Pause, resume, run now, or remove one music schedule. "
               "Remove deletes its saved result along with the schedule.", {
                   "schedule_id": _SCHEDULE_ID_SCHEMA,
                   "action": {"type": "string", "enum": ["pause", "resume", "run", "remove"]},
               }, ("schedule_id", "action"), destructive=True),
]

TOOL_DISPATCH = {
    "search_song": search_song,
    "search_artist": search_artist,
    "play_music": play_music,
    "play_song": play_song,
    "get_app_playback_link": get_app_playback_link,
    "pause_song": lambda params: _targeted_player_action(params, "pause", True),
    "resume_song": lambda params: _targeted_player_action(params, "pause", False),
    "next_song": lambda params: _targeted_player_action(params, "step", 1),
    "previous_song": lambda params: _targeted_player_action(params, "step", -1),
    "stop_song": lambda params: _targeted_player_action(params, "stop"),
    "seek_song": seek_song,
    "set_volume": set_volume,
    "get_playback_state": lambda params: _targeted_player_action(params, "state"),
    "get_playback_queue": lambda params: _targeted_player_action(params, "queue_state"),
    "queue_songs": queue_songs,
    "set_playback_mode": set_playback_mode,
    "get_play_history": get_play_history,
    "get_recent_plays": get_recent_plays,
    "daily_recommend": daily_recommend,
    "list_my_playlists": list_my_playlists,
    "get_playlist_songs": get_playlist_songs,
    "get_private_radar": get_private_radar,
    "create_playlist": create_playlist,
    "add_to_playlist": add_to_playlist,
    "remove_from_playlist": remove_from_playlist,
    "like_song": like_song,
    "update_playlist_description": update_playlist_description,
    "reorder_playlist_tracks": reorder_playlist_tracks,
    "rename_playlist": rename_playlist,
    "update_playlist_cover": update_playlist_cover,
    "update_playlist_privacy": update_playlist_privacy,
    "delete_playlist": delete_playlist,
    "dedupe_playlist": dedupe_playlist,
    "move_playlist_tracks": move_playlist_tracks,
    "sort_playlist_tracks": sort_playlist_tracks,
    "merge_playlists": merge_playlists,
    "get_song_lyrics": get_song_lyrics,
    "get_timed_lyrics": get_timed_lyrics,
    "get_current_lyrics": get_current_lyrics,
    "search_lyrics": search_lyrics,
    "find_lyrics_by_theme": find_lyrics_by_theme,
    "get_song_url": get_song_url,
    "get_song_details": get_song_details,
    "get_artist_hot_songs": get_artist_hot_songs,
    "get_artist_details": get_artist_details,
    "get_artist_albums": get_artist_albums,
    "get_album_details": get_album_details,
    "get_album_songs": get_album_songs,
    "get_artist_similar": get_artist_similar,
    "get_personal_fm": get_personal_fm,
    "recommend_music": recommend_music,
    "record_recommendation_feedback": record_recommendation_feedback,
    "get_taste_memory": get_taste_memory,
    "get_candidate_evidence": get_candidate_evidence,
    "get_listening_evidence": get_listening_evidence,
    "get_recommendation_history": get_recommendation_history,
    "get_feedback_history": get_feedback_history,
    "get_listening_sessions": get_listening_sessions,
    "get_candidate_relations": get_candidate_relations,
    "get_user_taste_profile": get_user_taste_profile,
    "save_recommendations": save_recommendations,
    "get_liked_songs": get_liked_songs,
    "account_status": account_status,
    "get_listening_profile": get_listening_profile,
    "get_listening_report": get_listening_report,
    "get_song_comments": get_song_comments,
    "get_similar_songs": get_similar_songs,
    "get_private_messages": get_private_messages,
    "send_private_message": send_private_message,
    "search_users": search_users,
    "search_playlists": search_playlists,
    "get_user_public_playlists": get_user_public_playlists,
    "follow_user": follow_user,
    "follow_artist": follow_artist,
    "subscribe_playlist": subscribe_playlist,
    "share_music": share_music,
    "post_comment": post_comment,
    "run_music_workflow": run_music_workflow,
    "build_music_playlist": build_music_playlist,
    "create_music_schedule": create_music_schedule,
    "list_music_schedules": list_music_schedules,
    "get_music_schedule": get_music_schedule,
    "manage_music_schedule": manage_music_schedule,
}

# Tools that change the NetEase account, host playback or schedules.
WRITE_TOOLS = frozenset({
    "create_playlist", "add_to_playlist", "remove_from_playlist", "like_song",
    "update_playlist_description", "reorder_playlist_tracks", "rename_playlist",
    "delete_playlist", "dedupe_playlist", "move_playlist_tracks",
    "sort_playlist_tracks", "merge_playlists", "send_private_message",
    "update_playlist_cover", "update_playlist_privacy", "save_recommendations", "record_recommendation_feedback",
    "play_song", "pause_song", "resume_song", "next_song", "previous_song",
    "stop_song", "seek_song", "set_volume", "queue_songs", "set_playback_mode",
    "follow_user", "follow_artist", "subscribe_playlist", "share_music", "post_comment",
    "build_music_playlist", "create_music_schedule", "manage_music_schedule",
    # Optional extensions (loaded only when their env flag is on).
    "together_send_chat", "together_control", "together_queue_next", "together_leave",
})

# --- MCP protocol ---
# Streamable HTTP (POST /mcp) is the main transport. The older HTTP+SSE pair
# (GET /sse + POST /message) is kept for clients that still use it.
SUPPORTED_PROTOCOL_VERSIONS = ("2026-07-28", "2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
LATEST_PROTOCOL_VERSION = "2025-11-25"
MAX_BODY_BYTES = 1 << 20

_sessions = {}          # Mcp-Session-Id -> {"version": str, "created": float, "agent": str | None}
_sse_sessions = {}      # legacy sessionId -> queue.Queue of outgoing messages
_sse_session_meta = {}  # legacy sessionId -> {"agent": str | None}
_sessions_lock = threading.Lock()

def _extract_init_client_name(payload):
    """Extract normalized clientInfo.name from an initialize JSON-RPC message (or batch)."""
    messages = payload if isinstance(payload, list) else [payload]
    for msg in messages:
        if isinstance(msg, dict) and msg.get("method") == "initialize":
            params = msg.get("params")
            if isinstance(params, dict):
                info = params.get("clientInfo")
                if isinstance(info, dict):
                    agent = normalize_agent_name(info.get("name"))
                    if agent:
                        return agent
    return None

def _rpc_error(req_id, code, message):
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}

def negotiate_version(requested):
    return requested if requested in SUPPORTED_PROTOCOL_VERSIONS else LATEST_PROTOCOL_VERSION

_PLAYBACK_ARTWORK_TOOLS = frozenset({
    "play_song", "get_app_playback_link", "next_song", "previous_song", "get_playback_state",
})

def _principal_key(auth):
    """Stable caller identity for session isolation across OAuth token refreshes."""
    if not isinstance(auth, dict):
        return None
    kind = str(auth.get("kind") or "")
    if kind == "oauth":
        cid = _object(auth.get("claims")).get("client_id")
        return ("oauth", str(cid or ""))
    return (kind, "")

def _should_record_play_audition(result_obj, call_args):
    target_used = _object(result_obj).get("target") or _object(call_args).get("target")
    status_used = _object(result_obj).get("status")
    return (target_used != "ios"
            and not _object(call_args).get("start_paused")
            and status_used not in ("awaiting_user", "paused", "stopped"))
def _playback_cover_content(track):
    url = track.get("cover_url")
    if not url:
        return None
    try:
        image, _, content_type = read_image(_CORE_REF, None, url.partition("?")[0] + "?param=256y256", timeout=3)
    except CoverError:
        return None
    return {"type": "image", "data": base64.b64encode(image).decode("ascii"), "mimeType": content_type}

def call_tool(name, arguments, auth=None):
    """Run one tool and wrap its dict result as MCP tool content."""
    denied = tool_permission_error(name, auth)
    if denied:
        return {"content": [{"type": "text", "text": json.dumps({"error": denied}, ensure_ascii=False)}],
                "isError": True}
    handler = TOOL_DISPATCH[name]
    caller_agent = normalize_agent_name((auth or {}).get("agent")) if isinstance(auth, dict) else None
    call_args = arguments
    if caller_agent and isinstance(arguments, dict):
        if name in ("recommend_music", "record_recommendation_feedback", "save_recommendations"):
            if not arguments.get("source_agent"):
                call_args = dict(arguments, source_agent=caller_agent)
        elif name in ("run_music_workflow", "build_music_playlist"):
            opts = arguments.get("options")
            if arguments.get("workflow") == "discover" and (
                opts is None or (isinstance(opts, dict) and not opts.get("source_agent"))
            ):
                call_args = dict(arguments, options={**(opts or {}), "source_agent": caller_agent})
    logger.info(f"Tool call: {name}")
    if REMOTE_PLAYBACK is not None and is_playback_call(name, call_args):
        try:
            bridged = REMOTE_PLAYBACK.call(name, call_args)
        except BridgeError as error:
            payload = {"target": call_args.get("target", "macos"), "playback_host": "paired_mac",
                       "error": str(error)}
            return {"isError": True, "content": [{"type": "text", "text": json.dumps(payload)}]}
        if name == "play_song" and not bridged.get("isError"):
            sc = _object(bridged.get("structuredContent"))
            if _should_record_play_audition(sc, call_args):
                played = _object(sc.get("track")).get("song_id")
                if played is not None:
                    _record_implicit_action(_CORE_REF, "audition", [played], source_agent=caller_agent)
        return bridged
    try:
        if name in ("recommend_music", "run_music_workflow"):
            can_write_fb = tool_permission_error("record_recommendation_feedback", auth) is None
            tool_result = handler(call_args, allow_feedback_write=can_write_fb)
        else:
            tool_result = handler(call_args)
    except Exception as e:
        logger.error("Tool error [%s]: %s", name, type(e).__name__)
        return {
            "content": [{"type": "text", "text": json.dumps({"error": f"Internal error while running {name}"}, ensure_ascii=False)}],
            "isError": True,
        }
    result = {"content": [{"type": "text", "text": json.dumps(tool_result, ensure_ascii=False, separators=(",", ":"))}]}
    if isinstance(tool_result, dict) and "error" in tool_result:
        result["isError"] = True
    elif name in _PLAYBACK_ARTWORK_TOOLS:
        result["structuredContent"] = tool_result
        cover = _playback_cover_content(_object(tool_result.get("track")))
        if cover:
            result["content"].append(cover)
        if name == "play_song" and _should_record_play_audition(tool_result, call_args):
            played = _object(tool_result.get("track")).get("song_id")
            if played is not None:
                _record_implicit_action(_CORE_REF, "audition", [played], source_agent=caller_agent)
    return result

def handle_rpc(message, auth=None):
    """Handle one JSON-RPC message. Returns the response dict, or None for notifications/responses."""
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
        return _rpc_error(None, -32600, "Invalid Request")
    if "method" not in message:
        return None  # a response to something we never asked; nothing to answer
    method, req_id = message.get("method"), message.get("id")
    if "id" not in message:
        return None  # notification (notifications/initialized, notifications/cancelled, ...)
    params = message.get("params", {})
    if params is None:
        params = {}
    if not isinstance(params, dict):
        return _rpc_error(req_id, -32602, "params must be an object")
    if method == "initialize":
        mac_target = ("the paired Mac (Mac app and mpv fallback require that Mac to be online and connected) "
                      if REMOTE_PLAYBACK is not None else "the Mac running this server ")
        result = {"protocolVersion": negotiate_version(params.get("protocolVersion")),
                  "capabilities": {"tools": {"listChanged": False}, "resources": {}},
                  "serverInfo": {"name": "netease-music-studio", "version": VERSION},
                  "instructions": (
                      "Read the user's NetEase Cloud Music account: playlists, listening history, "
                      "liked songs, Private Radar, recommendations, lyrics and playable URLs. "
                      "For personalized discovery, treat MCP as your music decision-data engine: call "
                      "recommend_music (with evidence_level='compact'|'standard'|'verbose', plus optional "
                      "styles, moods, tempo, tempo_range, decades, languages, focus_artists, avoid_artists, "
                      "exclude_recent_exposures, novelty, wildcard_slots, seed_song_ids, or verified llm_candidates), "
                      "inspect each candidate's structured evidence (retrieval_evidence, listening_evidence, "
                      "provenance-tagged music_features, preference_evidence, exposure_history, relations) and "
                      "decision_context before re-ranking or curating final playlists. Query deeper details on demand "
                      "via get_candidate_evidence, get_listening_evidence, get_candidate_relations, "
                      "get_listening_sessions, get_recommendation_history, get_feedback_history, and "
                      "get_user_taste_profile. All connected agents (ChatGPT, Claude, Codex, Gemini, Dot, Muse, etc.) "
                      "share one unified per-account taste memory and feedback ledger: check get_taste_memory or "
                      "decision_context.shared_memory_sync (and get_feedback_history with since_feedback_id / "
                      "exclude_source_agent) before curating or backfilling so feedback logged by another agent is "
                      "respected without double-counting. Keep track_impressions=false during tests or multi-pass "
                      "candidate gathering, log final delivered picks with action='delivered'|'impression', and sync "
                      "all user ratings immediately via record_recommendation_feedback (linking request_id/impression_id, "
                      "passing source_agent when distinct from your MCP client name, and using scope='song'|'vibe'|'full'). "
                      "Playback defaults to the official NetEase Music app on " + mac_target +
                      "with mpv (mcp_host) as automatic fallback when the Mac app is unavailable or "
                      "when mpv-only options (queue_song_ids, non-standard level, start_paused, "
                      "queue_songs) are used. Omit target on play_song and follow-up controls "
                      "(pause, resume, next, seek, volume, state, lyrics) so MCP uses the Mac app "
                      "first and automatically follows mpv if fallback is active; pass explicit "
                      "target=macos only to require the Mac app without fallback, or target=mcp_host "
                      "to force mpv. For either player, use track.cover_url to show official "
                      "artwork when available instead of searching for an image. Do not report a command "
                      "as confirmed when its status is dispatched. "
                      "For the user's iPhone, call get_app_playback_link for the plugin's inline card. "
                      "Use its button when the card is visible; otherwise present url unchanged as "
                      "'Open in NetEase Music', with web_url only as a browser fallback. When the intended "
                      "device is unclear, ask rather than "
                      "guessing the device from request metadata. Do not start host playback for an "
                      "iPhone request or claim native playback from a link or a dispatch receipt. "
                      "Write tools require the netease.write scope and should only be used when "
                      "the account owner explicitly asks."
                  )}
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        can_write_fb = tool_allowed("record_recommendation_feedback", auth)
        visible_tools = []
        for tool in TOOLS:
            if not tool_allowed(tool["name"], auth):
                continue
            if not can_write_fb and tool["name"] in ("recommend_music", "run_music_workflow"):
                visible_tools.append(dict(tool, annotations=_RO_ANNOT))
            else:
                visible_tools.append(tool)
        result = {"tools": visible_tools}
    elif method == "resources/list":
        result = {"resources": [WIDGET_RESOURCE]}
    elif method == "resources/templates/list":
        result = {"resourceTemplates": []}
    elif method == "resources/read":
        uri = params.get("uri")
        if not isinstance(uri, str):
            return _rpc_error(req_id, -32602, "uri must be a string")
        if uri != WIDGET_RESOURCE["uri"]:
            return _rpc_error(req_id, -32002, "Resource not found")
        try:
            result = {"contents": [read_widget(PUBLIC_URL)]}
        except (OSError, UnicodeError):
            logger.error("Could not read the bundled iPhone playback widget")
            return _rpc_error(req_id, -32603, "Playback widget unavailable")
    elif method == "tools/call":
        name = params.get("name", "")
        arguments = params.get("arguments", {})
        if arguments is None:
            arguments = {}
        if not isinstance(name, str):
            return _rpc_error(req_id, -32602, "tool name must be a string")
        if not isinstance(arguments, dict):
            return _rpc_error(req_id, -32602, "arguments must be an object")
        if name not in TOOL_DISPATCH:
            return _rpc_error(req_id, -32602, f"Unknown tool: {name}")
        denied = tool_permission_error(name, auth)
        if denied:
            return {"jsonrpc": "2.0", "id": req_id, "result": {
                "content": [{"type": "text", "text": json.dumps({"error": denied}, ensure_ascii=False)}],
                "isError": True}}
        result = call_tool(name, arguments, auth)
    else:
        return _rpc_error(req_id, -32601, f"Method not found: {method}")
    return {"jsonrpc": "2.0", "id": req_id, "result": result}

MAX_BATCH_SIZE = 32
MAX_SSE_SESSIONS = 32
MAX_SSE_QUEUE = 64

def handle_payload(payload, auth=None):
    """A single message or a batch. Returns (response or None, negotiated version if it held an initialize)."""
    if isinstance(payload, list):
        if not payload:
            return _rpc_error(None, -32600, "Empty batch"), None
        if len(payload) > MAX_BATCH_SIZE:
            return _rpc_error(None, -32600, f"Batch exceeds maximum size ({MAX_BATCH_SIZE})"), None
    messages = payload if isinstance(payload, list) else [payload]
    init_version = None
    responses = []
    for message in messages:
        response = handle_rpc(message, auth)
        if response is not None:
            responses.append(response)
            if "result" in response and message.get("method") == "initialize":
                init_version = response["result"]["protocolVersion"]
    if not responses:
        return None, init_version
    return (responses if isinstance(payload, list) else responses[0]), init_version

def _parse_http_origin(origin):
    """Parse an HTTP(S) Origin header into (scheme, host_lower, port), or None."""
    if not isinstance(origin, str) or not origin or not origin.isascii():
        return None
    if any(ord(ch) <= 0x20 or ord(ch) == 0x7f for ch in origin):
        return None
    try:
        parsed = urllib.parse.urlsplit(origin)
        port = parsed.port
    except ValueError:
        return None
    if (parsed.scheme not in ('http', 'https') or not parsed.hostname
            or parsed.username is not None or parsed.password is not None
            or parsed.path or parsed.query or parsed.fragment
            or '?' in origin or '#' in origin or parsed.netloc.endswith(':')):
        return None
    if port is not None and not 1 <= port <= 65535:
        return None
    resolved_port = port if port is not None else (443 if parsed.scheme == 'https' else 80)
    return parsed.scheme, parsed.hostname.lower(), resolved_port

def origin_allowed(origin):
    """No Origin header = not a browser (allowed). Browsers: localhost or MCP_ALLOWED_ORIGINS only,
    so a random web page cannot drive the logged-in account (DNS rebinding / CSRF)."""
    if not origin:
        return True
    cleaned = origin.rstrip('/')
    parsed = _parse_http_origin(cleaned)
    if parsed is None:
        return False
    if cleaned in ALLOWED_ORIGINS or '*' in ALLOWED_ORIGINS:
        return True
    return parsed[1] in ('localhost', '127.0.0.1', '::1')

def authenticate(header):
    """Return an auth context for a Bearer header, or None.

    - static MCP_AUTH_TOKEN / MCP_ACCESS_TOKEN: full access (legacy/CLI)
    - OAuth access token: scopes from the token
    - no auth configured at all: anonymous full access (local development only)
    """
    if not AUTH_TOKEN and not OAUTH:
        return {"kind": "anonymous", "scopes": list(DEFAULT_SCOPES)}
    scheme, _, supplied = (header or '').partition(' ')
    supplied = supplied.strip()
    if scheme.lower() == 'bearer' and supplied:
        if AUTH_TOKEN and hmac.compare_digest(supplied.encode(), AUTH_TOKEN.encode()):
            return {"kind": "static", "scopes": list(DEFAULT_SCOPES)}
        if OAUTH:
            claims = OAUTH.access_claims(supplied)
            if claims is not None:
                client_claims = OAUTH.verify_client(claims.get("client_id"))
                client_name = client_claims.get("client_name") if isinstance(client_claims, dict) else None
                agent = normalize_agent_name(client_name)
                ctx = {"kind": "oauth", "claims": claims,
                       "scopes": sorted(scope_set(claims.get("scope")))}
                if agent:
                    ctx["agent"] = agent
                return ctx
    return None

def token_ok(header):
    return authenticate(header) is not None

def tool_permission_error(name, auth):
    """Why a tool may not be called, or None."""
    if READ_ONLY and name in WRITE_TOOLS:
        return "Server is in read-only mode (MCP_READ_ONLY=true)"
    if auth and auth.get("kind") == "oauth" and name in WRITE_TOOLS:
        if WRITE_SCOPE not in set(auth.get("scopes") or []):
            return f"{WRITE_SCOPE} scope is required for this tool"
    return None

def tool_allowed(name, auth):
    return tool_permission_error(name, auth) is None

class MCPHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'
    timeout = 30

    # -- plumbing --
    def _cors(self):
        origin = self.headers.get('Origin')
        if origin and origin_allowed(origin):
            self.send_header('Access-Control-Allow-Origin', origin)
            self.send_header('Vary', 'Origin')
            self.send_header('Access-Control-Allow-Methods', 'GET, POST, DELETE, OPTIONS')
            self.send_header('Access-Control-Allow-Headers',
                             'Content-Type, Authorization, Mcp-Session-Id, MCP-Protocol-Version, Last-Event-ID, X-MCP-Agent')
            self.send_header('Access-Control-Expose-Headers', 'Mcp-Session-Id, WWW-Authenticate')

    def _send(self, status, data=None, headers=None):
        body = b'' if data is None else json.dumps(data, ensure_ascii=False).encode()
        if status >= 400:
            # The request body may be unread; do not let it leak into a next keep-alive request.
            self.close_connection = True
        try:
            self.send_response(status)
            self._cors()
            has_cc = False
            for k, v in (headers or {}).items():
                if k.lower() == 'cache-control':
                    has_cc = True
                self.send_header(k, v)
            if not has_cc:
                self.send_header('Cache-Control', 'no-store')
            if data is not None:
                self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(body)))
            if self.close_connection:
                self.send_header('Connection', 'close')
            self.end_headers()
            if body and self.command != 'HEAD':
                self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, TimeoutError, OSError):
            self.close_connection = True

    def _send_html(self, content, status=200, csp=None, headers=None, referrer_policy='no-referrer'):
        body = content.encode('utf-8')
        if status >= 400:
            self.close_connection = True
        self.send_response(status)
        self._cors()
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Referrer-Policy', referrer_policy)
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Content-Security-Policy', csp or (
            "default-src 'none'; img-src data:; style-src 'unsafe-inline'; "
            "connect-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'"))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        if self.close_connection:
            self.send_header('Connection', 'close')
        self.end_headers()
        if body and self.command != 'HEAD':
            self.wfile.write(body)

    def _send_redirect(self, location, status=302, headers=None):
        self.send_response(status)
        self.send_header('Location', location)
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Referrer-Policy', 'no-referrer')
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.send_header('Content-Length', '0')
        if self.close_connection:
            self.send_header('Connection', 'close')
        self.end_headers()

    _TRUSTED_PROXY_NETS = (
        ipaddress.ip_network("127.0.0.0/8"),
        ipaddress.ip_network("10.0.0.0/8"),
        ipaddress.ip_network("172.16.0.0/12"),
        ipaddress.ip_network("192.168.0.0/16"),
        ipaddress.ip_network("::1/128"),
        ipaddress.ip_network("fc00::/7"),
    )

    def _peer_is_trusted_proxy(self):
        if not TRUST_PROXY:
            return False
        raw_peer = str(self.client_address[0]).split('%', 1)[0]
        try:
            addr = ipaddress.ip_address(raw_peer)
            if addr.version == 6 and addr.ipv4_mapped is not None:
                addr = addr.ipv4_mapped
            return any(addr in net for net in self._TRUSTED_PROXY_NETS)
        except ValueError:
            return False

    def _client_address(self):
        address = self.client_address[0]
        if self._peer_is_trusted_proxy():
            # The rightmost entry across all X-Forwarded-For header lines is appended
            # by the nearest trusted proxy; earlier entries are caller-controlled.
            entries = [
                part.strip()
                for raw in (self.headers.get_all('X-Forwarded-For') or ())
                for part in raw.split(',')
                if part.strip()
            ]
            if entries:
                address = entries[-1][:64]
        return address

    def _is_https_request(self):
        if PUBLIC_URL.startswith('https://'):
            return True
        if self._peer_is_trusted_proxy():
            protos = [
                part.strip().lower()
                for raw in (self.headers.get_all('X-Forwarded-Proto') or ())
                for part in raw.split(',')
                if part.strip()
            ]
            if protos and protos[-1] == 'https':
                return True
        return False

    def _host_allowed(self):
        """Validate Host framing and reject DNS-rebound Host headers."""
        host_headers = self.headers.get_all('Host') or []
        if len(host_headers) > 1:
            return False
        host_hdr = (host_headers[0] if host_headers else '').strip()
        if not host_hdr:
            return getattr(self, 'request_version', '') != 'HTTP/1.1'
        parsed = _parse_http_origin(f"http://{host_hdr}")
        if parsed is None:
            return False
        if not _loopback_bind() and not PUBLIC_URL:
            return True
        hostname = parsed[1]
        if hostname in ('localhost', '127.0.0.1', '::1'):
            return True
        if PUBLIC_URL:
            try:
                pub = _parse_http_origin(normalize_public_url(PUBLIC_URL))
            except ValueError:
                pub = _parse_http_origin(PUBLIC_URL.rstrip('/'))
            if pub is not None and hostname == pub[1]:
                return True
        if TRUST_PROXY:
            for allowed in ALLOWED_ORIGINS:
                ap = _parse_http_origin(allowed)
                if ap is not None and hostname == ap[1]:
                    return True
        return False

    def _login_origin_allowed(self):
        fetch_site = (self.headers.get('Sec-Fetch-Site') or '').strip().lower()
        if fetch_site not in ('', 'same-origin', 'none'):
            return False
        origin = self.headers.get('Origin')
        if not origin:
            return self._host_allowed()
        if origin.strip().lower() == 'null':
            # Browsers send Origin: null on same-origin form POSTs under no-referrer
            # policies or privacy extensions, while attesting Sec-Fetch-Site: same-origin.
            return fetch_site == 'same-origin' and self._host_allowed()
        parsed_origin = _parse_http_origin(origin.rstrip('/'))
        if parsed_origin is None:
            return False
        is_https = self._is_https_request()
        pub = None
        if PUBLIC_URL:
            try:
                pub = _parse_http_origin(normalize_public_url(PUBLIC_URL))
            except ValueError:
                pub = _parse_http_origin(PUBLIC_URL.rstrip('/'))
            if pub is not None and parsed_origin == pub:
                return True
        host = (self.headers.get('Host') or '').strip()
        if host and self._host_allowed():
            host_origin = _parse_http_origin(f"{parsed_origin[0]}://{host}")
            if host_origin is not None and parsed_origin == host_origin:
                if host_origin[1] in ('localhost', '127.0.0.1', '::1'):
                    return True
                if pub is None and (parsed_origin[0] == 'https' or not is_https):
                    return True
        return False

    def _close_if_unexpected_body(self):
        """Close keep-alive if a bodyless request (GET/HEAD/OPTIONS/DELETE) carries body framing."""
        cl_headers = self.headers.get_all('Content-Length') or []
        te_headers = self.headers.get_all('Transfer-Encoding') or []
        if te_headers or any(val.strip() != '0' for val in cl_headers):
            self.close_connection = True

    def _path(self):
        return urllib.parse.urlsplit(self.path).path.rstrip('/') or '/'

    def _guard(self):
        """Host + Origin + auth checks shared by every MCP route. Returns True if the request may go on."""
        self.auth_context = None
        if not self._host_allowed():
            logger.warning("Rejected %s %r: Host not allowed (host=%r)",
                           self.command, self._path()[:120], (self.headers.get('Host') or '')[:120])
            self._send(403, {"error": "Host not allowed"})
            return False
        if not origin_allowed(self.headers.get('Origin')):
            logger.warning("Rejected %s %r: Origin not allowed (origin=%r)",
                           self.command, self._path()[:120], (self.headers.get('Origin') or '')[:120])
            self._send(403, {"error": "Origin not allowed"})
            return False
        context = authenticate(self.headers.get('Authorization'))
        if context is None:
            headers = {'WWW-Authenticate': 'Bearer'}
            if OAUTH:
                headers['WWW-Authenticate'] = (
                    f'Bearer resource_metadata="{OAUTH.resource_metadata_url}", '
                    f'scope="{OAUTH.scope_string}"'
                )
            logger.info("Unauthorized %s %r (has_auth=%s)",
                        self.command, self._path()[:120], bool(self.headers.get('Authorization')))
            self._send(401, {"error": "Unauthorized"}, headers)
            return False
        self.auth_context = context
        return True

    def _read_chunked_body(self, limit):
        chunks = bytearray()
        chunk_count = 0
        raw_bytes = 0
        max_raw = limit + 131072
        while True:
            chunk_count += 1
            if chunk_count > 4096:
                return None, 400, "Too many chunks"
            line = self.rfile.readline(4096)
            raw_bytes += len(line)
            if raw_bytes > max_raw:
                return None, 413, "Chunked framing too large"
            if not line or not line.endswith(b'\n'):
                return None, 400, "Malformed chunked request"
            size_token = line.rstrip(b'\r\n').split(b';', 1)[0].strip()
            if not size_token or len(size_token) > 16 or not all(
                    c in b'0123456789abcdefABCDEF' for c in size_token):
                return None, 400, "Malformed chunk size"
            size = int(size_token, 16)
            if size == 0:
                for _ in range(32):
                    trailer = self.rfile.readline(4096)
                    if not trailer or not trailer.endswith(b'\n'):
                        return None, 400, "Malformed chunk trailer"
                    if trailer in (b'\r\n', b'\n'):
                        return bytes(chunks), None, None
                return None, 400, "Too many chunk trailers"
            if len(chunks) + size > limit:
                return None, 413, "Body too large"
            part = self.rfile.read(size)
            raw_bytes += len(part)
            if len(part) != size:
                return None, 400, "Incomplete chunk body"
            crlf = self.rfile.readline(4)
            raw_bytes += len(crlf)
            if crlf not in (b'\r\n', b'\n'):
                return None, 400, "Malformed chunk terminator"
            chunks += part

    def _read_body(self, limit):
        """Read an HTTP request body safely (bounded Content-Length or chunked TE)."""
        te_headers = self.headers.get_all('Transfer-Encoding') or []
        cl_headers = self.headers.get_all('Content-Length') or []
        if te_headers and cl_headers:
            self.close_connection = True
            return None, 400, "Conflicting Content-Length and Transfer-Encoding"
        if te_headers:
            tokens = [t.strip().lower() for h in te_headers for t in h.split(',') if t.strip()]
            if tokens != ['chunked']:
                self.close_connection = True
                return None, 501, "Unsupported Transfer-Encoding"
            try:
                data, status, msg = self._read_chunked_body(limit)
            except (TimeoutError, ConnectionResetError, BrokenPipeError, OSError):
                self.close_connection = True
                return None, 408, "Request body read timed out"
            if status is not None:
                self.close_connection = True
            return data, status, msg
        if not cl_headers:
            if self.command in ('POST', 'PUT', 'PATCH'):
                # A body without framing cannot be safely delimited. Close the
                # connection so any trailing bytes are never parsed as a new request.
                self.close_connection = True
            return b'', None, None
        lengths = set()
        for raw_cl in cl_headers:
            for item in raw_cl.split(','):
                text = item.strip()
                if not text or not text.isascii() or not text.isdigit() or len(text) > 16:
                    self.close_connection = True
                    return None, 400, "Invalid Content-Length"
                lengths.add(int(text))
        if len(lengths) != 1:
            self.close_connection = True
            return None, 400, "Conflicting Content-Length headers"
        length = next(iter(lengths))
        if length > limit:
            self.close_connection = True
            return None, 413, "Body too large"
        if length == 0:
            return b'', None, None
        try:
            data = self.rfile.read(length)
        except (TimeoutError, ConnectionResetError, BrokenPipeError, OSError):
            self.close_connection = True
            return None, 408, "Request body read timed out"
        if len(data) != length:
            self.close_connection = True
            return None, 400, "Incomplete request body"
        return data, None, None

    def _read_json(self):
        data, status, msg = self._read_body(MAX_BODY_BYTES)
        if status is not None:
            self._send(status, _rpc_error(None, -32600, msg))
            return None, False
        if not data:
            self._send(400, _rpc_error(None, -32600, "Empty request body"))
            return None, False
        try:
            return json.loads(data or b'null'), True
        except (ValueError, RecursionError):
            self._send(400, _rpc_error(None, -32700, "Parse error"))
            return None, False

    def _read_json_body(self, limit=65536):
        data, status, _ = self._read_body(limit)
        if status is not None or not data:
            return None
        try:
            return json.loads(data)
        except (ValueError, RecursionError):
            return None

    def _read_optional_json_body(self, limit=4096):
        """Consume an optional JSON object body so keep-alive connections stay in sync."""
        data, status, msg = self._read_body(limit)
        if status is not None:
            self._send(status, {"error": msg}, {'Cache-Control': 'no-store'})
            return False
        if not data:
            return True
        try:
            parsed = json.loads(data)
        except (ValueError, RecursionError):
            self._send(400, {"error": "Invalid JSON body"}, {'Cache-Control': 'no-store'})
            return False
        if not isinstance(parsed, dict):
            self._send(400, {"error": "JSON object required"}, {'Cache-Control': 'no-store'})
            return False
        return True

    def _read_form_body(self, limit=65536, *, reject_duplicates=False):
        data, status, _ = self._read_body(limit)
        if status is not None:
            return None
        try:
            raw = data.decode('utf-8')
        except UnicodeDecodeError:
            return None
        try:
            parsed = urllib.parse.parse_qs(raw, keep_blank_values=True, max_num_fields=64)
        except ValueError:
            return None
        if reject_duplicates and any(len(values) > 1 for values in parsed.values()):
            return None
        return {key: values[-1] for key, values in parsed.items()}

    # -- routes --
    def do_OPTIONS(self):
        self._close_if_unexpected_body()
        if not self._host_allowed():
            return self._send(403, {"error": "Host not allowed"})
        self._send(204 if origin_allowed(self.headers.get('Origin')) else 403)

    def _query(self):
        try:
            parsed = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query, max_num_fields=64)
        except ValueError:
            return {}
        return {key: values[-1] for key, values in parsed.items()}

    def _oauth_query(self):
        try:
            parsed = urllib.parse.parse_qs(
                urllib.parse.urlsplit(self.path).query, keep_blank_values=True, max_num_fields=64,
            )
        except ValueError:
            return None
        if any(len(values) > 1 for values in parsed.values()):
            return None
        return {key: values[-1] for key, values in parsed.items()}

    def do_GET(self):
        self._close_if_unexpected_body()
        path = self._path()
        if path == '/health':
            return self._send(200, {"status": "ok", "tools": len(TOOLS), "version": VERSION,
                                    "read_only": READ_ONLY, "oauth": bool(OAUTH)})
        if OAUTH and path in {
            '/.well-known/oauth-protected-resource',
            '/.well-known/oauth-protected-resource/mcp',
        }:
            return self._send(200, OAUTH.protected_resource_metadata(),
                              {'Cache-Control': 'no-store'})
        if OAUTH and path in {'/.well-known/oauth-authorization-server',
                              '/.well-known/openid-configuration'}:
            return self._send(200, OAUTH.authorization_server_metadata(),
                              {'Cache-Control': 'no-store'})
        if OAUTH and path == '/authorize':
            if not self._host_allowed():
                return self._send(403, {"error": "Host not allowed"})
            return self._handle_authorize_page()
        if path == '/login':
            if not self._host_allowed():
                return self._send(403, {"error": "Host not allowed"})
            return self._handle_login_page()
        if path.startswith('/stream/'):
            return self._handle_stream(head=False)
        if path == '/player':
            return self._handle_player()
        if not self._guard():
            return
        if path == '/mcp':
            # This server never pushes unrequested messages, so it offers no GET stream.
            return self._send(405, {"error": "Method not allowed"}, {'Allow': 'POST, DELETE'})
        if path == '/sse':
            return self._handle_sse()
        self._send(404, {"error": "Not found"})

    def do_HEAD(self):
        self._close_if_unexpected_body()
        path = self._path()
        if path == '/health':
            return self._send(200, {"status": "ok", "tools": len(TOOLS), "version": VERSION,
                                    "read_only": READ_ONLY, "oauth": bool(OAUTH)})
        if path.startswith('/stream/'):
            return self._handle_stream(head=True)
        self._send(405, {"error": "Method not allowed"}, {'Allow': 'GET'})

    def do_DELETE(self):
        self._close_if_unexpected_body()
        if not self._guard():
            return
        if self._path() != '/mcp':
            return self._send(404, {"error": "Not found"})
        sid = self.headers.get('Mcp-Session-Id')
        caller_principal = _principal_key(self.auth_context)
        known = False
        if sid:
            with _sessions_lock:
                sess = _sessions.get(sid)
                if sess is not None:
                    sess_principal = sess.get("principal")
                    if sess_principal is None or sess_principal == caller_principal:
                        _sessions.pop(sid, None)
                        known = True
        self._send(204 if known else 404)

    def _request_auth_context(self, session_agent=None):
        base = getattr(self, 'auth_context', None)
        if base is None:
            return None
        ctx = dict(base)
        hdr_agent = normalize_agent_name(self.headers.get('X-MCP-Agent'))
        resolved = hdr_agent or normalize_agent_name(session_agent) or ctx.get("agent")
        if resolved:
            ctx["agent"] = resolved
        return ctx

    def do_POST(self):
        path = self._path()
        if OAUTH and path in ('/register', '/authorize', '/token'):
            if not self._host_allowed():
                return self._send(403, {"error": "Host not allowed"})
        elif path.startswith('/login'):
            if not self._host_allowed():
                return self._send(403, {"error": "Host not allowed"})
        if OAUTH and path == '/register':
            return self._handle_register()
        if OAUTH and path == '/authorize':
            return self._handle_authorize_submit()
        if OAUTH and path == '/token':
            return self._handle_token()
        if path == '/login':
            return self._handle_login_submit()
        if path == '/login/qr':
            return self._handle_login_qr()
        if path == '/login/qr/poll':
            return self._handle_login_qr_poll()
        if path == '/login/refresh':
            return self._handle_login_refresh()
        if path == '/login/logout':
            return self._handle_login_logout()
        if path not in ('/mcp', '/message'):
            return self._send(404, {"error": "Not found"})
        if not self._guard():
            return
        if path == '/message':
            return self._handle_legacy_post()
        version = self.headers.get('MCP-Protocol-Version')
        if version and version not in SUPPORTED_PROTOCOL_VERSIONS:
            logger.warning("Rejected POST /mcp: unsupported MCP-Protocol-Version=%r", version[:64])
            return self._send(400, _rpc_error(None, -32600, f"Unsupported MCP-Protocol-Version: {version}"))
        sid = self.headers.get('Mcp-Session-Id')
        session_agent = None
        caller_principal = _principal_key(self.auth_context)
        if sid:
            with _sessions_lock:
                sess = _sessions.get(sid)
            if sess is None:
                logger.info("POST /mcp unknown session -> 404")
                return self._send(404, _rpc_error(None, -32001, "Session not found"))
            sess_principal = sess.get("principal")
            if sess_principal is not None and sess_principal != caller_principal:
                logger.warning("POST /mcp session principal mismatch -> 404")
                return self._send(404, _rpc_error(None, -32001, "Session not found"))
            session_agent = sess.get("agent")
        payload, ok = self._read_json()
        if not ok:
            return
        init_agent = _extract_init_client_name(payload)
        req_auth = self._request_auth_context(init_agent or session_agent)
        response, init_version = handle_payload(payload, req_auth)
        headers = {}
        if init_version:
            new_sid = str(uuid.uuid4())
            stored_agent = (req_auth or {}).get("agent")
            with _sessions_lock:
                _sessions[new_sid] = {
                    "version": init_version,
                    "created": time.time(),
                    "agent": stored_agent,
                    "principal": _principal_key(req_auth),
                }
                if len(_sessions) > 1000:  # forget the oldest; that client just re-initializes
                    _sessions.pop(next(iter(_sessions)))
            headers['Mcp-Session-Id'] = new_sid
        if response is None:
            return self._send(202, None, headers)
        self._send(200, response, headers)

    # -- OAuth routes --
    # Omit form-action on /authorize: Chromium enforces form-action across HTTP
    # redirects, so form-action 'self' blocks the OAuth 302 back to redirect_uri.
    _AUTHORIZE_CSP = "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; frame-ancestors 'none'"

    def _oauth_error(self, exc):
        logger.warning("OAuth %s %r -> %s %s: %s",
                       self.command, self._path()[:120], exc.status, exc.error, exc.description)
        self._send(exc.status, {"error": exc.error, "error_description": exc.description},
                   {'Cache-Control': 'no-store', 'Pragma': 'no-cache'})

    def _handle_authorize_page(self):
        params = self._oauth_query()
        if params is None:
            return self._send_html(OAUTH.authorization_page({}, "duplicate or excessive OAuth parameters"), 400)
        try:
            OAUTH.validate_authorization_request(params)
        except OAuthError as exc:
            logger.warning("OAuth GET /authorize -> 400 %s: %s", exc.error, exc.description)
            return self._send_html(OAUTH.authorization_page(params, exc.description), 400)
        logger.info("OAuth GET /authorize -> 200")
        self._send_html(OAUTH.authorization_page(params), csp=self._AUTHORIZE_CSP,
                        referrer_policy='same-origin')

    def _handle_authorize_submit(self):
        if not self._login_origin_allowed():
            logger.warning("OAuth POST /authorize -> 403 Origin not allowed (origin=%r, fetch_site=%r)",
                           (self.headers.get('Origin') or '')[:120],
                           (self.headers.get('Sec-Fetch-Site') or '')[:32])
            return self._send(403, {"error": "Origin not allowed"}, {'Cache-Control': 'no-store'})
        params = self._read_form_body(reject_duplicates=True)
        if params is None:
            logger.warning("OAuth POST /authorize -> 400 malformed form body")
            return self._send_html("<h1>授权请求无效</h1><p>请求体格式错误或包含重复参数。</p>", 400)
        password = params.pop('password', '')
        confirm_write = params.pop('confirm_write', '')
        address = self._client_address()
        try:
            location = OAUTH.authorize(params, password, confirm_write, address)
        except OAuthError as exc:
            logger.warning("OAuth POST /authorize -> %s %s", exc.status, exc.error)
            if exc.show_form:
                return self._send_html(OAUTH.authorization_page(params, exc.description),
                                       exc.status, csp=self._AUTHORIZE_CSP,
                                       referrer_policy='same-origin')
            return self._send_html(
                "<!doctype html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
                "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
                "<title>授权失败</title></head><body><h1>授权失败</h1><p>"
                + html_escape(exc.description) + "</p></body></html>", exc.status)
        logger.info("OAuth POST /authorize -> 302 (redirect to %s)",
                    urllib.parse.urlsplit(location).netloc)
        self._send_redirect(location)

    def _handle_register(self):
        payload = self._read_json_body()
        if payload is None:
            logger.warning("OAuth POST /register -> 400 invalid JSON body")
            return self._send(400, {"error": "invalid_client_metadata",
                                    "error_description": "request body must be a JSON object"},
                              {'Cache-Control': 'no-store'})
        try:
            data = OAUTH.register_client(payload)
        except OAuthError as exc:
            return self._oauth_error(exc)
        logger.info("OAuth POST /register -> 201 (client=%r)", str(data.get("client_name") or "")[:64])
        self._send(201, data, {'Cache-Control': 'no-store'})

    def _handle_token(self):
        params = self._read_form_body(reject_duplicates=True)
        if params is None:
            logger.warning("OAuth POST /token -> 400 invalid form body")
            return self._send(400, {"error": "invalid_request",
                                    "error_description": "valid form body without duplicate parameters required"},
                              {'Cache-Control': 'no-store', 'Pragma': 'no-cache'})
        auth_hdr = self.headers.get('Authorization') or ''
        scheme, _, b64 = auth_hdr.partition(' ')
        if scheme.lower() == 'basic' and b64.strip():
            basic_cid = None
            try:
                decoded = base64.b64decode(b64.strip(), validate=True).decode('utf-8')
                cid, sep, _ = decoded.partition(':')
                if sep and cid:
                    basic_cid = urllib.parse.unquote_plus(cid)
            except Exception:
                basic_cid = None
            if basic_cid is None:
                return self._send(400, {"error": "invalid_client",
                                        "error_description": "malformed Basic Authorization header"},
                                  {'Cache-Control': 'no-store', 'Pragma': 'no-cache'})
            if params.get('client_id') and params['client_id'] != basic_cid:
                return self._send(400, {"error": "invalid_request",
                                        "error_description": "conflicting client_id in Authorization header and body"},
                                  {'Cache-Control': 'no-store', 'Pragma': 'no-cache'})
            params['client_id'] = basic_cid
        try:
            data = OAUTH.exchange_token(params)
        except OAuthError as exc:
            return self._oauth_error(exc)
        logger.info("OAuth POST /token -> 200 (grant_type=%s, scope=%s)",
                    str(params.get("grant_type") or "")[:32], data.get("scope"))
        self._send(200, data, {'Cache-Control': 'no-store', 'Pragma': 'no-cache'})

    # -- protected web QR login routes (/login) --
    def _login_disabled_html(self):
        self._send_html(
            "<!doctype html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
            "<title>网页登录未启用</title></head><body><h1>网页扫码登录未启用</h1>"
            "<p>请先配置 <code>MCP_OAUTH_PASSWORD</code> 或 <code>MCP_AUTH_TOKEN</code>，"
            "或在服务器终端运行 <code>python3 server/mcp-server/server.py --qr-login</code>。</p>"
            "</body></html>", 403)

    def _require_login_api(self):
        wl = _web_login()
        if READ_ONLY:
            self._send(403, {"error": "Web login is disabled in read-only mode"}, {'Cache-Control': 'no-store'})
            return None
        if not self._login_origin_allowed():
            self._send(403, {"error": "Origin not allowed"}, {'Cache-Control': 'no-store'})
            return None
        if not wl.enabled:
            self._send(403, {"error": "Web login is disabled"}, {'Cache-Control': 'no-store'})
            return None
        session = wl.verify_session(self.headers.get('Cookie'))
        if session is None:
            self._send(401, {"error": "管理会话已过期，请刷新页面重新验证"}, {'Cache-Control': 'no-store'})
            return None
        if not wl.verify_csrf(session, self.headers.get('X-CSRF-Token')):
            self._send(403, {"error": "CSRF 校验失败"}, {'Cache-Control': 'no-store'})
            return None
        return wl, session

    def _handle_login_page(self):
        wl = _web_login()
        if READ_ONLY:
            return self._send_html(
                "<!doctype html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
                "<title>只读模式</title></head><body><h1>网页登录在只读模式下已禁用</h1>"
                "<p>当前服务以 <code>MCP_READ_ONLY=true</code> 启动，禁止修改账号 Cookie。</p>"
                "</body></html>", 403)
        if not wl.enabled:
            return self._login_disabled_html()
        session = wl.verify_session(self.headers.get('Cookie'))
        if session is None:
            return self._send_html(wl.password_page(), referrer_policy='same-origin')
        acc = account_status({})
        nonce = secrets.token_urlsafe(16)
        csp = (
            f"default-src 'none'; style-src 'unsafe-inline'; script-src 'nonce-{nonce}'; "
            "connect-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
        )
        self._send_html(wl.dashboard_page(acc, session['csrf'], nonce), csp=csp,
                        referrer_policy='same-origin')

    def _handle_login_submit(self):
        wl = _web_login()
        if READ_ONLY:
            return self._send(403, {"error": "Web login is disabled in read-only mode"},
                              {'Cache-Control': 'no-store'})
        if not self._login_origin_allowed():
            return self._send(403, {"error": "Origin not allowed"}, {'Cache-Control': 'no-store'})
        if not wl.enabled:
            return self._login_disabled_html()
        params = self._read_form_body()
        if params is None:
            return self._send_html("<h1>请求无效</h1><p>请求体格式错误。</p>", 400)
        password = params.get('password', '')
        try:
            wl.check_password(self._client_address(), password)
        except OAuthError as exc:
            logger.warning("Web POST /login -> %s %s", exc.status, exc.error)
            if exc.show_form:
                return self._send_html(wl.password_page(exc.description), exc.status,
                                       referrer_policy='same-origin')
            return self._send_html(
                "<!doctype html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
                "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
                "<title>验证失败</title></head><body><h1>验证失败</h1><p>"
                + html_escape(exc.description) + "</p></body></html>", exc.status)
        token, _ = wl.issue_session()
        self._send_redirect(
            '/login', status=303,
            headers={'Set-Cookie': wl.set_cookie_header(token, secure=self._is_https_request())},
        )

    def _handle_login_qr(self):
        ctx = self._require_login_api()
        if ctx is None:
            return
        if not self._read_optional_json_body():
            return
        wl, session = ctx
        qr = create_qr_session(_CORE_REF)
        if qr.get('error'):
            return self._send(502, {"error": qr['error']}, {'Cache-Control': 'no-store'})
        qr_id = wl.register_qr(session['jti'], qr['unikey'])
        self._send(200, {"qr_id": qr_id, "svg": qr["svg"]}, {'Cache-Control': 'no-store'})

    def _handle_login_qr_poll(self):
        ctx = self._require_login_api()
        if ctx is None:
            return
        wl, session = ctx
        body = self._read_json_body()
        if not isinstance(body, dict):
            return self._send(400, {"error": "JSON object required"}, {'Cache-Control': 'no-store'})
        qr_id = body.get('qr_id')
        unikey = wl.lookup_qr(session['jti'], qr_id)
        if not unikey:
            return self._send(400, {"status": "expired", "error": "二维码会话无效或已过期"},
                              {'Cache-Control': 'no-store'})
        _, _, generation = _cookie_state()
        res = poll_qr_session(_CORE_REF, unikey)
        status = res.get('status')
        if status == 'authorized':
            wl.drop_qr(qr_id)
            try:
                apply_netease_cookie(res['cookie'], csrf=res.get('csrf', ''), persist=True,
                                     expected_generation=generation)
            except RuntimeError:
                return self._send(409, {
                    "status": "error",
                    "error": "Cookie 已被其他登录操作更新，请重新生成二维码",
                }, {'Cache-Control': 'no-store'})
            except (OSError, ValueError) as exc:
                logger.error("Failed to save NetEase cookie to .env: %s", type(exc).__name__)
                return self._send(500, {"status": "error", "error": "Cookie 校验或写入 .env 失败"},
                                  {'Cache-Control': 'no-store'})
            acc = account_status({})
            logger.info("NetEase cookie updated via web QR login (keys: %s)",
                        ", ".join(res.get("cookie_keys") or []))
            return self._send(200, {
                "status": "authorized",
                "nickname": acc.get("nickname"),
                "vip_type": acc.get("vip_type"),
                "has_csrf": acc.get("has_csrf"),
            }, {'Cache-Control': 'no-store'})
        if status in ('expired', 'error'):
            wl.drop_qr(qr_id)
        safe = {k: res[k] for k in ('status', 'code', 'message', 'nickname', 'error') if k in res}
        self._send(200, safe, {'Cache-Control': 'no-store'})

    def _handle_login_refresh(self):
        ctx = self._require_login_api()
        if ctx is None:
            return
        if not self._read_optional_json_body():
            return
        try:
            res = refresh_netease_cookie(_CORE_REF, persist=True)
        except (OSError, ValueError) as exc:
            logger.error("Failed to save refreshed NetEase cookie to .env: %s", type(exc).__name__)
            return self._send(500, {"ok": False, "error": "Cookie 校验或写入 .env 失败"},
                              {'Cache-Control': 'no-store'})
        if not res.get('ok'):
            return self._send(502, {"ok": False, "error": res.get("error", "Cookie 刷新失败")},
                              {'Cache-Control': 'no-store'})
        acc = account_status({})
        if res.get('updated'):
            logger.info("NetEase cookie refreshed via web UI (keys: %s)",
                        ", ".join(res.get("cookie_keys") or []))
        self._send(200, {
            "ok": True,
            "updated": bool(res.get("updated")),
            "nickname": acc.get("nickname"),
            "has_csrf": acc.get("has_csrf"),
        }, {'Cache-Control': 'no-store'})

    def _handle_login_logout(self):
        wl = _web_login()
        if not self._login_origin_allowed():
            return self._send(403, {"error": "Origin not allowed"}, {'Cache-Control': 'no-store'})
        session = wl.verify_session(self.headers.get('Cookie'))
        params = self._read_form_body()
        if params is None:
            return self._send_html("<h1>请求无效</h1><p>请求体格式错误。</p>", 400)
        if session is not None and not wl.verify_csrf(session, params.get('csrf')):
            return self._send_html("<h1>请求无效</h1><p>CSRF 校验失败。</p>", 403)
        wl.revoke_session(session)
        self._send_redirect(
            '/login', status=303,
            headers={'Set-Cookie': wl.set_cookie_header('', clear=True, secure=self._is_https_request())},
        )

    # -- media routes --
    def _handle_player(self):
        query = self._query()
        song_id = _positive_song_id(query.get('song_id', ''))
        token = query.get('token', '')
        title = str(query.get('title', ''))[:200]
        artist = str(query.get('artist', ''))[:200]
        if song_id is None or STREAM_SIGNER.verify(token, song_id) is None:
            return self._send_html(
                "<!doctype html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
                "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
                "<title>播放链接无效</title></head><body><h1>播放链接无效或已过期</h1>"
                "<p>请在 AI 客户端重新调用 play_music 或 get_song_url。</p></body></html>",
                403)
        source = f"/stream/{song_id}?token={urllib.parse.quote(token)}"
        heading = html_escape(title or f"歌曲 {song_id}")
        sub = html_escape(artist) if artist else ""
        self._send_html(
            "<!doctype html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
            "<title>" + heading + "</title><style>"
            ":root{color-scheme:light dark}body{font:16px/1.6 system-ui,-apple-system,"
            "'Segoe UI',sans-serif;max-width:42rem;margin:10vh auto;padding:1.5rem;color:#1f2328}"
            "h1{font-size:1.4rem;margin:0 0 .25rem}.sub{opacity:.7;margin:0 0 1.5rem}"
            "audio{width:100%}a{color:#1f6feb;word-break:break-all}"
            "@media(prefers-color-scheme:dark){body{background:#0d1117;color:#e6edf3}a{color:#58a6ff}}"
            "</style></head><body><h1>" + heading + "</h1>"
            "<p class=\"sub\">" + sub + "</p>"
            "<audio controls autoplay preload=\"metadata\" src=\"" + html_escape(source) + "\"></audio>"
            "<p><a href=\"https://music.163.com/#/song?id=" + str(song_id) + "\">"
            "在网易云音乐打开</a></p>"
            "<p style=\"font-size:.8rem;opacity:.7\">此页面的播放令牌会在一小时后失效。</p>"
            "</body></html>",
            csp=("default-src 'none'; style-src 'unsafe-inline'; media-src 'self'; "
                 "base-uri 'none'; frame-ancestors 'none'"))

    def _handle_stream(self, head=False):
        path = self._path()
        match = re.fullmatch(r"/stream/([1-9][0-9]{0,19})", path)
        if not match:
            return self._send(404, {"error": "Not found"})
        song_id = match.group(1)
        token = self._query().get('token', '')
        claims = STREAM_SIGNER.verify(token, song_id)
        if claims is None:
            return self._send(403, {"error": "Invalid or expired stream token"})
        level = claims.get('level', 'standard')
        range_header = self.headers.get('Range')
        if range_header and not re.fullmatch(
                r"bytes=(?:[0-9]+-[0-9]*|-[0-9]+)", range_header.strip()):
            # RFC 7233 lets a server ignore an unsupported/multi-range request and
            # send the full 200 response; that is friendlier than a broken 416.
            range_header = None
        upstream = None
        resolved = None
        for attempt in range(2):
            resolved = resolve_song_url(song_id, level)
            if resolved.get('error'):
                return self._send(502, {"error": resolved['error']})
            headers = {'User-Agent': _UA, 'Referer': 'https://music.163.com/'}
            if range_header:
                headers['Range'] = range_header
            # Prefer the CDN's original scheme (source_url) for the server-side
            # fetch; the public HTTPS rewrite is only for direct client playback.
            candidates = []
            for key in ('source_url', 'url'):
                value = resolved.get(key)
                if value and value not in candidates:
                    candidates.append(value)
            last_http_status = None
            for candidate in candidates:
                try:
                    upstream = _media_urlopen(
                        urllib.request.Request(candidate, headers=headers), timeout=20)
                    break
                except urllib.error.HTTPError as exc:
                    status_code = exc.code
                    content_range = exc.headers.get('Content-Range') if exc.headers else None
                    exc.close()
                    if status_code == 416:
                        resp_headers = {}
                        if content_range:
                            cr_match = re.fullmatch(
                                r"(?:bytes\s+)?\*/([0-9]+|\*)", content_range.strip())
                            if cr_match:
                                resp_headers['Content-Range'] = f"bytes */{cr_match.group(1)}"
                        return self._send(416, {"error": "Requested range not satisfiable"}, resp_headers)
                    last_http_status = status_code
                except Exception:
                    pass
            if upstream is not None:
                break
            if attempt == 0:
                with _STREAM_CACHE_LOCK:
                    _STREAM_CACHE.pop((int(song_id), level), None)
                continue
            if last_http_status in (400, 403, 404):
                return self._send(last_http_status,
                                  {"error": "Upstream media request failed"})
            return self._send(502, {"error": "Could not reach the media CDN"})
        if upstream is None:
            return self._send(502, {"error": "Could not reach the media CDN"})
        _MAX_STREAM_BYTES = 512 * 1024 * 1024
        try:
            status = getattr(upstream, 'status', 200)
            get_all = getattr(upstream.headers, 'get_all', None)
            up_te = (get_all('Transfer-Encoding') or []) if get_all else (
                [upstream.headers.get('Transfer-Encoding')] if upstream.headers.get('Transfer-Encoding') else []
            )
            up_cl_list = (get_all('Content-Length') or []) if get_all else (
                [upstream.headers.get('Content-Length')] if upstream.headers.get('Content-Length') else []
            )
            expected_len = None
            if not up_te and len(up_cl_list) == 1:
                cl_str = _safe_header_value(up_cl_list[0], max_len=20)
                if cl_str and cl_str.isascii() and cl_str.isdigit():
                    parsed_cl = int(cl_str)
                    if 0 <= parsed_cl <= _MAX_STREAM_BYTES:
                        expected_len = parsed_cl
            self.send_response(status)
            self._cors()
            self.send_header('Content-Type', _safe_media_content_type(upstream.headers.get('Content-Type')))
            self.send_header('Content-Disposition', 'inline; filename="track"')
            self.send_header('Content-Security-Policy', "default-src 'none'; sandbox")
            if expected_len is not None:
                self.send_header('Content-Length', str(expected_len))
            for name in ('Content-Range', 'Accept-Ranges', 'ETag'):
                value = _safe_header_value(upstream.headers.get(name))
                if value:
                    self.send_header(name, value)
            self.send_header('Cache-Control', 'private, max-age=300')
            self.send_header('Referrer-Policy', 'no-referrer')
            self.send_header('X-Content-Type-Options', 'nosniff')
            if expected_len is None:
                self.close_connection = True
                self.send_header('Connection', 'close')
            self.end_headers()
            if head:
                return
            bytes_written = 0
            while True:
                read_size = 64 * 1024
                if expected_len is not None:
                    rem = expected_len - bytes_written
                    if rem <= 0:
                        break
                    read_size = min(read_size, rem)
                chunk = upstream.read(read_size)
                if not chunk:
                    break
                if bytes_written + len(chunk) > _MAX_STREAM_BYTES:
                    self.close_connection = True
                    break
                self.wfile.write(chunk)
                bytes_written += len(chunk)
            if expected_len is not None and bytes_written != expected_len:
                self.close_connection = True
        except (BrokenPipeError, ConnectionResetError, TimeoutError, OSError):
            # A partial body cannot be followed by another response on this
            # connection, so never let http.server reuse it.
            self.close_connection = True
        finally:
            upstream.close()

    # -- legacy HTTP+SSE (protocol 2024-11-05) --
    def _handle_sse(self):
        sid = uuid.uuid4().hex
        outbox = queue.Queue(maxsize=MAX_SSE_QUEUE)
        init_meta = {
            "agent": (getattr(self, 'auth_context', None) or {}).get("agent"),
            "principal": _principal_key(getattr(self, 'auth_context', None)),
        }
        with _sessions_lock:
            if len(_sse_sessions) >= MAX_SSE_SESSIONS:
                return self._send(503, {"error": "Too many active SSE sessions"})
            _sse_sessions[sid] = outbox
            _sse_session_meta[sid] = init_meta
        try:
            self.connection.settimeout(15)
        except OSError:
            pass
        self.send_response(200)
        self._cors()
        self.send_header('Content-Type', 'text/event-stream')
        self.send_header('Cache-Control', 'no-cache')
        self.end_headers()
        self.close_connection = True
        try:
            # A relative URI: the client resolves it against the /sse URL it used.
            self.wfile.write(f"event: endpoint\ndata: /message?sessionId={sid}\n\n".encode())
            self.wfile.flush()
            while True:
                try:
                    msg = outbox.get(timeout=25)
                    self.wfile.write(f"event: message\ndata: {json.dumps(msg, ensure_ascii=False)}\n\n".encode())
                except queue.Empty:
                    self.wfile.write(b": keepalive\n\n")
                self.wfile.flush()
        except (TimeoutError, OSError):
            pass
        finally:
            with _sessions_lock:
                _sse_sessions.pop(sid, None)
                _sse_session_meta.pop(sid, None)

    def _handle_legacy_post(self):
        sid = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).get('sessionId', [''])[0]
        caller_principal = _principal_key(self.auth_context)
        with _sessions_lock:
            outbox = _sse_sessions.get(sid)
            meta = dict(_sse_session_meta.get(sid) or {})
        if outbox is None:
            return self._send(404, {"error": "Unknown sessionId"})
        sess_principal = meta.get("principal")
        if sess_principal is not None and sess_principal != caller_principal:
            return self._send(404, {"error": "Unknown sessionId"})
        session_agent = meta.get("agent")
        payload, ok = self._read_json()
        if not ok:
            return
        init_agent = _extract_init_client_name(payload)
        if init_agent:
            with _sessions_lock:
                if sid in _sse_sessions:
                    cur = _sse_session_meta.setdefault(sid, {})
                    cur["agent"] = init_agent
            session_agent = init_agent
        response, _ = handle_payload(payload, self._request_auth_context(session_agent))
        if response is not None:
            try:
                outbox.put_nowait(response)
            except queue.Full:
                return self._send(429, {"error": "SSE session queue is full"})
        self._send(202)

    def log_message(self, format, *args):
        pass

class ThreadedHTTPServer(socketserver.ThreadingMixIn, HTTPServer):
    daemon_threads = True
    request_queue_size = 32
    max_concurrent_connections = 64

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._conn_semaphore = threading.BoundedSemaphore(self.max_concurrent_connections)

    def process_request(self, request, client_address):
        if not self._conn_semaphore.acquire(timeout=5.0):
            self.close_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._conn_semaphore.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._conn_semaphore.release()

def _loopback_bind():
    if HOST.lower() == 'localhost':
        return True
    try:
        return ipaddress.ip_address(HOST).is_loopback
    except ValueError:
        return False

def validate_startup():
    """Reject unsafe or contradictory configuration before binding the port."""
    global REMOTE_PLAYBACK
    if bool(PUBLIC_URL) != bool(OAUTH_PASSWORD):
        raise SystemExit("Set both MCP_PUBLIC_URL and MCP_OAUTH_PASSWORD, or neither.")
    if PUBLIC_URL:
        try:
            normalize_public_url(PUBLIC_URL)
        except ValueError as exc:
            raise SystemExit(f"Invalid MCP_PUBLIC_URL: {exc}") from None
        if len(OAUTH_PASSWORD) < 16:
            raise SystemExit("MCP_OAUTH_PASSWORD must be at least 16 characters.")
        if OAUTH_PASSWORD.lower() in {"replace_with_a_different_random_password", "change-me", "changeme"}:
            raise SystemExit("Replace the example MCP_OAUTH_PASSWORD before starting.")
        signing = OAUTH_SIGNING_KEY or AUTH_TOKEN
        if not signing:
            raise SystemExit(
                "OAuth needs a token-signing secret: set MCP_AUTH_TOKEN or "
                "MCP_OAUTH_SIGNING_KEY (the deployment password is not used as a key)."
            )
        if len(signing) < 24:
            raise SystemExit(
                "OAuth needs a signing secret of at least 24 characters: set MCP_AUTH_TOKEN "
                "or MCP_OAUTH_SIGNING_KEY."
            )
        if signing.lower() in {"replace_with_a_long_random_secret",
                               "replace_with_another_long_random_secret",
                               "change-me", "changeme"}:
            raise SystemExit("Replace the example token/signing key before enabling OAuth.")
        if AUTH_TOKEN and hmac.compare_digest(OAUTH_PASSWORD.encode(), AUTH_TOKEN.encode()):
            raise SystemExit("MCP_OAUTH_PASSWORD must be different from MCP_AUTH_TOKEN.")
        if OAUTH_SIGNING_KEY and hmac.compare_digest(
                OAUTH_PASSWORD.encode(), OAUTH_SIGNING_KEY.encode()):
            raise SystemExit("MCP_OAUTH_PASSWORD must be different from MCP_OAUTH_SIGNING_KEY.")
        if not OAUTH_SIGNING_KEY and AUTH_TOKEN:
            logger.warning(
                "MCP_OAUTH_SIGNING_KEY is unset; falling back to MCP_AUTH_TOKEN as OAuth signing key. "
                "Set a dedicated MCP_OAUTH_SIGNING_KEY so static bearer holders cannot forge OAuth tokens."
            )
    if not (AUTH_TOKEN or OAUTH or ALLOW_UNAUTHENTICATED or _loopback_bind()):
        raise SystemExit(
            "A non-loopback listener requires MCP_AUTH_TOKEN or OAuth. "
            "Bind MCP_HOST=127.0.0.1 for local use, or explicitly set MCP_ALLOW_UNAUTHENTICATED=true."
        )
    if '*' in ALLOWED_ORIGINS and not (AUTH_TOKEN or OAUTH):
        raise SystemExit("Wildcard MCP_ALLOWED_ORIGINS='*' requires MCP_AUTH_TOKEN or OAuth.")
    if PLAYER_MAC_ENABLED and not (AUTH_TOKEN or OAUTH):
        raise SystemExit("MCP_PLAYER_MAC_ENABLED requires MCP_AUTH_TOKEN or OAuth.")
    if PLAYBACK_BRIDGE_PORT or PLAYBACK_BRIDGE_TOKEN_FILE:
        if not (AUTH_TOKEN or OAUTH):
            raise SystemExit("The playback bridge requires authenticated MCP access.")
        if (not re.fullmatch(r"[0-9]{4,5}", PLAYBACK_BRIDGE_PORT)
                or not 1024 <= int(PLAYBACK_BRIDGE_PORT) <= 65535 or not PLAYBACK_BRIDGE_TOKEN_FILE):
            raise SystemExit("Set a valid MCP_PLAYBACK_BRIDGE_PORT and MCP_PLAYBACK_BRIDGE_TOKEN_FILE together.")
        if PLAYER_ENABLED or PLAYER_MAC_ENABLED:
            raise SystemExit("Disable the cloud host's local players when using the Mac playback bridge.")
        if int(PLAYBACK_BRIDGE_PORT) == PORT:
            raise SystemExit("The playback bridge port must differ from the MCP listener port.")
        try:
            token = bridge_token(PLAYBACK_BRIDGE_TOKEN_FILE)
        except (OSError, ValueError):
            raise SystemExit("Could not read a valid private playback bridge token file.") from None
        if AUTH_TOKEN and hmac.compare_digest(token.encode(), AUTH_TOKEN.encode()):
            raise SystemExit("The playback bridge token must differ from the MCP auth token.")
        REMOTE_PLAYBACK = PlaybackBridge(int(PLAYBACK_BRIDGE_PORT), token)
    else:
        REMOTE_PLAYBACK = None
    if PRIVATE_RADAR_ID and _positive_int(PRIVATE_RADAR_ID) is None:
        raise SystemExit("NETEASE_PRIVATE_RADAR_ID must be a positive integer.")

def _startup_checks():
    """Log which credentials were found (key names only, never values)."""
    jar = _parse_cookie(current_cookie())
    logger.info("Cookie keys provided: " + (", ".join(sorted(jar)) or "(none)"))
    if 'MUSIC_U' not in jar:
        logger.warning("No MUSIC_U in NETEASE_COOKIE: requests are anonymous and account calls will fail")
    if not get_csrf():
        logger.warning("No __csrf (in NETEASE_COOKIE or NETEASE_CSRF): write operations will fail with 403")
    if ALLOW_UNAUTHENTICATED and not (AUTH_TOKEN or OAUTH or _loopback_bind()):
        logger.warning("MCP_ALLOW_UNAUTHENTICATED=true exposes account tools on %s without authentication", HOST)
    if READ_ONLY:
        logger.info("Read-only mode: write tools are hidden and rejected")
    if OAUTH:
        logger.info("OAuth enabled for %s (scopes: %s)", PUBLIC_URL, OAUTH.scope_string)

TOGETHER_WORKER = None

def load_extensions():
    """Optional extensions, each switched on by its own env flag. A failing extension is
    logged and skipped; the core tools keep working."""
    global TOGETHER_WORKER
    core = sys.modules.get(__name__, _CORE_REF)
    if os.environ.get("TOGETHER_ENABLED", "").lower() in ("1", "true", "yes", "on"):
        try:
            import together
            TOGETHER_WORKER = together.setup(core)
            logger.info("Listen Together extension loaded")
        except Exception as e:
            logger.error("Listen Together extension not loaded: %s: %s", type(e).__name__, e)
    if os.environ.get("SKETCH_ENABLED", "").lower() in ("1", "true", "yes", "on"):
        try:
            import sketch
            if sketch.setup(core):
                logger.info("Song sketch extension loaded")
        except Exception as e:
            logger.error("Song sketch extension not loaded: %s: %s", type(e).__name__, e)

class _ModuleRef:
    """Delegate attribute lookups to this module's globals (works under load_server too)."""
    def __getattr__(self, name):
        g = globals()
        if name in g:
            return g[name]
        raise AttributeError(name)

_CORE_REF = _ModuleRef()

def _start_auto_refresh():
    """Optionally refresh the NetEase session cookie in the background."""
    if not AUTO_REFRESH:
        return None
    interval = AUTO_REFRESH_HOURS * 3600.0
    def _loop():
        while True:
            time.sleep(interval)
            try:
                res = refresh_netease_cookie(_CORE_REF, persist=True)
                if res.get('ok') and res.get('updated'):
                    logger.info("Auto-refreshed NetEase cookie (keys: %s)",
                                ", ".join(res.get("cookie_keys") or []))
                elif not res.get('ok'):
                    logger.warning("Auto-refresh NetEase cookie failed: %s", res.get("error"))
            except Exception as exc:
                logger.warning("Auto-refresh NetEase cookie error: %s", type(exc).__name__)
    t = threading.Thread(target=_loop, name="netease-cookie-refresh", daemon=True)
    t.start()
    logger.info("Auto cookie refresh enabled (every %g h)", AUTO_REFRESH_HOURS)
    return t

def _parse_cli_args(argv=None):
    parser = argparse.ArgumentParser(description="NetEase Music Studio MCP server")
    parser.add_argument("--qr-login", action="store_true",
                        help="Scan a NetEase Cloud Music QR code in the terminal and save cookies to .env")
    parser.add_argument("--refresh-cookie", action="store_true",
                        help="Refresh the current NetEase cookie via /weapi/login/token/refresh and update .env")
    parser.add_argument("--env", default=None,
                        help="Path to the .env file used by --qr-login / --refresh-cookie")
    return parser.parse_args(argv)

if __name__ == '__main__':
    args = _parse_cli_args()
    if args.qr_login or args.refresh_cookie:
        _load_cli_env(args.env)
    if args.qr_login:
        sys.exit(run_cli_qr_login(_CORE_REF, env_path=args.env))
    if args.refresh_cookie:
        sys.exit(run_cli_refresh_cookie(_CORE_REF, env_path=args.env))
    validate_startup()
    load_extensions()
    logger.info(f"Starting NetEase Music Studio v{VERSION} with {len(TOOLS)} tools on {HOST}:{PORT} (POST /mcp)")
    _startup_checks()
    _start_auto_refresh()
    server = ThreadedHTTPServer((HOST, PORT), MCPHandler)
    try:
        _start_host_playback(server.server_address)
        _start_music_automation()
        server.serve_forever()
    except KeyboardInterrupt:
        logger.info("Server shutting down")
    finally:
        if TOGETHER_WORKER is not None:
            for closer in ("stop", "close"):
                fn = getattr(TOGETHER_WORKER, closer, None)
                if callable(fn):
                    try:
                        fn()
                    except Exception:
                        pass
                    break
        if MUSIC_SCHEDULER is not None:
            MUSIC_SCHEDULER.close()
        if HOST_PLAYER is not None:
            HOST_PLAYER.close()
        server.server_close()
