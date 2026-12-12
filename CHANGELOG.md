# Changelog

All notable changes to this project will be documented in this file.

## [5.3.0] - 2026-12-13

### Security
- **Single-Lookup IP-Pinned Media & Cover Opener (DNS-Rebinding & SSRF Defense)**: Upgraded `_media_urlopen()` and `playlist_cover._image_request()` to resolve hostnames once, validate every returned IP via `_is_public_unicast_ip()` (blocking loopback, private, link-local, multicast, IPv4-mapped IPv6, and non-global RFC 6052/8215 NAT64 `64:ff9b::/96` & `64:ff9b:1::/48`), restrict remote media ports to `80`/`443` when `MCP_ALLOW_PRIVATE_MEDIA=false`, and pin the underlying TCP/TLS socket to the validated IP while preserving TLS SNI and hostname certificate verification. Required `core._media_urlopen` in `song_sketch` downloads with chunked 45s wall-clock deadline and size bounds.
- **Dotenv, Cookie & Symlink Storage Hardening**: Removed CWD `.env` lookup in `_load_dotenv()` (supporting explicit `--env` / `MCP_ENV_FILE` and skipping world-writable `.env` files on POSIX), enforced strict RFC 6265 ASCII validation on NetEase cookies/CSRF (blocking Unicode line separators `\u2028`/`\u2029`/`\x85` from `.env` injection), resolved symlinked `.env` targets in `save_cookie_to_env()` instead of replacing symlinks, and refused symlinked SQLite database paths in `MusicState` and `together/store.py`.
- **OAuth 2.1, Proxy Trust & HTTP Transport Hardening**: Separated single-use authorization code replay tracking (`_used_codes`, fail-closed) from 30-day refresh token replay tracking (`_used_refresh_tokens`) so refresh churn cannot evict active auth codes; added IPv6 `/64` rate-limit bucketing and locked-first eviction in login rate limiters; enforced RFC 8707 `resource` validation on `POST /token`, rejected duplicate OAuth query/form keys and Basic/body `client_id` conflicts, rejected Unicode control/bidi characters in `client_name`, bound `Mcp-Session-Id` and `/sse` sessions to the authenticated principal (`client_id`), required a trusted loopback/private peer IP before honoring `X-Forwarded-*`, enforced strict `Host` validation across `/login*` and OAuth endpoints without `X-Forwarded-Host` bypass, capped concurrent HTTP handler threads (`BoundedSemaphore(64)`), added `/sse` write timeouts and `/stream` framing bounds, and hardened error sanitization across tools and SQLite exceptions.

### Fixed
- **Language Normalization, Bandit Alignment & Ledger Consistency (`adaptive-mmr-bandit-v4.4`)**: Unified language alias canonicalization (`中文`/`国语`/`普通话` → `华语`, `欧美`/`英文` → `英语`, `粤语`, `日语`, `韩语`, `纯音乐`) across `recommend_music(languages=...)` steering, Bandit arm updates, and prequential offline evaluation; fixed `unblock` to reset `rec_impressions.converted = -1`, clear stale blocks on explicit positive feedback, preserve `converted = 2` (`audition`) during Bandit rebuilds, replay chronological artist block/unblock state accurately, and keep `correct_feedback` synchronized with `rec_blocks` and `updated_at`.
- **Account Pinning, Tool Contracts & Playback Reliability**: Preserved nested `_pinned_netease_cookie` generation invariants, fixed dynamic `expires_in` TTL in `resolve_song_url()`, chunked `merge_playlists()` writes by 500 tracks, enforced strict boolean validation and neutral `like=False` in `like_song()`, added `offset` pagination to `get_playlist_songs()`, suppressed false implicit `"audition"` writes for `target="ios"` and `start_paused=True`, normalized multi-artist delimiters (`,`, `/`, `、`, `&`) for macOS Now Playing matching, switched `mpv` IPC polling from `select.select` to `selectors.DefaultSelector` (`FD >= 1024` safe), decoupled `HostPlayer` audio URL resolution from the state lock, and ensured `next_song` advances past unplayable tracks.
- **Automation, Sketch & Listen Together Resilience**: Fixed DST-safe calendar scheduling and owner-scoped `tick()` checks in `MusicScheduler` (`source_agent="scheduler"`), guarded zero-variance chroma in `sketch/analysis.py` while freeing intermediate buffers in-place, validated Listen Together invite sender/payload/IDs, bounded `together_send_chat` and `together/store.py` retention, retried pre-send disconnected relay deliveries, and cleaned up temporary NIM ticket directories on `sidecar.mjs` exit.

### Performance
- **Parallel Multi-Wave Candidate Recall & Persistent SQLite L2 Metadata Cache**: Parallelized initial history + `(daily, private_radar, personal_fm)`, `(liked_details, owned_playlists)`, 1-hop & 2-hop similar-song expansion, category/album/artist recall waves, and batched seed/feedback song-detail lookups; added a 15-minute `_category_songs` cache, single-snapshot `save_recommendations`, single-transaction batch `record_recommendation_feedback`, cached `playback_widget.html`, and an L1 LRU + SQLite L2 `song_metadata_cache` with per-song singleflight deduplication.

### Added
- **Revision-Aware Feedback Sync Cursor (`since_updated_at`)**: Added `updated_at` tracking on `rec_feedback`, `last_updated_at` in `memory_sync`, and `since_updated_at` filtering on `get_feedback_history` so multi-agent sync catches in-place feedback revisions and corrections as well as newly appended rows.

## [5.2.2] - 2026-12-08

### Fixed
- **Secondary-Artist Work-Key Deduplication (`adaptive-mmr-bandit-v4.3`)**: `_work_keys()` now indexes `(canonical_title, artist)` across up to the first 3 credited artists (not only primary artist index 0), eliminating duplicate re-uploads or collaboration re-orderings (e.g. `i'm tired of feeling this way - elijah who` vs `I'm tired of feeling this way - cherishtoopain, elijah who`) across candidate ingestion, MMR, `candidate_pool`, heard checks, and disliked-song exclusion.
- **Preserved `adjacent` Tier Ratio in Explicit-Seed Runs**: Tightened single-channel unfamiliar-artist `similar` promotion into `verified` during explicit-seed runs so unfamiliar neighboring discoveries stay in `adjacent` instead of over-promoting into `verified`, restoring balanced `verified / adjacent / wildcard` mixes alongside seed-context isolation.

### Added
- **Auditable `disliked_songs` List in Taste Memory**: Added `disliked_songs` (up to 50 most recent active explicit negative-verdict tracks with `song_id`, `feedback_id`, `action`, `rating`, `scope`, `title`, `artist`, `source_agent`, `note`, `created_at`) to `get_taste_memory`, `get_user_taste_profile`, and `recommend_music(evidence_level="verbose")` while keeping `compact`/`standard` recommendation payloads lean.

## [5.2.1] - 2026-12-08

### Fixed
- **Hard Exclusion of Explicitly Disliked / Vetoed Songs (`adaptive-mmr-bandit-v4.2`)**: Any song whose latest explicit feedback verdict is negative (`dislike` / `veto` / `less_like_this` / `block_song`, `weight <= -0.8`, excluding zero-weight `playlist_rotation`/`system_cleanup` events) is now hard-excluded from both `recommendations` and `candidate_pool` — including alternate catalog editions matching its canonical work key — without harming `scope="song"` artist or style preferences (stopping explicitly rejected tracks like `elijah who - hitchuwithdawork` from resurrecting via positive artist affinity). Re-rating the track positively or calling `action="unblock"` / deleting the feedback row immediately lifts the exclusion. Surfaced `disliked_song_count` in taste memory and `filtered.explicitly_disliked` in `recommend_music`.
- **Universal Per-Artist Hard Cap (`<= 2` even for `focus_artists`)**: Capped `focus_artists` at a maximum of 2 tracks per batch in both `_mmr_rerank()` and `_select_balanced_pool()` (while keeping non-focus artists preferred at `<= 1` and hard-capped at `<= 2`), so no single artist — focused or not — can occupy 3+ slots in a recommendation list while other eligible artists exist.

## [5.2.0] - 2026-12-08

### Fixed
- **Hard Per-Artist Diversity Cap in `_mmr_rerank()` (`adaptive-mmr-bandit-v4.1`)**: Enforced a strict per-artist cap for non-focus artists inside `_mmr_rerank()` — preferring distinct artists (`<= 1` track per artist) first and falling back to a hard ceiling of `<= 2` only when no fresh artist exists in the slot pool — preventing a single high-scoring adjacent band (e.g. `Japanese Football` in a Midwest Emo batch) from taking 3+ slots in a 10-song recommendation list while keeping explicit `focus_artists` uncapped.
- **Explicit-Seed Context Isolation & Seed-Aware Wildcard Rotation**: When `seed_song_id`/`seed_song_ids` drives a recommendation (`seed_focused=True`), purely global background-feed tracks (`daily`/`private_radar`/`personal_fm`) with no artist or style overlap with the explicit seeds are now demoted (`seed_context_mismatch_demoted`) and excluded from main slots whenever seed-anchored tracks are available — stopping unrelated global hits from leaking across distinct seed contexts (e.g. a quiet Mandopop ballad appearing in a Midwest Emo seed batch). Exploration category selection and MMR tie-breaking now incorporate a deterministic `context_key` derived from the explicit seeds so distinct seed contexts rotate onto different wildcard categories even on the same day.

### Added
- **Stateless Cross-Round Deduplication (`exclude_song_ids`)**: Exposed `exclude_song_ids` (up to 100 song IDs) on `recommend_music` and `discover` workflows so callers running `track_impressions=false` multi-round tests or iterative curation can explicitly exclude previously shown tracks.
- **Caller-Visible Server & Algorithm Versioning**: Bumped algorithm to `adaptive-mmr-bandit-v4.1` and included `"server_version": "5.2.0"` directly in `recommend_music`, `get_taste_memory`, `get_recommendation_history`, `get_feedback_history`, and `get_user_taste_profile` responses.

## [5.1.0] - 2026-12-08

### Added
- **Unified Multi-Agent Feedback Sharing & Automatic Identity Attribution**:
  - Added canonical agent slug normalization (`normalize_agent_name`: e.g. `openai-mcp`/`ChatGPT` → `chatgpt`, `codex-mcp-client` → `codex`, `claude-code`, `claude`, `gemini`, `dot`, `muse`, `cherry-studio`, `cursor`, `antigravity`).
  - Server now automatically captures calling agent identity from `X-MCP-Agent` header, MCP `initialize` `clientInfo.name` (both Streamable HTTP and legacy SSE sessions), and OAuth 2.1 registered `client_name`, auto-attributing `source_agent` on `recommend_music`, `record_recommendation_feedback`, `save_recommendations`, `run_music_workflow`, `build_music_playlist`, and `play_song` whenever the caller omits it (explicit `source_agent` always wins).
  - Propagated top-level `source_agent` into inline `recommend_music(feedback=...)` items, added optional `source_agent`/`request_id` on `save_recommendations` and `discover` workflows, and persisted rated catalog tracks into `song_entities` so every agent immediately sees human-readable song titles without extra NetEase lookups.
- **Cross-Agent Conflict-Safe Deduplication & Non-Destructive Merging**:
  - Added exposure-linked cross-agent deduplication on `(owner, song_id, impression_id|request_id)` even beyond 24h so backfilling an already-logged batch from a second agent never double-counts into the Bandit.
  - Upgraded 24h same-verdict cross-agent feedback writes to preserve existing `reason_tags`, `note`, and explicit `scope` (union-merging new tags and combining distinct notes with `merged_with_existing: true`) instead of overwriting another agent's context, while real rating changes cleanly revise the row and report `previous_source_agent` / `previous_action` / `previous_rating`.
- **Shared Memory Watermarks, Agent Contributions & Incremental Sync**:
  - Surfaced `memory_sync` (`last_feedback_id`, `last_feedback_at`, `last_batch_at`, `last_active_agent`, `total_feedback_events`), `agent_contributions` (per-agent explicit/implicit/positive/negative/batch counts), `blocked_songs` details (with cached title/artist/note), `recent_batches` (with `unrated_count`), and enriched `recent_notes`/`recent_feedback` (with `feedback_id`, `source_agent`, `title`, `event_origin`) across `get_taste_memory`, `get_user_taste_profile`, and `recommend_music`'s `decision_context.shared_memory_sync` (including `recent_other_agent_notes` and `pending_unrated_batches`).
  - Added `since_feedback_id` (ascending monotonic cursor + `latest_feedback_id`), `exclude_source_agent`, and cached song `title` enrichment to `get_feedback_history`, plus `source_agent` / `exclude_source_agent` filtering and nested `source_agent` on `get_recommendation_history`.
  - Updated MCP `initialize` `instructions` with the unified multi-agent feedback sharing protocol and added `tests/test_multi_agent_sync.py`.

## [5.0.3] - 2026-12-08

### Security
- **Web `/login` & Session Hardening**: Blocked all `/login` routes under `MCP_READ_ONLY=true`; switched `WebLoginManager` to a per-process random 32-byte signing key paired with a bounded server-side active-session allowlist (`verify_session` / `revoke_session`); honored `X-Forwarded-Proto: https` (when `MCP_TRUST_PROXY=true`) for `Secure` cookies and origin checks; logged failed login attempts and lockouts.
- **Stream Proxy SSRF, MIME, CSP & Header Hardening**: Rejected alternate IPv4 encodings (`127.1`, `2130706433`, `0x7f000001`), single-label hostnames, and internal suffixes (`.localhost`, `.local`, `.internal`, `.home.arpa`, etc.) in `_valid_media_url()`, added DNS resolution checks against non-global IPs at connect and redirect time (`_check_media_host_dns()`), allowlisted safe audio MIME types, added `Content-Security-Policy: default-src 'none'; sandbox` + `Content-Disposition: inline; filename="track"`, and sanitized CR/LF header values.
- **HTTP Transport & OAuth DoS Hardening**: Flattened all `X-Forwarded-For` header lines (`get_all`) to prevent multi-header rate-limit spoofing; added loopback `Host` header DNS-rebinding protection; switched route parsing to `urlsplit`; bounded JSON-RPC batch size (`MAX_BATCH_SIZE=32`), SSE sessions (`MAX_SSE_SESSIONS=32`), SSE per-session queue (`MAX_SSE_QUEUE=64`), chunk counts/wire bytes, and nested JSON `RecursionError`; replaced OAuth `_used_codes` linear scan with a bounded min-heap and added per-client refresh rotation rate limiting; expanded `/authorize` consent copy; warned when OAuth signing falls back to `MCP_AUTH_TOKEN`.
- **Read-Only Scope Write Isolation**: Enforced `allow_feedback_write` and `track_impressions=False` dry-run guards across both `recommend_music` and `run_music_workflow` so `netease.read` OAuth tokens and dry-runs never mutate SQLite (`rec_impressions`, `rec_batches`, `rec_feedback`, or `reconcile_implicit_conversions`); fixed `_verified_playback_uid()` to never trust unverified `NETEASE_UID` under `_pinned_netease_cookie()`.

### Fixed
- **SQLite Concurrency, Schema Integrity & Scheduler Resilience**: Enabled `WAL` mode, `synchronous=NORMAL`, `busy_timeout=15000`, and `BEGIN IMMEDIATE` on all `MusicState` writes; upgraded `rec_experiment_arms` to `PRIMARY KEY (owner, arm_id)` with automatic lossless migration and 500-row cap; added partial `UNIQUE` idempotency index (`rec_feedback_owner_idem_uniq`) plus missing query indexes; fixed exposure stage lookup & cross-owner `impression_id` collision; fixed single-song `unblock` no longer clearing artist blocks/bandit; fixed `correct_feedback` syncing `rec_blocks` and preserving weights when `action=None`; fixed `rebuild_bandit` replaying `converted=2` and bounded `rec_bandit` size; required `>= 2` `>= 60s` plays for `local_repeat` and protected explicit ratings from implicit `short_skip`; eliminated N+1 queries in `get_recommendation_history`; caught all unexpected exceptions in `MusicScheduler.start()` and null-guarded `lease_until`.
- **Recommender, Evidence, Metadata & Offline Eval Accuracy**: Moved all `recommend_music` parameter checks ahead of inline feedback execution; unified canonicalization/variant matching (including `speed up`), alias/ISRC/secondary-artist heard filtering, and bounded 2nd-pass metadata enrichment so unenriched candidates cannot bypass dislikes/steering; stopped caching partial `_fetch_owned_playlists_cached` failures; fixed `_pull_category` artist counting, `req_styles` instrumental/classical checks, `tempo_range` profile conflict, untrusted string sanitization, and `get_user_taste_profile` negative/local-session coverage; parallelized initial history and daily/radar/FM recall channels and skipped hot-path prequential AUC replay inside `recommend_music`; fixed `music_eval` latest-feedback-wins, NDCG@10, `recall_at_k`/`save_rate` bounds, variant fallback, and empty report schema; cloned cached `SongMetadata` entries; fixed `analyze_listening_sessions` same-source replay dedupe, stable `session_id`, and word-boundary feature matching.
- **Listen Together & Sketch Hardening**: Required `msg_type_ == 100` in `decode_playback()` (blocking plain-chat playback spoofing); stripped `NETEASE_*`/`MCP_*`/`TOGETHER_*`/`COMPANION_*` from `NimSidecar` env; synchronized `waiters` access, EOF wakeup, and child reaping in `NimSidecar`; eliminated `_enter_room()` lock-order deadlock, snapshotted room state under lock, tracked cookie hot-reload in `TogetherWorker`, wrapped `sync_state()` calls in `NeteaseApiError`, and opened `TOGETHER_RAW_LOG` with `O_NOFOLLOW`/`0o600`; serialized `sidecar.mjs` commands, eliminated unread stderr pipe deadlock, and added disconnect/timeout self-exit to `ticket.mjs`; hardened `together/store.py` (`0o700`/`0o600`, WAL, `inbox_relay_id` index), `together/api.py` (bare `MUSIC_U`, numeric `song_id`), `together/relay.py` (per-event 4xx isolation and independent reply collection), and `sketch/__init__.py` (URL check before spawning helper thread).

### Added
- **Complete MCP Tool Annotations & CI**: Added explicit `annotations` (`readOnlyHint` / `destructiveHint`) across all 83 core tools plus `together_*` and `song_sketch`, updated `SECURITY.md` / `README.md` / `.env.example`, removed dead `_related_album_songs`, added `.github/workflows/ci.yml`, and added comprehensive regression tests in `tests/test_audit_fixes.py`.

## [5.0.2] - 2026-12-08

### Fixed
- **Multi-Account Switch Isolation (`NETEASE_UID` & Account Caches)**: `apply_netease_cookie()` now clears `NETEASE_UID` (module global + `os.environ`) alongside `_UID_CACHE`, `_VERIFIED_ACCOUNT`, `_STREAM_CACHE`, `_LYRIC_CACHE`, and recommender per-account caches (`invalidate_account_caches()` clearing `_OWNED_LIBRARY_CACHE` and `_LIKED_DETAILS_CACHE`), while `save_cookie_to_env()` drops stale `NETEASE_UID` entries from `.env`. In `recommender.py`, `_resolve_account_identity()` prefers the verified cookie UID over a potentially stale `NETEASE_UID`, and `_verified_account_identity()` no longer holds `_VERIFIED_ACCOUNT_LOCK` across network lookups.
- **Per-Owner `listening_sessions` Primary Key & Migration**: Upgraded `listening_sessions` to `PRIMARY KEY (owner, session_id)` with `ON CONFLICT (owner, session_id) DO UPDATE`, added automatic lossless table migration in `MusicState._prepare()` for existing SQLite databases, and included `owner` in the `analyze_listening_sessions()` `session_id` hash.
- **Bandit-Driven Exploration without Hardcoded Genre Bias**: Removed the hardcoded `-0.45` penalty and rotation exclusion on `"古典"` in `_pick_exploration_genres()`, cleaned developer-specific hints from `_CLASSICAL_HINTS`, and scoped implicit mood anti-classical-flooding to `cat_name != "古典"` so wildcard exploration of classical music works normally while per-user Bandit feedback governs suppression.
- **Multi-UID Regression Suite**: Added `tests/test_multi_user_isolation.py` and expanded `tests/test_core.py` / `tests/test_qrlogin.py` verifying feedback/block/fatigue isolation, cold-start behavior, hot account switching, `listening_sessions` legacy PK migration, offline evaluation isolation, and Bandit-driven genre exploration.

## [5.0.1] - 2026-12-04

### Fixed
- **P0 Listening Evidence Confidence Semantics**: Replaced misleading `match_confidence: 1.0` on `"unheard"` tracks with `match_confidence: null`, bounded `negative_match_confidence` (`<= 0.92`, reflecting `external_players_visible: false` and actual `search_coverage`), `searched_sources`, and `unresolved_match_candidates` (surfacing same-title different-artist collisions transparently without falsely marking them heard); wired real `by_isrc` indexing.
- **Version Tag Misclassification**: Fixed `(Album Version)` / `(Single Version)` / `完整版` being tagged as `"edit"` — studio album cuts now stay `"studio"` while `Radio Edit` / `Single Edit` / `Short Edit` remain `"edit"`.
- **Feature Trust Tiers & Perceptual Acoustic Slots**: Added explicit `trust_tier` (`high` / `medium_high` / `medium` / `low` / `unverified`) to every `music_features` provenance field and reserved honest `null` perceptual slots (`perceived_loudness`, `arrangement_density`, `dynamic_range`, `timbral_intensity`) decoupled from tag-inferred `energy` and BPM.
- **6-State Exposure Fatigue & Repeat Breakdown**: Differentiated fatigue across `unrated`, `audited/okay`, `liked`, and `disliked/skipped` states; added 4-state `repeat_exposure_breakdown`, explicit `hit_rate` vs `hit_rate_of_all_explicit` denominator definitions, and controlled 4-arm experiment evaluation (`evaluate_four_arm_experiment` + `rec_experiment_arms` table) with automatic `insufficient_samples` flagging.
- **Token Budget & MCP Metadata Accuracy**: Slimmed `compact` (Stage-1 triage) and `standard` payloads + compact JSON serialization in `call_tool`, added `recommendation_batch_id` lookup to `get_candidate_evidence` and `get_candidate_relations`, set truthful `readOnlyHint: false` on `recommend_music` (while keeping it allowed under `netease.read` and all 7 query tools `readOnlyHint: true`), and enforced `Cache-Control: no-store` on `/mcp` responses.

## [5.0.0] - 2026-12-04

### Added
- **LLM-Oriented Music Recommendation Decision Infrastructure (`adaptive-mmr-bandit-v4.0`)**: Upgrades MCP from a black-box recommender into a transparent evidence & ledger engine designed for cloud LLM co-reasoning (`ChatGPT`, `Gemini`, `Claude`, `Muse`, `Dot`).
- **Structured `candidate_evidence` Chain** (`server/mcp-server/music_evidence.py`, `recommender.py`):
  - Unified `song` entity (`canonical_id`, `duration_ms`, `aliases`, `version_tag`, `origin_song_id`, alternate `versions`, honest `isrc: null` when NetEase omits ISRC).
  - Per-channel `retrieval_evidence` (`channel`, 1-indexed `rank`, `raw_score`, `channel_confidence`, `source_song_id/title`, real `source_playlist_id/name` from `_category_songs` and Private Radar, `relation`, `co_occurrence_count`) plus `inclusion_reason` and `filter_rerank_notes`.
  - Explainable 8-state `listening_evidence` (`exact_id`, `isrc_match`, `canonical_match`, `title_artist_match`, `version_match`, `probable_match`, `unheard`, `unknown`) with owned-playlist membership details and version consistency flags — never treating title-only coincidence across different artists as heard.
  - Provenance-tagged `music_features` (`{value, source, confidence, updated_at}`) separating provider fields (`netease_wiki` BPM/genre/mood/language) from transparent low-confidence heuristic inferences (`inferred_from_tags*`) and honest `null` (`loudness`, missing attributes) — never fabricating DSP measurements.
  - Real `preference_evidence` (bandit affinities across song/artist/style/mood/tag/channel/language/decade), `exposure_history`, and pre/post-MMR `ranking` audit.
- **Full 6-Stage Exposure & Feedback Audit Ledger** (`music_state.py`):
  - Unique `request_id`, `recommendation_batch_id`, and per-item `impression_id` persisted via additive, rollback-safe SQLite tables (`rec_batches`, `rec_exposure_events`, `song_entities`, `listening_sessions`) and nullable audit columns on `rec_feedback` (`request_id`, `impression_id`, `source_agent`, `source_channel`, `event_origin`).
  - Explicit 6-stage lifecycle (`candidate → generated → delivered → impression → played → feedback`), historical feedback correction/deletion (`correct_feedback_id` + deterministic `rebuild_bandit`), and strict guards ensuring playlist rotation/removal and unplayed exposures never generate negative preference feedback.
- **Session-Level Listening Analysis & Candidate Musical Relations**:
  - `analyze_listening_sessions` merges local measured playback (`actual_play_duration`, `completion_ratio`, `skip_status`) with NetEase recent snapshots (`actual_play_duration: null`, `skip_status: "unknown"`), detects in-session style shifts, and outputs conservative confidence-calibrated context labels.
  - `compute_candidate_relations` computes Top-K (default 3) or full-matrix pairwise relations (`same_artist`, `same_album`, `same_genre`, `same_subgenre`, `similar_mood`, `similar_features`, `similar_song_link`, `recording_version`), `intra_list_diversity`, `genre_clusters`, `repeated_artists`, and `bridge_candidates`.
- **Layered `recommend_music` API & 7 New Read-Only MCP Tools (`76 → 83` core tools)**:
  - `recommend_music` adds `evidence_level` (`compact | standard | verbose`), `include_session_context`, `include_relations`, `include_exposure_history`, `styles`, `tempo_range`, `exclude_recent_exposures`, `source_agent`, `strategy_variant` (`mcp_raw | llm_reranked | llm_curated`), and concise `decision_context` brief.
  - Added 7 read-only on-demand tools: `get_candidate_evidence`, `get_listening_evidence`, `get_recommendation_history`, `get_feedback_history`, `get_listening_sessions`, `get_candidate_relations`, `get_user_taste_profile`.
- **Offline Evaluation & Experiment Comparison Framework** (`server/mcp-server/music_eval.py`):
  - Computes all 11 metrics (`precision_at_10`, `ndcg_at_10`, `recall_at_k`, `novelty`, `catalog_coverage`, `intra_list_diversity`, `duplicate_rate`, `repeat_exposure_rate`, `negative_feedback_rate`, `skip_rate`, `save_rate`), separates explicit vs implicit outcomes, compares `mcp_raw` / `llm_reranked` / `llm_curated`, and provides deterministic A/B regression comparison.

## [4.5.1] - 2026-12-04

### Fixed
- **Owned-Playlist Heard Coverage (`adaptive-mmr-bandit-v3.1`)**: Parallel-loads and caches track IDs and canonical `(title, artist)` work keys across all owned non-liked playlists (invalidated automatically on playlist edits), so songs already sitting in personal curated playlists (e.g. `The Get Up Kids - Better Half`) are never falsely recommended as unheard.
- **Non-Music Functional Audio Gate**: Filters out sleep brainwaves (`432 Hz`, `Alpha/Theta/Delta Waves`, `Binaural`), white noise / ASMR / meditation soundscapes, study-room background loops, and spoken-word podcasts across both playlist titles and all recall channels (with automatic fallback from `"安静"` to `"治愈"`/`"夜晚"` when sleep/study noise dominates).
- **Seed-Driven Contextual Isolation & Overnight Rotation**: When explicit `seed_song_ids` are supplied, expands recall via 2-hop `similar` neighbors + seed-artist sibling works + related albums while attenuating static global `daily`/`private_radar`/`personal_fm` feeds (`0.52×`) so different seed runs no longer share a static background pool; extended primary daily-rotation fatigue to a full 36h window (`0.95 -> 6.8`) and strengthened soft pool rotation (`0.55 × shown`).
- **Strict Context-Aware `verified` Calibration**: Disqualifies mood-conflicting tracks (e.g. loud rap in `"安静"` mode) and unaligned generic `daily`+`private_radar` tracks from `verified`, requiring familiar/learned artists, cross-paradigm corroboration, or specific sub-style evidence rather than broad macro-family matches.

## [4.5.0] - 2026-12-04

### Added
- **Canonical Work-Entity & Version Deduplication (`adaptive-mmr-bandit-v3.0`)**: Normalizes track titles and artist names (Unicode NFKC, accent folding, edition/Remaster/Live/feat stripping) across liked/recent/all-time/weekly heard history so cross-ID re-issues (e.g. `Locked Out` alternate catalog IDs) are caught as already heard, instrumental/karaoke (`伴奏`/`Instrumental`/`Off Vocal`) variants are dropped unless requested, and studio originals win over Live/Remaster duplicates.
- **Stratified 4-Layer Taste Profile & Multi-Language Coverage**: Expands `profile` sampling from 5 seeds to ~30 diverse tracks across `explicit_positive` (1.5×), `recent` (1.2×), `liked` (0.8×), and `all_time` (0.5×) layers plus a separate `negative_profile`, and automatically ensures major languages in the user's weighted profile (or `languages` steering) receive taste-aligned seed recall.
- **Discovery Category Cooldown & Multi-Direction Wildcards**: Persists category exploration history in `rec_category_cooldown` with 3-day decay so wildcards rotate across 17 verified NetEase genres instead of repeating one category, and pulls 2 distinct genres when `wildcard_slots >= 2`.
- **Balanced MMR `candidate_pool` & Soft Cross-Run Pool Rotation**: Applies artist, canonical work-key, style-family, and wildcard caps to `candidate_pool`, and tracks pool exposures (`exposure_kind='pool'`) separately from primary deliveries for gentle rotation without contaminating taste or conversion stats.
- **Calibrated Scoring, Quality Floor, Idempotency & Offline Evaluation**: Smoothly bounds `learned_affinity` via `tanh`, adds per-item `quality_score` (0–1) and `confidence` (`high`/`medium`/`low`), avoids padding slots with severely low-quality fillers (`filtered.below_quality_floor`), adds `batch_id`/`idempotency_key` + 24h deduplication & same-day rating revision, adds replayable `rebuild_bandit` / `purge_legacy_playlist_removals`, and surfaces `quality_metrics` + chronological prequential `offline_eval` (`pairwise_auc`) inside `get_taste_memory`.

### Fixed
- **P0 Feedback Semantics Pollution**: Removed the implicit `dislike` hook from `remove_from_playlist` so playlist cleanup and daily playlist rotation never poison user taste memory or overwrite positive ratings.
- **Noisy Encyclopedia Style Damping**: Dampened auto-inferred single-song wiki `style` (0.45×) and `mood` (0.55×) attribution relative to explicitly stated user/LLM dimensions so occasional NetEase mistagging cannot hijack bandit preferences.

## [4.4.3] - 2026-12-03

### Added
- `recommend_music(track_impressions=false)` option for agent testing and multi-pass candidate generation without incrementing `rec_impressions` fatigue counters.
- Dedicated `impression` (aliases `shown`, `delivered`) and `audition` (aliases `preview`, `trial`) actions in `record_recommendation_feedback`, cleanly separating candidate generation, delivered user exposure, neutral trial listens (`converted=2`, `weight=0`), and genuine taste conversion.
- Optional `endorse` (default `false`) and `track_impressions` (default `true`) flags on `save_recommendations`, plus an actionable diagnostic warning when a `seed_song_id` resolves to an unlinked NetEase cloud/removed track stub (`t=1`, `name=null`).

### Fixed
- Raised progressive fatigue escalation for repeatedly exposed unconverted tracks (`shown_count >= 3`, up to `-6.5` within 6h and `-4.8` within 3d) so high-affinity `verified` picks rotate cleanly instead of saturating around `-2.2`.
- Switched `play_song`'s implicit hook from premature positive `+0.5` (`play`, `converted=1`) to neutral `audition` (`converted=2`, `weight=0`), keeping single previews eligible for later `<20s` skip or `>=90s`/replay conversion detection.
- Changed `save_recommendations` default post-save hook from premature `+0.6` (`save`) to deduped neutral delivery exposure (`impression`), preventing untested curated playlists from inflating taste weights.

## [4.4.2] - 2026-12-03

### Added
- `update_playlist_privacy` write tool to switch owned playlists between public
  (`privacy=0` / `public=true`) and private (`privacy=10` / `public=false`) via
  eapi `/api/playlist/update/privacy` with weapi fallback.
- Visibility labels (`[private]` / `[public]`) in `list_my_playlists`.

### Fixed
- `delete_playlist` now falls back to eapi `/api/playlist/remove` when weapi is
  rejected, blocks deleting the built-in Liked Songs playlist, and explains
  using `subscribe_playlist(subscribe=False)` for collected playlists.
- Fixed 3-tier recommendation classification (`verified` / `adjacent` /
  `wildcard`) so missing seed metadata never collapses `similar` tracks into
  `wildcard` and `adjacent` is actively populated; enforced both floor and
  ceiling on `wildcard_slots` in MMR reranking.
- Capped and filtered implicit mood/wildcard category recall (e.g. `"安静"`) to
  prevent Classical piano playlists (Bach/Mozart/Glenn Gould) from flooding
  recommendations when the user does not listen to Classical.
- Strengthened negative tag and style learning with asymmetric loss aversion,
  style-family matching, semantic Chinese tag expansion, and pre-1985 era
  down-ranking when retro/mature tags are negatively rated.

## [4.4.1] - 2026-12-03

### Added
- Batch structured feedback (`items: [...]`), 1-5 numeric `rating` / tier aliases,
  quantified `reason_tags` (learned as a dedicated bandit dimension), and granular
  `scope` (`song` / `vibe` / `full`) on `record_recommendation_feedback`.
- Optional write-gated inline `feedback` array on `recommend_music` so callers
  can submit ratings and fetch the next adapted batch in a single round-trip.
- Explicit 3-tier portfolio allocation (`verified`, `adjacent`, `wildcard`) with
  configurable `wildcard_slots` (default 1-2 out-of-circle picks even in
  `balanced` mode) and `portfolio_mix` reporting.
- Automatic negative implicit learning when removing previously recommended
  tracks via `remove_from_playlist`, plus chronic-ignore decay.
- Support for `MCP-Protocol-Version: 2026-07-28` on Streamable HTTP requests.

### Fixed
- Single audition plays in `recent_plays` are now recorded as neutral `audited`
  impressions instead of inflating positive bandit rewards (`alpha`), preventing
  disliked tracks the user merely listened to once from reinforcing themselves.
- Automated playlist builds (`build_music_playlist` / scheduled `discover`) no
  longer self-reward un-auditioned tracks as explicit saves.
- Automatic SQLite schema migration adds new structured feedback columns to
  existing `music-agent.sqlite` databases without data loss.

## [4.4.0] - 2026-12-03

### Added
- Spotify-inspired, self-evolving recommendation engine (`recommender.py`,
  `adaptive-mmr-bandit-v2`) with 7 recall channels: multi-seed similar songs,
  daily recommendations, Private Radar, Personal FM, category/mood playlists,
  deep-cut related-artist albums, and caller-supplied `llm_candidates`.
- LLM co-reasoning protocol on `recommend_music`: accepts steering parameters
  (`mode: familiar|balanced|explore`, `novelty`, `seed_song_ids`, `moods`,
  `languages`, `decades`, `tempo`, `focus_artists`, `avoid_artists`,
  `llm_candidates`, `candidate_pool_size`) and returns scored `candidate_pool`,
  `score_breakdown`, short-term vs long-term `taste_snapshot`,
  `learned_preferences`, and `co_reasoning_guide` so ChatGPT, Gemini, Muse,
  and other MCP clients can apply their own musical reasoning.
- Persistent time-decayed Beta-Bernoulli bandit & taste memory in SQLite
  (`music_state.py`), with new MCP tools `record_recommendation_feedback`
  (write-gated) and `get_taste_memory` (read-only), plus automatic implicit
  learning on likes, saves, recommended plays, impression conversions, and
  early local skips.

### Changed
- Replaced static `max(score)` and ascending `song_id` tie-breaking with
  diminishing-returns multi-source co-occurrence fusion, candidate encyclopedia
  feature matching, impression-fatigue rotation, daily rotating tie-breaking,
  and greedy MMR diversity reranking to prevent artist and album clumping.
- Extended `discover` workflow options to accept `familiar` mode, `novelty`,
  `moods`, `languages`, `decades`, `tempo`, `focus_artists`, and `avoid_artists`.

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
