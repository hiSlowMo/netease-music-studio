# Changelog

All notable changes to this project will be documented in this file.

## [4.3.1] - 2026-12-03

### Added
- Explicit `play_song` targets for the official NetEase app on the MCP server's
  Mac and a user-opened iPhone handoff. `get_app_playback_link` prepares the
  iPhone link without playback permission.
- Optional paused loading for mpv and explicit player backend labels.
- App-specific Mac pause, resume, previous/next, seek, stop (pause and rewind),
  volume and playback mode commands. Only verified state changes are reported
  as confirmed; Mac volume and mode are dispatch-only.
- Observed Mac playback state and synced lyrics, with a paged read-only
  snapshot of the official app's queue.
- Official cover URLs and album IDs, with MCP image content for available
  playback artwork, independent of the selected player.
- Optional inline iPhone MCP Apps song card with official artwork, vetted
  NetEase link opening, and a copyable original link. The handoff remains
  read-only and text clients still receive the original links.
- Optional authenticated loopback relay so a cloud deployment can keep using
  the Mac NetEase app and its existing mpv session without exposing Mac MCP
  account tools.

### Changed
- `play_song` now defaults to the official NetEase Music app on the Mac. When
  `MCP_PLAYER_ENABLED` is also set, unavailable app playback and mpv-only
  options (`queue_song_ids`, non-standard quality, `start_paused`, or a direct
  queue append) fall back to mpv with `fallback_from: "macos"` and a reason.
- Follow-up playback controls that omit `target` use the Mac app by default and
  follow an active mpv fallback session. Explicit `target: "macos"` or
  `target: "mcp_host"` never crosses backends.
- Playing through the Mac app stops an active mpv session, and switching back
  from mpv to the app pauses the app when mpv-only options require a host
  session.
- The playback bridge defaults unspecified targets to the Mac and allows a
  longer timeout for a cold app launch and the return trip over SSH.
- `get_current_lyrics` reports the player that was actually used, including
  fallback metadata, instead of echoing the request target.
- iPhone handoff prefers the official NetEase universal link, with the
  browser song page available separately as `web_url`.

## [4.3.0] - 2026-12-02

### Added
- Host playback through mpv over MCP, including playback state, queue controls,
  repeat, shuffle, seeking and measured listening history.
- Playlist artwork upload, recommendation saving and recommendation profiles
  based on listening, liked-song seeds and NetEase music metadata.
- Exploration by playlist category and by albums from similar artists.
- Word and line timings, aligned translations, live lyric position, lyric
  keyword search and theme matching.
- Monthly and yearly reports with coverage, repeat tracks, listening hours,
  observed playback seconds and artist and style statistics.
- Public user and playlist discovery, follow and collection controls, private
  song and playlist sharing, and comments.
- Music workflows and persisted daily, weekly and monthly schedules with
  account isolation and duplicate-resistant playlist writes.

### Changed
- The similar-artist tool reports when NetEase requires login.
- Host playback changes, social writes, and schedule management require
  `netease.write` in OAuth mode.

### Fixed
- Playlist cover uploads accept NetEase object keys with Base64 padding and
  credentials with internal spaces. Storage receipts that report the uploaded
  byte count are accepted when it matches the full image size.

## [4.2.1] - 2026-12-02

### Fixed
- Playlist edits validate the complete ordered track list and recheck it before
  submitting. Writes to the same playlist are serialized within the process,
  and ambiguous upstream failures report an unknown outcome.
- Playlist deletion verifies ownership and previews the target by default.
  Actual deletion requires `confirm: true` and the tool advertises a destructive
  hint. Rename and delete use the playlist name update and remove routes.
- Non-loopback binds require authentication or the explicit
  `MCP_ALLOW_UNAUTHENTICATED=true` opt-in.
- Recommendations report which history sources were available and distinguish
  matched tracks, absent matches in checked records, and unavailable history.
  Similar-song lookup for an explicit seed continues when its title is missing.
- Read tools retain valid rows in mixed upstream lists and distinguish malformed
  payloads from empty results.

## [4.2.0] - 2026-12-02

### Added
- **Artist and album exploration**:
  - `search_artist`, `get_artist_details`, `get_artist_albums`,
    `get_album_details`, `get_album_songs` and `get_artist_similar`.
  - Responses normalise NetEase's modern and legacy artist/album shapes,
    including null-safe names, aliases, release years, track durations and
    paging metadata.
- **Playlist organisation**:
  - `rename_playlist`, `delete_playlist`, `dedupe_playlist`,
    `move_playlist_tracks`, `sort_playlist_tracks` and `merge_playlists`.
  - Deduplication and sorting preserve the playlist's full ordered track IDs;
    move/merge operations reject missing or duplicate targets before writing.
  - All six tools require `netease.write` and are blocked by
    `MCP_READ_ONLY=true`.
- **Explainable recommendations**:
  - `recommend_music` combines weekly/all-time play history, liked-song IDs,
    recent plays, daily recommendations and NetEase similar-song results.
  - Candidates are deduplicated and filtered against known played/liked songs
    by default. Each result includes its source, a concrete reason, a score and
    a `song_ids` list for follow-up playlist creation.
  - The implementation only claims relationships observable from NetEase data;
    it does not invent mood, tempo or genre analysis.
- Added synthetic coverage in `tests/test_music_agent.py` for artist/album
  exploration, playlist organisation, recommendation filtering/reasons and
  write-tool gating.

## [4.1.1] - 2026-12-02

### Fixed
- **HTTP framing & keep-alive integrity**:
  - `POST /login/qr` and `POST /login/refresh` now consume their optional JSON
    request body before sending `200`, fixing HTTP/1.1 keep-alive stream desync
    when browsers poll `/login/qr/poll` on the same connection.
  - Added bounded `Transfer-Encoding: chunked` support and strict RFC 9112 body
    framing: rejects conflicting `Content-Length` + `Transfer-Encoding`,
    unsupported transfer encodings (`501`), malformed/conflicting
    `Content-Length`, and truncated bodies, closing the socket on framing
    errors and on bodyless routes carrying unexpected body framing.
  - `POST /mcp` now rejects an empty body with `400` instead of parsing it as
    JSON `null`; a POST with no `Content-Length`/`Transfer-Encoding` closes the
    connection so trailing bytes cannot be parsed as a second request.
  - `POST /login/logout` rejects malformed/oversized form bodies with `400`
    instead of redirecting on a desynced socket; `POST /login/refresh` catches
    `.env` persistence `OSError` and returns JSON `500`; `_send_html` skips
    writing bodies on `HEAD`.
- **Origin & OAuth hardening**:
  - `/login*` and `POST /authorize` enforce strict same-origin (`MCP_PUBLIC_URL`
    or `Host`) and `Sec-Fetch-Site != cross-site` checks without falling back
    to `MCP_ALLOWED_ORIGINS` (`*`) or arbitrary localhost ports; form pages
    (`/login`, `/authorize`) use `Referrer-Policy: same-origin` (and accept
    `Origin: null` only when paired with `Sec-Fetch-Site: same-origin`) so
    Chromium same-origin `<form>` POSTs work without leaking referrers
    cross-origin; `/authorize` omits `form-action` from its CSP so Chromium
    allows the OAuth `302` redirect to the registered cross-origin
    `redirect_uri`.
  - `origin_allowed` validates HTTP(S) origin syntax before matching, rejecting
    `file://localhost`, userinfo, invalid ports, and `null`.
  - OAuth token verification enforces strict signed-token syntax and exact
    expiry (`exp <= now`); `client_id` claims are re-validated; `MCP_PUBLIC_URL`
    is canonicalized with `normalize_public_url()` in both `OAuthProvider` and
    `validate_startup()`; revoked scopes cannot survive code exchange or access
    validation; `/authorize` strips conflicting query keys on redirect.
  - `/token` also accepts `client_id` via HTTP Basic Auth (RFC 6749 §2.3.1),
    and OAuth/MCP routes now log safe, secret-free HTTP status/error diagnostics.
  - Fixed a `TypeError` in `get_playlist_songs` (and other track list formatters)
    when NetEase returns `{"name": null}` for an artist entry on uploaded or
    uncredited tracks.
- **Account-switch & QR login isolation**:
  - Removed the broken global `urllib` opener guard in `qrlogin.py` (cookie
    redirect enforcement is already handled per-request by `_netease_urlopen`).
  - Added atomic primary cookie/CSRF snapshots (`_cookie_state()`), generation
    tracking for `_UID_CACHE` and `_STREAM_CACHE` (isolating `using_cookie()`
    overrides and rejecting stale concurrent `refresh_netease_cookie` writes),
    anonymous QR session requests (`using_cookie("")`), strict `Set-Cookie`
    domain/name filtering, and exact `__csrf` key detection when saving `.env`.
  - QR authorization now uses the same cookie-generation check as refresh, so a
    concurrent account switch cannot be overwritten by a late QR poll;
    `/login/logout` revokes the signed admin session server-side, not only the
    browser cookie; CLI `--env <path>` loads its credentials from that target
    file instead of the process-default `.env`.
  - `get_uid()` performs a post-change lookup outside `_COOKIE_STATE_LOCK`,
    avoiding a deadlock when the cookie changes during an account lookup.
- **Input validation & extensions**:
  - Validated positive IDs and null-safe strings/fields across write and read
    tools (`create_playlist` `privacy`/`name`, `add_to_playlist`,
    `remove_from_playlist`, `update_playlist_description`, `send_private_message`,
    `get_private_messages`, `get_song_lyrics`, `get_artist_hot_songs`,
    `song_sketch`) and bounded all pagination parameters (`limit`/`offset`/`top`).
  - Media proxy URLs now reject literal loopback/private/link-local addresses;
    `MCP_ALLOW_PRIVATE_MEDIA=true` is available only for local test fixtures.
  - Blocked `together` extension startup under `MCP_READ_ONLY=true`; fixed
    `tool_queue_next` missing `song_id` `KeyError`, `tool_send_chat` null text,
    non-finite `_num` parameters, `leave()` handling of room-ended (`488`),
    invite timestamp validation, relay reply-route matching, and strict
    same-origin HTTP/HTTPS-only `RelayClient` transport with OS CA fallback.
  - Fixed `ResourceWarning`s from unclosed test file handles and HTTP sockets.

## [4.1.0] - 2026-12-02

### Added
- Zero-dependency pure-Python QR code login (`server/mcp-server/qrlogin.py`,
  ISO/IEC 18004 Byte mode V1-V10) for NetEase Cloud Music:
  - CLI `--qr-login`: prints a scannable Unicode QR code in the terminal, polls
    NetEase until confirmed, extracts full `MUSIC_U` + `__csrf` cookies from
    `Set-Cookie`, and atomically persists `.env` with mode `0600`.
  - Protected web `/login` UI (`GET /login`, `POST /login`, `/login/qr`,
    `/login/qr/poll`, `/login/refresh`, `/login/logout`): gated by
    `MCP_OAUTH_PASSWORD` (or `MCP_AUTH_TOKEN`), sharing the atomic per-IP and
    global rate limiter, with short-lived `HttpOnly; SameSite=Strict` admin
    cookies, CSRF token + Origin verification, per-request CSP script nonces,
    inline SVG QR rendering, and in-memory cookie hot-reload (never exposing
    raw cookies to the browser).
  - Cookie refresh via `/weapi/login/token/refresh`: CLI `--refresh-cookie`,
    web `/login/refresh`, and optional background `NETEASE_AUTO_REFRESH=true`
    (`NETEASE_AUTO_REFRESH_HOURS`, default 24h).
- Unit and HTTP transport tests in `tests/test_qrlogin.py`.

## [4.0.2] - 2026-12-02

### Fixed
- Cookie-bearing NetEase API requests (`netease_request`, `netease_weapi`,
  `netease_eapi`, and Listen Together IM token lookup) now refuse redirects to
  any origin outside `https://*.music.163.com` and disable non-HTTPS handlers,
  preventing account cookies from being forwarded across untrusted redirects.
- Tool IDs interpolated into NetEase URL paths and queries (`artist_id`,
  `playlist_id`, `song_id`, `song_ids`) are validated as positive ASCII
  integers, preventing path traversal (such as escaping `get_artist_hot_songs`
  into other `music.163.com` GET endpoints) and query injection.
- `/stream` now forwards upstream `416` with its validated `Content-Range`
  header immediately without busting the URL cache or re-resolving the track,
  closes `HTTPError` responses cleanly, and restricts media fetches/redirects
  to `http`/`https` only.
- Outgoing HTTPS requests fall back to the OS CA bundle (`/etc/ssl/cert.pem`,
  `/etc/ssl/certs/ca-certificates.crt`) when OpenSSL loads no default root
  certificates (such as python.org macOS installers before running
  `Install Certificates.command`).
- Refresh tokens narrow their issued scope to the server's active scopes when
  `MCP_READ_ONLY=true` is enabled after issuance; the `/authorize` form only
  forwards whitelisted OAuth parameters as hidden fields.
- `list_my_playlists` now uses the shared `get_uid()` lookup (matching
  `NETEASE_UID` and weapi fallback behavior).
- `HEAD /health` is now supported for reverse-proxy and uptime probes; HTTP
  handler connections enforce a 30-second socket timeout (disabled for long-lived
  `/sse` streams).
- Closed SQLite test connections in `RelayBridgeTest` (`Store.close()`), clearing
  the `ResourceWarning` noise in the test suite.

## [4.0.1] - 2026-12-02

### Fixed
- `/authorize` checks the per-IP and global budgets atomically with password
  verification and failure accounting. After 50 failures in 15 minutes, eligible
  addresses share one password check per minute. Expired counters are pruned.
- Only successful MCP initialization creates a session, including in batches.
- `HEAD /stream` error responses now send headers without a response body.
- Dynamic client registration rejects redirect URIs containing whitespace,
  control characters or non-ASCII characters. A NUL-padded URI could pass
  validation and mint a `client_id` too large to verify.
- Startup validation rejects `MCP_OAUTH_PASSWORD` equal to the signing key and
  `MCP_PUBLIC_URL` values containing `userinfo`.
- Unicode digits (e.g. `²`) in `/player`, `/stream`, the Private Radar playlist
  id and `NETEASE_PRIVATE_RADAR_ID` no longer crash a request or pass numeric
  validation.
- `/stream` ignores the invalid `Range: bytes=-` header and requires a positive
  song id; `get_song_url` and signed URL helpers reject zero/negative ids.
- Successful playback results now expose `free_trial` and `trial_info` when
  NetEase returns only a VIP trial clip.
- The `/stream` proxy prefers the CDN's original URL scheme; the HTTPS rewrite
  is kept for direct client playback only.
- `get_liked_songs` uses the shared `get_uid()` lookup, so `NETEASE_UID` and the
  weapi fallback work as documented.
- JSON-RPC `params: []` and `arguments: []` are rejected with `-32602` instead
  of being silently treated as empty objects.
- Added regression tests for `MCP_TRUST_PROXY`, the `MCP_ACCESS_TOKEN` alias,
  `HEAD /stream/<id>`, read-only OAuth calls, VIP trial labelling and the
  redirect-URI size/control-character boundary.

## [4.0.0] - 2026-12-02

NetEase Music Studio: a second-generation fork of Vael-KY/netease-music-mcp with
an OAuth 2.1 layer adapted from Rainlxyl/netease-music-mcp-safe.

### Added
- OAuth 2.1 authorization code + PKCE S256 for ChatGPT web and other hosted MCP
  clients: protected-resource metadata, authorization-server metadata, dynamic
  client registration, `/authorize`, `/token`, refresh tokens, HMAC-signed
  stateless access/refresh tokens, and browser-friendly 401 `WWW-Authenticate`
  discovery.
- Scope enforcement: `netease.read` for normal tools, `netease.write` for
  create/add/remove/reorder/description/like/private-message tools. Static
  `MCP_AUTH_TOKEN` remains full access. `MCP_READ_ONLY=true` hides and rejects
  writes for every auth type.
- `get_private_radar` for the private radar playlist (configurable ID).
- `get_song_url`: temporary CDN URL, signed `/stream/<id>` capability URL, and
  `/player` browser player URL.
- Range-capable `/stream/<id>` proxy; it only accepts signed tokens and never
  becomes an arbitrary URL proxy.
- `get_liked_songs` now pages and returns song details by default.
- `play_music` now returns playable URLs instead of only a NetEase page link.
- Tests for the OAuth provider, OAuth HTTP flow, scope filtering, playback URL
  tools, and Range streaming.

### Changed
- `MCP_ACCESS_TOKEN` is accepted as an alias for `MCP_AUTH_TOKEN`.
- Server identity is now `netease-music-studio` 4.0.0.
- README, `.env.example`, LICENSE and NOTICE updated for the new project and
  upstream attribution.

### Fixed
- `/register` rejects non-string grant/response types and oversized redirect
  lists instead of raising an uncaught `TypeError` or minting unusable
  `client_id`s.
- Non-ASCII token signatures are rejected as invalid tokens instead of raising
  `TypeError` and dropping the HTTP connection.
- Refresh tokens now rotate on every use; replaying a used refresh token is
  rejected.
- OAuth no longer falls back to `MCP_OAUTH_PASSWORD` as the HMAC key; it
  requires `MCP_AUTH_TOKEN` or `MCP_OAUTH_SIGNING_KEY`.
- A short static `MCP_AUTH_TOKEN` no longer aborts the process at import; signing
  keys are stretched to 32 bytes.
- Playback failures now set the top-level `error` so MCP marks the tool result
  `isError`; non-canonical song IDs are normalized before signing; absolute
  stream/player links work without `MCP_PUBLIC_URL`.
- `tools/call` rejects a non-string tool name with `-32602` instead of crashing.
- Multi-range `/stream` requests are served as a full 200 response instead of a
  malformed 416.
- Added `MCP_TRUST_PROXY` for correct `/authorize` rate limiting behind a proxy.
- The consent page now shows the registered callback URL and labels the client
  name as self-reported, making redirect-URI impersonation visible.
- Registration and token size limits are consistent, so a client that registers
  successfully can also complete the code exchange.
- Login limiting now has a global cap, uses the rightmost `X-Forwarded-For`
  entry, and never rejects a correct password (no owner lockout).
- An open server ignores a stray placeholder `Authorization` header, matching
  upstream behavior.
- `initialize` with non-object `params` returns `-32602` instead of dropping the
  connection.

### Known limits
- OAuth requires a public HTTPS origin; there is no built-in TLS terminator.
- Authorization codes and used refresh tokens are single-use within one process.
  Multiple replicas behind a load balancer need sticky sessions or a shared
  store, and a restart forgets which refresh tokens were already used.
- NetEase playback availability depends on the account, VIP status and
  copyright; the tool reports the upstream refusal instead of hiding it.

## [3.3.0] - 2026-11-22

### Fixed
- Transport now follows the MCP Streamable HTTP spec: only `POST /mcp` is the endpoint (any path used to be accepted), `initialize` issues an `Mcp-Session-Id`, the protocol version is negotiated, notifications get `202`, JSON-RPC batches work, `GET /mcp` answers `405`, `DELETE /mcp` ends a session, unknown tools are a `-32602` error. The legacy `GET /sse` + `POST /message` pair now actually delivers responses over the stream.
- Security: CORS no longer allows every origin. Browser requests are accepted only from localhost or `MCP_ALLOWED_ORIGINS`, so a web page cannot drive the logged-in account.
- `get_play_history` showed NetEase's ranking score as the play count; it now shows `playCount`.
- `reorder_playlist_tracks` wrote whatever list it got. It now refuses a list with missing, extra or duplicate songs.
- `get_playlist_songs` returned only the first part of big playlists; it now reads the full `trackIds`.
- Error responses close the connection so an unread request body cannot corrupt the next keep-alive request.

### Added
- Optional `MCP_AUTH_TOKEN` (Bearer), `MCP_HOST`, `MCP_ALLOWED_ORIGINS`.
- Tools: `account_status`, `get_listening_profile`, `get_song_comments`, `get_similar_songs`, `get_private_messages`, `send_private_message`.
- Pure-Python eapi encryption (AES-128-ECB), checked byte-for-byte against Node's crypto.
- Optional Listen Together extension (`TOGETHER_ENABLED=true`, see `server/mcp-server/together/README.md`): accepts invitations, follows playback and lyrics, room chat through a small Node process around the official NetEase IM SDK, playback control with confirmation, and a bridge to a Kael-companion relay. Room events are graded: her chat, joining and a song she cut short wake the AI; a song that ran out and pauses are sent to the relay as `quiet` events, kept and read with the next wake. Song notices carry NetEase's own song notes (style, tags, BPM, language, chorus). With `TOGETHER_COOKIE` it runs as a separate AI account while the normal tools stay on `NETEASE_COOKIE`.
- Optional song sketch extension (`SKETCH_ENABLED=true`, numpy + miniaudio): `song_sketch` listens to a song once in memory and reports key, tempo, energy arc, brightness and quiet stretches.
- Test suite (`python -m unittest discover -s tests -t tests`), no real account needed.

### Acknowledgment
- Parts of the Listen Together approach were informed by [ncm-resonance](https://github.com/yanceydaisy/ncm-resonance); the code and the bridge extension are a separate design.
- Thanks to [@Hoshi4qwq](https://github.com/Hoshi4qwq) for reporting some of the issues fixed here.


## [3.2.1] - 2026-10-12

### Fixed
- `create_playlist` / `update_playlist_description`: requests now fill missing device cookies and send `__csrf` as a cookie as well as `csrf_token`. This addresses incomplete request credentials; recovery from the reported 403 still needs a live authenticated test.
- `get_play_history` returned HTTP 400: the endpoint needs the user id and the encrypted weapi channel.
- `get_recent_plays` ignored `limit` (always returned 300) and showed `?` for every timestamp: `limit` now goes in the encrypted body and is also applied locally, the play-time field is looked up under several names, and the real field names are returned if none match.
- `get_personal_fm` could list the same track twice; results are now de-duplicated.

### Changed
- Write tools (create, add, remove, reorder, description) use weapi first and fall back to the plain route only for gateway-type failures (400/403/404/405).
- Writes do not fall back after transport errors, because their outcome may be unknown. Error logs omit query strings and upstream response bodies to protect credentials.
- Errors keep NetEase's own response body (including HTTP 4xx) and add a `hint` for 403 / 301 / -460.
- The server reads `.env` itself (variables already exported take precedence), which fixes `export $(cat .env | xargs)` dropping `__csrf`.
- New optional settings: `NETEASE_TZ_OFFSET`, `NETEASE_UID`.
- The startup log lists which cookie keys were found (names only) and warns if `MUSIC_U` or `__csrf` is missing.

## [3.2.0] - 2026-10-08

### Fixed
- `create_playlist` returned `403 illegal request` after NetEase tightened the plain `/api/playlist/create` endpoint. It now uses the encrypted weapi channel, with automatic fallback to the legacy endpoint.

### Added
- Zero-dependency weapi encryption: pure-Python AES-128-CBC + RSA (`pow`), no `pycryptodome` required. The project remains a single file using only the Python standard library.

## [3.1.0] - 2026-08-26

### Added
- `get_song_lyrics` tool: Fetch lyrics and translations for any song
- `get_song_details` tool: Batch get song details (album, duration, release date)
- `get_artist_hot_songs` tool: Get an artist's top 20 most popular songs
- `get_personal_fm` tool: Get personalized FM recommendations
- `get_liked_songs` tool: Get full list of user's liked (red heart) song IDs
- Independent `NETEASE_CSRF` environment variable support (fallback to cookie extraction)

### Changed
- Refactored tool dispatch from if-elif chain to dictionary pattern
- Unified tool function signatures to accept `params` dict

## [3.0.0] - 2026-08-26

### Added
- `search_song` tool: Search by keyword without triggering playback
- `get_recent_plays` tool: Get actual play events with timestamps (not aggregated rankings)
- `reorder_playlist_tracks` tool: Reorder all tracks in a playlist
- Structured logging with configurable `LOG_LEVEL` environment variable
- try-except error handling for all NetEase API calls
- CONTRIBUTING.md (contribution guidelines)
- SECURITY.md (security policy and vulnerability reporting)
- This CHANGELOG.md

### Fixed
- `update_playlist_description` removed broken fallback endpoint

### Changed
- License changed from CC BY-NC-SA 4.0 to MIT
- Version bump to 3.0.0

### Acknowledgment
- Tool coverage planning for v3.0/v3.1 was inspired in part by community implementations, including [@Rainlxyl/netease-music-mcp-safe](https://github.com/Rainlxyl/netease-music-mcp-safe).

## [2.0.0] - 2026-07-10

### Changed
- Forked from Cheiineeey/netease-music-mcp and rewrote from scratch in one afternoon
- From 3 tools to 9 tools (331 lines, single file)
- Playlist operations from local database to real NetEase Cloud API
- Transport from SSE to Streamable HTTP (compatible with more clients)
- Removed Node.js proxy dependency, pure Python standard library

## [1.0.0] - Cheiineeey/netease-music-mcp

### Credit
- Original project by Elle & Matt
- 3 tools, SSE transport, Python + Node.js proxy, local database
