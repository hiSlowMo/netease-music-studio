# Security Policy

## Supported Versions

| Version | Supported          |
| ------- | ------------------ |
| 5.x     | :white_check_mark: |
| 4.x     | :x:                |
| 3.x     | :x:                |
| 2.x     | :x:                |
| 1.x     | :x:                |

## Reporting a Vulnerability

If you discover a security vulnerability, please report it responsibly:

1. **Do NOT open a public issue**
2. Email the maintainer or use GitHub's private vulnerability reporting feature
3. Include:
   - Description of the vulnerability
   - Steps to reproduce
   - Potential impact
   - Suggested fix (if any)

## Security Model

### Authentication

- `MCP_AUTH_TOKEN` (alias `MCP_ACCESS_TOKEN`) is a static bearer token with full
  access, subject to `MCP_READ_ONLY`.
- OAuth 2.1 access tokens carry `netease.read` and optionally `netease.write`.
  Write tools are hidden from read-only token holders and rejected at call time.
  `recommend_music` and `run_music_workflow` remain callable under `netease.read`,
  but skip all SQLite exposure/impression/implicit-feedback writes when write
  permission is absent or `MCP_READ_ONLY=true`.
- Playlist rename/delete/dedupe/move/sort/merge and private-message sending are
  write tools. `delete_playlist` advertises a destructive tool hint, verifies
  playlist ownership, and returns a preview until a caller supplies
  `confirm: true`. The client obtains the user's confirmation for the previewed
  playlist.
- Playlist writes to the same destination are serialized within the process.
  Edits based on an earlier read require a complete, matching track list at
  submission time. Concurrent changes through other clients depend on what
  NetEase returns during that check.
- A non-loopback bind requires a static token or OAuth by default. Set
  `MCP_ALLOW_UNAUTHENTICATED=true` to explicitly start an unauthenticated
  listener on an isolated network or behind a gateway that enforces access.
- `MCP_READ_ONLY=true` also disables the Listen Together extension at startup.
  That extension can autonomously accept invitations, report heartbeats, change
  playback and send room messages outside MCP tool calls.
- Host playback controls, cover uploads, recommendation saving, social writes,
  and schedule management also require `netease.write` with OAuth. Published
  comments and private shares should be called only on the owner's explicit
  request. Read-only mode disables the host player and scheduled worker.
- `/authorize` is protected by `MCP_OAUTH_PASSWORD`. A per-IP failure budget is
  enforced before the password is compared: after 5 failures in 15 minutes that
  address gets `429` even if it later submits the correct password. A separate
  global limit allows one password check every 60 seconds across eligible addresses
  while the rolling failure count is at least 50. The password is not the NetEase password
  and is never used as a token-signing key; startup rejects a password equal to
  the signing key.
- The consent page shows the registered callback URL; the client name is
  self-reported and is labelled as such.
- OAuth and stream tokens are signed with `MCP_OAUTH_SIGNING_KEY` (or
  `MCP_AUTH_TOKEN`). Use a long random value; rotating it revokes every token.
- Refresh tokens rotate on every use, are rate-limited per client, and a reused
  refresh token is rejected (used-code and used-token caches are bounded in memory).
- Behind a reverse proxy, set `MCP_TRUST_PROXY=true` so the `/authorize` limiter
  sees the real client IP. All `X-Forwarded-For` header lines are flattened and
  only the rightmost entry (written by the nearest trusted proxy) is used; the
  caller-controlled prefix is ignored. Loopback bindings also validate the `Host`
  header against DNS rebinding.

### Cookie Handling

- `NETEASE_COOKIE` contains session credentials. Never commit `.env` files or
  expose cookies in logs.
- The server never logs cookie values, OAuth tokens, authorization codes or
  passwords.
- Cookies are only sent to `https://music.163.com` and its `*.music.163.com`
  subdomains; redirects to any other origin or scheme are refused.
- `/login` (web QR login and cookie refresh) is disabled in `MCP_READ_ONLY=true`
  mode and unless `MCP_OAUTH_PASSWORD` or `MCP_AUTH_TOKEN` is configured. It
  shares the atomic per-IP/global password rate limiter, issues a short-lived
  (10 min) HMAC-signed `HttpOnly; SameSite=Strict; Path=/login` cookie (`Secure`
  on HTTPS, including proxied `X-Forwarded-Proto: https`) signed with a
  per-process random key and verified against an active server-side session
  allowlist, enforces `X-CSRF-Token`, strict same-origin (`MCP_PUBLIC_URL` /
  `Host`), and `Sec-Fetch-Site` checks on all state-changing routes (never
  delegating to `MCP_ALLOWED_ORIGINS`), binds QR sessions to the admin session,
  isolates QR handshake requests from the active account cookie, revokes the
  admin session on logout (not only the browser cookie), writes `.env`
  atomically with mode `0600`, and never sends raw cookies back to the browser.
  A QR authorization result is applied only if the active cookie generation did
  not change while the poll was in flight, so it cannot overwrite a concurrent
  refresh or account switch.

### Playback proxy

- `/stream/<song_id>` only accepts an HMAC-signed, short-lived token bound to
  that song ID and audio level. It does not accept a URL from the caller, so it
  cannot be used as an open proxy or SSRF primitive.
- Upstream media URLs must be plain HTTP/HTTPS URLs with a public hostname;
  literal or alternate-encoding IPv4/IPv6 loopback, private, link-local,
  single-label, and internal-suffix hosts are rejected locally, and DNS answers
  are validated against non-global IPs before the proxy connects or follows a
  redirect. Responses are restricted to audio/octet-stream MIME types with
  `Content-Security-Policy: default-src 'none'; sandbox` and CR/LF header
  sanitization. A test-only `MCP_ALLOW_PRIVATE_MEDIA=true` switch exists for
  local upstream fixtures.
- Stream tokens are bearer capabilities: anyone with the URL can fetch that
  song's audio until the token expires. Treat player links as private.
- The proxy forwards a single `Range` header to NetEase's CDN, ignores
  multi-range requests (serving the full file instead), and never forwards the
  NetEase cookie or the MCP bearer token.
- Host playback passes signed URLs for the local stream proxy to mpv. Requests
  can select song IDs and audio levels. The IPC connection uses an inherited
  private socket. Each opt-in host has one shared player and queue.
- `MCP_PLAYER_MAC_ENABLED=true` requires authenticated MCP access even in read-only
  mode. It exposes only allowlisted Orpheus commands to the fixed NetEase bundle,
  and selected playback fields from the app's Now Playing state and queue
  snapshot. The queue belongs to the account signed into the Mac app, which may
  differ from the MCP Cookie account. No caller-supplied URLs, shell commands
  or file paths go to the app, and helper processes receive no account credentials.
  OAuth write scope and read-only restrictions still apply. The iPhone handoff
  returns song links and does not dispatch a device action.
- Playback cover thumbnails come from a bounded HTTPS NetEase image CDN
  download without credentials or redirects. A failed image fetch does not
  change the playback result.
- The optional iPhone MCP Apps card is served as a single static MCP resource.
  It embeds the returned thumbnail without loading external assets or calling
  tools in the iframe. It opens only the two declared NetEase HTTPS destinations
  for the selected song, after a user click and through the host's link API.
  It never sends credentials, navigates to a raw custom scheme, or retries a
  denied launch through a different mechanism.
- A paired Mac may expose a playback-only relay on loopback over an encrypted
  reverse SSH connection. The cloud server authenticates with a separate token
  restricted to playback tools and cannot use it to call the Mac MCP's account,
  OAuth, login, or other routes. The Mac MCP credential stays on the Mac.
  The cloud still enforces its OAuth write scope and read-only mode first.
- Playlist covers accept bounded JPEG and PNG inputs or images from the
  NetEase cover CDN. Uploads use a per-object NOS token on the fixed upload
  host. Image-service requests carry neither the account Cookie nor the MCP
  token and do not follow redirects.

### Network

- Default bind is `0.0.0.0:3456` for container compatibility. In production,
  bind to a private interface or put the server behind an HTTPS reverse proxy.
- Browser CORS is restricted to localhost and `MCP_ALLOWED_ORIGINS`.
- OAuth mode requires `MCP_PUBLIC_URL` to be an HTTPS origin. TLS termination is
  the reverse proxy's job.

### Data

- A local SQLite file stores account-scoped host playback observations,
  schedule settings and the most recent scheduled result. New database files
  use mode `0600`. A schedule result can contain song IDs and listening
  summaries. The database does not store account cookies or MCP credentials.
- Scheduled writes require a schedule created by a write-capable MCP client,
  the same verified active NetEase account, and a rechecked owned destination
  playlist. An ambiguous or interrupted write is not replayed automatically
  for that occurrence.
- OAuth authorization-code replay protection, refresh-token reuse detection and
  login rate limits are in memory; a restart clears them. Multiple replicas need
  sticky sessions or a shared store.

## Best Practices

1. Use environment variables for all secrets.
2. Run behind a reverse proxy with TLS.
3. Set `MCP_AUTH_TOKEN` even on a private network.
4. Use `MCP_READ_ONLY=true` when the client only needs reading.
5. Rotate the NetEase cookie and OAuth password periodically.
6. Monitor logs for repeated 401/403 responses and `/authorize` failures.
