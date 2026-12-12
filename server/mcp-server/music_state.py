"""Local SQLite storage for account-specific listening events, taste learning, and automation."""

import json
import math
import os
import re
import sqlite3
import threading
import time
from contextlib import closing, contextmanager

_AGENT_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]+")
_AGENT_ALIAS_RULES = (
    (re.compile(r"^(?:openai[-_\s]?(?:mcp|connector)?(?:[-_\s/].*)?|chatgpt(?:\.com)?(?:[-_\s/].*)?)$", re.IGNORECASE), "chatgpt"),
    (re.compile(r"^claude[-_\s]?code(?:[-_\s/].*)?$", re.IGNORECASE), "claude-code"),
    (re.compile(r"^claude(?:\.ai)?(?:[-_\s]?(?:ai|desktop))?(?:[-_\s/].*)?$", re.IGNORECASE), "claude"),
    (re.compile(r"^codex(?:[-_\s/].*)?$", re.IGNORECASE), "codex"),
    (re.compile(r"^gemini(?:[-_\s/].*)?$", re.IGNORECASE), "gemini"),
    (re.compile(r"^dot(?:[-_\s/].*)?$", re.IGNORECASE), "dot"),
    (re.compile(r"^muse(?:[-_\s/].*)?$", re.IGNORECASE), "muse"),
    (re.compile(r"^cherry[-_\s]?studio(?:[-_\s/].*)?$", re.IGNORECASE), "cherry-studio"),
    (re.compile(r"^cursor(?:[-_\s/].*)?$", re.IGNORECASE), "cursor"),
    (re.compile(r"^antigravity(?:[-_\s/].*)?$", re.IGNORECASE), "antigravity"),
    (re.compile(r"^scheduler(?:[-_\s/].*)?$", re.IGNORECASE), "scheduler"),
)
_GENERIC_CLIENT_NAMES = frozenset({"mcp client", "mcp-client", "unknown", "client", "default"})


def normalize_agent_name(raw):
    """Canonicalize an agent or MCP-client identifier to a clean lowercase slug, or None."""
    if not isinstance(raw, str):
        return None
    cleaned = " ".join(_AGENT_CTRL_RE.sub(" ", raw).split()).strip()
    if not cleaned:
        return None
    low = cleaned.casefold()
    if low in _GENERIC_CLIENT_NAMES:
        return None
    for pattern, canonical in _AGENT_ALIAS_RULES:
        if pattern.fullmatch(low):
            return canonical
    slug = re.sub(r"[\s/]+", "-", low)
    slug = re.sub(r"[^0-9a-zA-Z_\u4e00-\u9fff.:-]+", "", slug).strip(".-_:")
    return slug[:60] if slug else None

PRIOR_ALPHA = 2.0
PRIOR_BETA = 2.0
BANDIT_HALF_LIVES = {
    "source": 30 * 86400.0,
    "artist": 45 * 86400.0,
    "style": 45 * 86400.0,
    "mood": 45 * 86400.0,
    "tag": 45 * 86400.0,
    "language": 60 * 86400.0,
    "decade": 60 * 86400.0,
    "song": 60 * 86400.0,
}
RATING_TO_ACTION = {
    5: "love",
    4: "like",
    3: "okay",
    2: "dislike",
    1: "veto",
}
TIER_ALIASES = {
    "very_like": "love",
    "loved": "love",
    "great": "love",
    "good": "like",
    "ok": "okay",
    "neutral": "okay",
    "meh": "okay",
    "bad": "dislike",
    "reject": "veto",
    "strong_dislike": "veto",
    "shown": "impression",
    "expose": "impression",
    "exposed": "impression",
    "deliver": "delivered",
    "preview": "audition",
    "trial": "audition",
    "audited": "audition",
    "played": "audition",
}
FEEDBACK_WEIGHTS = {
    "love": 1.6,
    "save": 0.6,
    "more_like_this": 1.1,
    "like": 1.0,
    "complete": 0.9,
    "play": 0.5,
    "okay": 0.15,
    "delivered": 0.0,
    "impression": 0.0,
    "audition": 0.0,
    "skip": -0.6,
    "less_like_this": -1.0,
    "dislike": -1.1,
    "veto": -1.8,
    "block_song": -2.5,
    "block_artist": -2.5,
    "unblock": 0.0,
}
EXPOSURE_STAGES = ("candidate", "generated", "delivered", "impression", "played", "feedback")
EXPOSURE_STAGE_ORDER = {stage: idx for idx, stage in enumerate(EXPOSURE_STAGES)}
EVENT_ORIGINS = frozenset({
    "user_explicit",
    "user_skip",
    "user_complete",
    "user_repeat",
    "user_save",
    "agent_judgment",
    "system_cleanup",
    "playlist_rotation",
    "implicit_playback",
    "exposure_lifecycle",
})
_DIMENSION_SCALES = {
    "song": 1.0,
    "source": 0.85,
    "artist": 0.8,
    "style": 0.7,
    "mood": 0.6,
    "tag": 0.75,
    "language": 0.4,
    "decade": 0.4,
}
_SCOPE_MULTIPLIERS = {
    "song": {
        "song": 1.0, "tag": 0.85, "source": 0.6, "artist": 0.0,
        "style": 0.0, "mood": 0.25, "language": 0.0, "decade": 0.0,
    },
    "vibe": {
        "song": 1.0, "tag": 0.9, "source": 0.65, "artist": 0.25,
        "style": 0.25, "mood": 0.6, "language": 0.15, "decade": 0.2,
    },
    "full": {
        "song": 1.0, "tag": 1.0, "source": 1.0, "artist": 1.0,
        "style": 1.0, "mood": 1.0, "language": 1.0, "decade": 1.0,
    },
}
_FEEDBACK_MIGRATIONS = (
    ("rating", "INTEGER"),
    ("reason_tags", "TEXT"),
    ("scope", "TEXT"),
    ("origin", "TEXT NOT NULL DEFAULT 'explicit'"),
    ("artists_json", "TEXT"),
    ("styles_json", "TEXT"),
    ("moods_json", "TEXT"),
    ("sources_json", "TEXT"),
    ("explicit_dims_json", "TEXT"),
    ("idempotency_key", "TEXT"),
    ("request_id", "TEXT"),
    ("impression_id", "TEXT"),
    ("source_agent", "TEXT"),
    ("source_channel", "TEXT"),
    ("event_origin", "TEXT"),
    ("updated_at", "REAL"),
)
_IMPRESSION_MIGRATIONS = (
    ("exposure_kind", "TEXT NOT NULL DEFAULT 'primary'"),
)
_MAX_FEEDBACK_ROWS = 2000
_MAX_IMPRESSION_ROWS = 1000
_MAX_POOL_IMPRESSION_ROWS = 400
_MAX_BATCH_ROWS = 500
_MAX_EXPOSURE_EVENT_ROWS = 4000
_MAX_SONG_ENTITY_ROWS = 5000
_MAX_METADATA_CACHE_ROWS = 15000
_MAX_LISTENING_ROWS = 50000
_MAX_SESSION_ROWS = 300

_STATE_SCHEMA = """
    CREATE TABLE IF NOT EXISTS listening (
        owner TEXT NOT NULL,
        event_id TEXT NOT NULL,
        song_id TEXT NOT NULL,
        started_at REAL NOT NULL,
        seconds REAL NOT NULL,
        PRIMARY KEY (owner, event_id)
    );
    CREATE INDEX IF NOT EXISTS listening_history ON listening(owner, started_at);
    CREATE INDEX IF NOT EXISTS listening_song ON listening(owner, song_id);
    CREATE TABLE IF NOT EXISTS schedules (
        id TEXT PRIMARY KEY,
        owner TEXT NOT NULL,
        workflow TEXT NOT NULL,
        options TEXT NOT NULL,
        playlist_id TEXT,
        cadence TEXT NOT NULL,
        anchor TEXT NOT NULL,
        enabled INTEGER NOT NULL DEFAULT 1,
        next_run REAL NOT NULL,
        last_run REAL,
        last_status TEXT,
        last_result TEXT,
        run_id TEXT,
        lease_until REAL
    );
    CREATE INDEX IF NOT EXISTS schedules_due ON schedules(owner, enabled, next_run);
    CREATE TABLE IF NOT EXISTS rec_feedback (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        owner TEXT NOT NULL,
        created_at REAL NOT NULL,
        action TEXT NOT NULL,
        song_id TEXT,
        artist TEXT,
        style TEXT,
        mood TEXT,
        language TEXT,
        decade TEXT,
        source TEXT,
        weight REAL NOT NULL,
        note TEXT,
        rating INTEGER,
        reason_tags TEXT,
        scope TEXT,
        origin TEXT NOT NULL DEFAULT 'explicit',
        artists_json TEXT,
        styles_json TEXT,
        moods_json TEXT,
        sources_json TEXT,
        explicit_dims_json TEXT,
        idempotency_key TEXT,
        request_id TEXT,
        impression_id TEXT,
        source_agent TEXT,
        source_channel TEXT,
        event_origin TEXT,
        updated_at REAL
    );
    CREATE INDEX IF NOT EXISTS rec_feedback_owner_time ON rec_feedback(owner, created_at DESC);
    CREATE INDEX IF NOT EXISTS rec_feedback_owner_song ON rec_feedback(owner, song_id);
    CREATE TABLE IF NOT EXISTS rec_bandit (
        owner TEXT NOT NULL,
        dimension TEXT NOT NULL,
        key TEXT NOT NULL,
        alpha REAL NOT NULL,
        beta REAL NOT NULL,
        updated_at REAL NOT NULL,
        PRIMARY KEY (owner, dimension, key)
    );
    CREATE INDEX IF NOT EXISTS rec_bandit_owner ON rec_bandit(owner, dimension);
    CREATE INDEX IF NOT EXISTS rec_bandit_owner_updated ON rec_bandit(owner, updated_at DESC);
    CREATE TABLE IF NOT EXISTS rec_impressions (
        owner TEXT NOT NULL,
        song_id TEXT NOT NULL,
        last_shown_at REAL NOT NULL,
        shown_count INTEGER NOT NULL DEFAULT 1,
        sources TEXT NOT NULL DEFAULT '[]',
        artists TEXT NOT NULL DEFAULT '[]',
        styles TEXT NOT NULL DEFAULT '[]',
        moods TEXT NOT NULL DEFAULT '[]',
        language TEXT,
        decade TEXT,
        converted INTEGER NOT NULL DEFAULT 0,
        exposure_kind TEXT NOT NULL DEFAULT 'primary',
        PRIMARY KEY (owner, song_id)
    );
    CREATE INDEX IF NOT EXISTS rec_impressions_owner ON rec_impressions(owner, last_shown_at DESC);
    CREATE INDEX IF NOT EXISTS rec_impressions_owner_kind_time ON rec_impressions(owner, exposure_kind, last_shown_at DESC);
    CREATE TABLE IF NOT EXISTS rec_blocks (
        owner TEXT NOT NULL,
        kind TEXT NOT NULL,
        value TEXT NOT NULL,
        created_at REAL NOT NULL,
        note TEXT,
        PRIMARY KEY (owner, kind, value)
    );
    CREATE TABLE IF NOT EXISTS rec_category_cooldown (
        owner TEXT NOT NULL,
        category TEXT NOT NULL,
        last_explored_at REAL NOT NULL,
        explore_count INTEGER NOT NULL DEFAULT 1,
        PRIMARY KEY (owner, category)
    );
    CREATE TABLE IF NOT EXISTS rec_batches (
        request_id TEXT PRIMARY KEY,
        owner TEXT NOT NULL,
        batch_id TEXT NOT NULL,
        created_at REAL NOT NULL,
        algorithm_version TEXT NOT NULL,
        mode TEXT,
        constraints_json TEXT,
        strategy_variant TEXT NOT NULL DEFAULT 'mcp_raw',
        track_impressions INTEGER NOT NULL DEFAULT 1,
        candidate_count INTEGER NOT NULL DEFAULT 0,
        delivered_count INTEGER NOT NULL DEFAULT 0,
        source_agent TEXT,
        decision_context_json TEXT
    );
    CREATE INDEX IF NOT EXISTS rec_batches_owner_time ON rec_batches(owner, created_at DESC);
    CREATE INDEX IF NOT EXISTS rec_batches_owner_batch ON rec_batches(owner, batch_id);
    CREATE TABLE IF NOT EXISTS rec_exposure_events (
        impression_id TEXT PRIMARY KEY,
        request_id TEXT NOT NULL,
        batch_id TEXT NOT NULL,
        owner TEXT NOT NULL,
        song_id TEXT NOT NULL,
        canonical_id TEXT,
        stage TEXT NOT NULL DEFAULT 'delivered',
        rank_pos INTEGER,
        tier TEXT,
        final_score REAL,
        retrieval_json TEXT,
        evidence_json TEXT,
        source_agent TEXT,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL
    );
    CREATE INDEX IF NOT EXISTS rec_exposure_owner_time ON rec_exposure_events(owner, created_at DESC);
    CREATE INDEX IF NOT EXISTS rec_exposure_owner_song ON rec_exposure_events(owner, song_id, created_at DESC);
    CREATE INDEX IF NOT EXISTS rec_exposure_owner_req ON rec_exposure_events(owner, request_id);
    CREATE INDEX IF NOT EXISTS rec_exposure_owner_stage ON rec_exposure_events(owner, stage);
    CREATE TABLE IF NOT EXISTS song_entities (
        song_id TEXT PRIMARY KEY,
        canonical_id TEXT NOT NULL,
        title TEXT,
        artist TEXT,
        album TEXT,
        duration_ms INTEGER,
        isrc TEXT,
        aliases_json TEXT,
        version_tag TEXT,
        origin_song_id TEXT,
        features_json TEXT,
        metadata_provenance_json TEXT,
        updated_at REAL NOT NULL
    );
    CREATE INDEX IF NOT EXISTS song_entities_canonical ON song_entities(canonical_id);
    CREATE INDEX IF NOT EXISTS song_entities_isrc ON song_entities(isrc);
    CREATE TABLE IF NOT EXISTS listening_sessions (
        owner TEXT NOT NULL,
        session_id TEXT NOT NULL,
        started_at REAL NOT NULL,
        ended_at REAL NOT NULL,
        track_count INTEGER NOT NULL DEFAULT 0,
        measured_count INTEGER NOT NULL DEFAULT 0,
        dominant_styles_json TEXT,
        transition_json TEXT,
        context_label TEXT,
        context_confidence REAL,
        events_json TEXT,
        updated_at REAL NOT NULL,
        PRIMARY KEY (owner, session_id)
    );
    CREATE INDEX IF NOT EXISTS listening_sessions_owner_time ON listening_sessions(owner, started_at DESC);
    CREATE TABLE IF NOT EXISTS rec_experiment_arms (
        owner TEXT NOT NULL,
        arm_id TEXT NOT NULL,
        request_id TEXT,
        batch_id TEXT,
        arm_type TEXT NOT NULL,
        source_agent TEXT,
        candidate_pool_ids_json TEXT,
        final_song_ids_json TEXT NOT NULL,
        rejected_json TEXT,
        rationale_json TEXT,
        created_at REAL NOT NULL,
        PRIMARY KEY (owner, arm_id)
    );
    CREATE INDEX IF NOT EXISTS rec_exp_arms_owner_time ON rec_experiment_arms(owner, created_at DESC);
    CREATE TABLE IF NOT EXISTS song_metadata_cache (
        song_id TEXT PRIMARY KEY,
        styles_json TEXT,
        tags_json TEXT,
        language TEXT,
        bpm INTEGER,
        has_wiki INTEGER NOT NULL DEFAULT 1,
        updated_at REAL NOT NULL
    );
    CREATE INDEX IF NOT EXISTS song_metadata_cache_updated ON song_metadata_cache(updated_at DESC);
"""

_BANDIT_LANG_ALIASES = {
    "华语": "华语", "国语": "华语", "中文": "华语", "普通话": "华语", "汉语": "华语",
    "mandarin": "华语", "chinese": "华语", "c-pop": "华语", "cpop": "华语",
    "粤语": "粤语", "广东话": "粤语", "cantonese": "粤语",
    "日语": "日语", "日本": "日语", "日文": "日语", "japanese": "日语", "j-pop": "日语", "jpop": "日语",
    "英语": "英语", "英文": "英语", "欧美": "英语", "english": "英语",
    "韩语": "韩语", "韩文": "韩语", "韩国": "韩语", "korean": "韩语", "k-pop": "韩语", "kpop": "韩语",
    "纯音乐": "纯音乐", "器乐": "纯音乐", "无词": "纯音乐", "instrumental": "纯音乐",
}


def _norm_key(value):
    return " ".join(value.strip().split()).casefold() if isinstance(value, str) and value.strip() else ""


def _norm_bandit_dim_key(dimension, value):
    norm = _norm_key(value)
    if not norm:
        return ""
    if dimension == "language":
        if norm in _BANDIT_LANG_ALIASES:
            return _BANDIT_LANG_ALIASES[norm]
        for token in re.split(r"[/,、;\s|]+", norm):
            if token in _BANDIT_LANG_ALIASES:
                return _BANDIT_LANG_ALIASES[token]
    return norm


def _norm_list(values):
    seen, out = set(), []
    for item in values or ():
        if isinstance(item, str) and item.strip():
            clean = " ".join(item.strip().split())
            key = clean.casefold()
            if key not in seen:
                seen.add(key)
                out.append(clean)
    return out


def _json_list(raw):
    try:
        value = json.loads(raw) if raw else []
    except (TypeError, ValueError):
        return []
    return [item for item in value if isinstance(item, str) and item.strip()] if isinstance(value, list) else []


def _json_obj(raw, default=None):
    try:
        value = json.loads(raw) if raw else default
    except (TypeError, ValueError):
        return default
    return value


def _infer_event_origin(origin, action, explicit_origin=None):
    if explicit_origin in EVENT_ORIGINS:
        return explicit_origin
    if action in ("delivered", "impression", "audition"):
        return "exposure_lifecycle"
    if action == "save":
        return "user_save"
    if action == "complete":
        return "user_complete"
    if action == "skip":
        return "user_skip"
    if origin == "explicit":
        return "user_explicit"
    return "implicit_playback"


def _decay_beta(dimension, alpha, beta, updated_at, now):
    half_life = BANDIT_HALF_LIVES.get(dimension, 45 * 86400.0)
    elapsed = max(0.0, float(now) - float(updated_at))
    factor = 0.5 ** (elapsed / half_life) if half_life > 0 else 1.0
    decayed_alpha = PRIOR_ALPHA + max(0.0, float(alpha) - PRIOR_ALPHA) * factor
    decayed_beta = PRIOR_BETA + max(0.0, float(beta) - PRIOR_BETA) * factor
    return decayed_alpha, decayed_beta


def _beta_metrics(alpha, beta):
    total = alpha + beta
    mean = alpha / total
    affinity = 2.0 * mean - 1.0
    uncertainty = math.sqrt((alpha * beta) / ((total * total) * (total + 1.0)))
    evidence = max(0.0, (alpha - PRIOR_ALPHA) + (beta - PRIOR_BETA))
    return {
        "alpha": round(alpha, 4),
        "beta": round(beta, 4),
        "mean": round(mean, 4),
        "affinity": round(affinity, 4),
        "uncertainty": round(uncertainty, 4),
        "evidence": round(evidence, 4),
    }


class MusicState:
    """Own the state file without storing NetEase credentials."""

    def __init__(self, path):
        self.path = os.path.expanduser(path)
        if os.path.islink(self.path):
            raise OSError("Refusing symlink SQLite path")
        self.path = os.path.abspath(self.path)
        self.initialized = False
        self.lock = threading.Lock()
        self._play_writes = 0

    def _prepare(self):
        with self.lock:
            if os.path.islink(self.path):
                raise OSError("Refusing symlink SQLite path")
            if self.initialized and os.path.isfile(self.path):
                return
            os.makedirs(os.path.dirname(self.path), mode=0o700, exist_ok=True)
            open_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
            try:
                descriptor = os.open(self.path, open_flags, 0o600)
            except FileExistsError:
                if os.path.islink(self.path):
                    raise OSError("Refusing symlink SQLite path") from None
            else:
                os.close(descriptor)
            with closing(sqlite3.connect(self.path, timeout=15)) as conn:
                conn.execute("PRAGMA busy_timeout = 15000")
                try:
                    conn.execute("PRAGMA journal_mode = WAL")
                    conn.execute("PRAGMA synchronous = NORMAL")
                except sqlite3.Error:
                    pass
                conn.executescript(_STATE_SCHEMA)
                for table_name, migrations in (
                    ("rec_feedback", _FEEDBACK_MIGRATIONS),
                    ("rec_impressions", _IMPRESSION_MIGRATIONS),
                ):
                    existing_cols = {row[1] for row in conn.execute(f"PRAGMA table_info({table_name})").fetchall()}
                    for col_name, col_def in migrations:
                        if col_name not in existing_cols:
                            try:
                                conn.execute(f"ALTER TABLE {table_name} ADD COLUMN {col_name} {col_def}")
                            except sqlite3.OperationalError as exc:
                                if "duplicate column" not in str(exc).lower():
                                    raise
                sess_info = conn.execute("PRAGMA table_info(listening_sessions)").fetchall()
                sess_pk = {row[1] for row in sess_info if row[5] > 0}
                if sess_info and sess_pk != {"owner", "session_id"}:
                    with conn:
                        conn.execute("DROP TABLE IF EXISTS listening_sessions_new")
                        conn.execute("""
                            CREATE TABLE listening_sessions_new (
                                owner TEXT NOT NULL,
                                session_id TEXT NOT NULL,
                                started_at REAL NOT NULL,
                                ended_at REAL NOT NULL,
                                track_count INTEGER NOT NULL DEFAULT 0,
                                measured_count INTEGER NOT NULL DEFAULT 0,
                                dominant_styles_json TEXT,
                                transition_json TEXT,
                                context_label TEXT,
                                context_confidence REAL,
                                events_json TEXT,
                                updated_at REAL NOT NULL,
                                PRIMARY KEY (owner, session_id)
                            )
                        """)
                        conn.execute("""
                            INSERT OR REPLACE INTO listening_sessions_new
                                (owner, session_id, started_at, ended_at, track_count, measured_count,
                                 dominant_styles_json, transition_json, context_label, context_confidence,
                                 events_json, updated_at)
                            SELECT owner, session_id, started_at, ended_at, track_count, measured_count,
                                   dominant_styles_json, transition_json, context_label, context_confidence,
                                   events_json, updated_at
                            FROM listening_sessions
                        """)
                        conn.execute("DROP TABLE listening_sessions")
                        conn.execute("ALTER TABLE listening_sessions_new RENAME TO listening_sessions")
                        conn.execute(
                            "CREATE INDEX IF NOT EXISTS listening_sessions_owner_time "
                            "ON listening_sessions(owner, started_at DESC)"
                        )
                arm_info = conn.execute("PRAGMA table_info(rec_experiment_arms)").fetchall()
                arm_pk = {row[1] for row in arm_info if row[5] > 0}
                if arm_info and arm_pk != {"owner", "arm_id"}:
                    with conn:
                        conn.execute("DROP TABLE IF EXISTS rec_experiment_arms_new")
                        conn.execute("""
                            CREATE TABLE rec_experiment_arms_new (
                                owner TEXT NOT NULL,
                                arm_id TEXT NOT NULL,
                                request_id TEXT,
                                batch_id TEXT,
                                arm_type TEXT NOT NULL,
                                source_agent TEXT,
                                candidate_pool_ids_json TEXT,
                                final_song_ids_json TEXT NOT NULL,
                                rejected_json TEXT,
                                rationale_json TEXT,
                                created_at REAL NOT NULL,
                                PRIMARY KEY (owner, arm_id)
                            )
                        """)
                        conn.execute("""
                            INSERT OR REPLACE INTO rec_experiment_arms_new
                                (owner, arm_id, request_id, batch_id, arm_type, source_agent,
                                 candidate_pool_ids_json, final_song_ids_json, rejected_json, rationale_json, created_at)
                            SELECT owner, arm_id, request_id, batch_id, arm_type, source_agent,
                                   candidate_pool_ids_json, final_song_ids_json, rejected_json, rationale_json, created_at
                            FROM rec_experiment_arms
                        """)
                        conn.execute("DROP TABLE rec_experiment_arms")
                        conn.execute("ALTER TABLE rec_experiment_arms_new RENAME TO rec_experiment_arms")
                        conn.execute(
                            "CREATE INDEX IF NOT EXISTS rec_exp_arms_owner_time "
                            "ON rec_experiment_arms(owner, created_at DESC)"
                        )
                with conn:
                    conn.execute("""
                        UPDATE rec_feedback SET idempotency_key = NULL
                        WHERE idempotency_key IS NOT NULL AND id NOT IN (
                            SELECT MIN(id) FROM rec_feedback
                            WHERE idempotency_key IS NOT NULL
                            GROUP BY owner, idempotency_key
                        )
                    """)
                    conn.execute(
                        "CREATE UNIQUE INDEX IF NOT EXISTS rec_feedback_owner_idem_uniq "
                        "ON rec_feedback(owner, idempotency_key) WHERE idempotency_key IS NOT NULL"
                    )
                    conn.execute(
                        "CREATE INDEX IF NOT EXISTS rec_feedback_owner_idem ON rec_feedback(owner, idempotency_key)"
                    )
                    conn.execute(
                        "CREATE INDEX IF NOT EXISTS rec_feedback_owner_req ON rec_feedback(owner, request_id)"
                    )
                    conn.execute(
                        "CREATE INDEX IF NOT EXISTS rec_feedback_owner_imp ON rec_feedback(owner, impression_id)"
                    )
                    conn.execute(
                        "CREATE INDEX IF NOT EXISTS song_entities_updated ON song_entities(updated_at DESC)"
                    )
                    conn.execute(
                        "UPDATE rec_feedback SET updated_at = created_at WHERE updated_at IS NULL"
                    )
                    conn.execute(
                        "CREATE INDEX IF NOT EXISTS rec_feedback_owner_updated ON rec_feedback(owner, updated_at DESC)"
                    )
                    conn.execute(
                        "CREATE INDEX IF NOT EXISTS rec_impressions_owner_kind_time "
                        "ON rec_impressions(owner, exposure_kind, last_shown_at DESC)"
                    )
                    conn.execute(
                        "CREATE INDEX IF NOT EXISTS rec_bandit_owner_updated ON rec_bandit(owner, updated_at DESC)"
                    )
                    conn.execute(
                        "CREATE INDEX IF NOT EXISTS rec_exposure_owner_batch ON rec_exposure_events(owner, batch_id)"
                    )
            self.initialized = True

    @contextmanager
    def connect(self, *, create=True, immediate=False):
        if not create and not os.path.isfile(self.path):
            yield None
            return
        self._prepare()
        if immediate:
            conn = sqlite3.connect(self.path, timeout=15, isolation_level=None)
            conn.row_factory = sqlite3.Row
            try:
                conn.execute("PRAGMA busy_timeout = 15000")
                conn.execute("BEGIN IMMEDIATE")
                try:
                    yield conn
                    conn.execute("COMMIT")
                except BaseException:
                    try:
                        conn.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                    raise
            finally:
                conn.close()
            return
        with closing(sqlite3.connect(self.path, timeout=15)) as conn, conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout = 15000")
            yield conn

    def record_play(self, owner, event_id, song_id, started_at, seconds):
        owner_s = str(owner)
        with self.connect(immediate=True) as conn:
            conn.execute("""
                INSERT INTO listening (owner, event_id, song_id, started_at, seconds)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT (owner, event_id) DO UPDATE SET seconds = max(seconds, excluded.seconds)
            """, (owner_s, event_id, str(song_id), started_at, seconds))
            self._play_writes += 1
            if self._play_writes % 64 == 0:
                cnt = conn.execute("SELECT COUNT(*) FROM listening WHERE owner = ?", (owner_s,)).fetchone()[0]
                if cnt > _MAX_LISTENING_ROWS:
                    conn.execute("""
                        DELETE FROM listening WHERE owner = ? AND event_id NOT IN (
                            SELECT event_id FROM listening WHERE owner = ?
                            ORDER BY started_at DESC, event_id DESC LIMIT ?
                        )
                    """, (owner_s, owner_s, _MAX_LISTENING_ROWS))

    def recent_plays(self, owner, start, end, limit=12000):
        with self.connect(create=False) as conn:
            if conn is None:
                return [], None, None, False
            oldest, newest = conn.execute(
                "SELECT min(started_at), max(started_at) FROM listening WHERE owner = ?", (str(owner),),
            ).fetchone()
            rows = conn.execute("""
                SELECT song_id, started_at, seconds FROM listening
                WHERE owner = ? AND started_at >= ? AND started_at < ?
                ORDER BY started_at DESC, event_id LIMIT ?
            """, (str(owner), start, end, limit + 1)).fetchall()
        return [dict(row) for row in rows[:limit]], oldest, newest, len(rows) > limit

    def heard_song_ids(self, owner, limit=10000):
        with self.connect(create=False) as conn:
            if conn is None:
                return [], False
            rows = conn.execute("""
                SELECT song_id FROM listening
                WHERE owner = ? AND seconds > 0 AND song_id GLOB '[0-9]*'
                GROUP BY song_id
                ORDER BY MAX(started_at) DESC, song_id DESC
                LIMIT ?
            """, (str(owner), limit + 1)).fetchall()
        return [int(row[0]) for row in rows[:limit]], len(rows) > limit

    def local_listening_events(self, owner, *, since=None, until=None, limit=500):
        """Return raw measured local playback events without discarding timestamps or durations."""
        with self.connect(create=False) as conn:
            if conn is None:
                return []
            clauses = ["owner = ?"]
            args = [str(owner)]
            if since is not None:
                clauses.append("started_at >= ?")
                args.append(float(since))
            if until is not None:
                clauses.append("started_at <= ?")
                args.append(float(until))
            args.append(int(limit))
            rows = conn.execute(
                f"SELECT event_id, song_id, started_at, seconds FROM listening "
                f"WHERE {' AND '.join(clauses)} ORDER BY started_at DESC, event_id DESC LIMIT ?",
                args,
            ).fetchall()
        return [
            {
                "event_id": row["event_id"],
                "song_id": int(row["song_id"]),
                "started_at": float(row["started_at"]),
                "seconds": float(row["seconds"]),
            }
            for row in rows
            if str(row["song_id"]).isdigit()
        ]

    def local_listening_summary(self, owner):
        """Aggregate local measured listening per song_id -> (play_count, last_played_at)."""
        with self.connect(create=False) as conn:
            if conn is None:
                return {}
            rows = conn.execute(
                "SELECT song_id, COUNT(*) AS plays, MAX(started_at) AS last_at "
                "FROM listening WHERE owner = ? AND seconds > 0 GROUP BY song_id",
                (str(owner),),
            ).fetchall()
        out = {}
        for row in rows:
            try:
                out[int(row["song_id"])] = (int(row["plays"]), float(row["last_at"]))
            except (TypeError, ValueError):
                continue
        return out

    def _advance_exposure_stage_conn(self, conn, owner, *, stage, now, impression_id=None,
                                     request_id=None, song_id=None, source_agent=None,
                                     create_if_missing=False, canonical_id=None, batch_id=None):
        """Monotonically advance an exposure event through candidate->generated->delivered->impression->played->feedback."""
        if stage not in EXPOSURE_STAGE_ORDER:
            return None
        clean_agent = normalize_agent_name(source_agent)
        target_order = EXPOSURE_STAGE_ORDER[stage]
        row = None
        if impression_id:
            row = conn.execute(
                "SELECT impression_id, stage FROM rec_exposure_events WHERE owner = ? AND impression_id = ?",
                (owner, impression_id),
            ).fetchone()
        if row is None and request_id and song_id is not None:
            row = conn.execute(
                "SELECT impression_id, stage FROM rec_exposure_events "
                "WHERE owner = ? AND request_id = ? AND song_id = ? ORDER BY created_at DESC LIMIT 1",
                (owner, request_id, str(song_id)),
            ).fetchone()
        if row is None and song_id is not None:
            row = conn.execute(
                "SELECT impression_id, stage FROM rec_exposure_events "
                "WHERE owner = ? AND song_id = ? AND stage != 'candidate' ORDER BY created_at DESC LIMIT 1",
                (owner, str(song_id)),
            ).fetchone()
            if row is None and stage in ("candidate", "generated"):
                row = conn.execute(
                    "SELECT impression_id, stage FROM rec_exposure_events "
                    "WHERE owner = ? AND song_id = ? ORDER BY created_at DESC LIMIT 1",
                    (owner, str(song_id)),
                ).fetchone()
        if row is not None:
            cur_order = EXPOSURE_STAGE_ORDER.get(row["stage"], -1)
            new_stage = stage if target_order > cur_order else row["stage"]
            conn.execute(
                "UPDATE rec_exposure_events SET stage = ?, updated_at = ?, "
                "source_agent = COALESCE(?, source_agent) WHERE owner = ? AND impression_id = ?",
                (new_stage, now, clean_agent, owner, row["impression_id"]),
            )
            return row["impression_id"]
        if create_if_missing and song_id is not None:
            import uuid
            imp_id = impression_id or f"imp_{uuid.uuid4().hex[:12]}"
            if impression_id:
                conflict = conn.execute(
                    "SELECT owner FROM rec_exposure_events WHERE impression_id = ?",
                    (imp_id,),
                ).fetchone()
                if conflict is not None and conflict["owner"] != owner:
                    imp_id = f"imp_{uuid.uuid4().hex[:12]}"
            req_id = request_id or f"req_ext_{int(now)}"
            b_id = batch_id or f"batch_ext_{int(now)}"
            conn.execute("""
                INSERT OR IGNORE INTO rec_exposure_events
                    (impression_id, request_id, batch_id, owner, song_id, canonical_id, stage,
                     source_agent, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (imp_id, req_id, b_id, owner, str(song_id), canonical_id, stage, clean_agent, now, now))
            return imp_id
        return None

    def _update_bandit_conn(self, conn, owner, dimension, key, delta, now):
        norm = _norm_bandit_dim_key(dimension, key)
        if not norm or not delta or dimension not in BANDIT_HALF_LIVES:
            return None
        row = conn.execute(
            "SELECT alpha, beta, updated_at FROM rec_bandit WHERE owner = ? AND dimension = ? AND key = ?",
            (owner, dimension, norm),
        ).fetchone()
        if row:
            alpha, beta = _decay_beta(dimension, row["alpha"], row["beta"], row["updated_at"], now)
        else:
            alpha, beta = PRIOR_ALPHA, PRIOR_BETA
        if delta > 0:
            alpha = min(200.0, alpha + float(delta))
        else:
            beta = min(200.0, beta + abs(float(delta)))
        conn.execute("""
            INSERT INTO rec_bandit (owner, dimension, key, alpha, beta, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT (owner, dimension, key)
            DO UPDATE SET alpha = excluded.alpha, beta = excluded.beta, updated_at = excluded.updated_at
        """, (owner, dimension, norm, alpha, beta, now))
        return norm, _beta_metrics(alpha, beta)

    def _apply_signal_conn(self, conn, owner, *, weight, now, song_id=None, artists=(), styles=(),
                           moods=(), reason_tags=(), language=None, decade=None, sources=(),
                           scope="full", explicit_dims=()):
        updated = {}
        multipliers = _SCOPE_MULTIPLIERS.get(scope, _SCOPE_MULTIPLIERS["full"])
        explicit_set = set(explicit_dims)

        def dim_scale(dim):
            if dim in explicit_set:
                return _DIMENSION_SCALES[dim]
            mult = multipliers.get(dim, 1.0)
            # Single-track NetEase encyclopedia tags are noisy (e.g. lofi mislabeled as vaporwave);
            # dampen auto-inferred style/mood attribution unless explicitly stated by the user/LLM.
            if dim == "style" and song_id is not None:
                mult *= 0.45
            elif dim == "mood" and song_id is not None:
                mult *= 0.55
            return _DIMENSION_SCALES[dim] * mult

        if song_id is not None:
            delta = weight * dim_scale("song")
            entry = self._update_bandit_conn(conn, owner, "song", str(song_id), delta, now)
            if entry:
                updated.setdefault("song", {})[entry[0]] = entry[1]
        norm_sources = _norm_list(sources)
        if norm_sources:
            scale = dim_scale("source")
            if scale:
                per_source = (weight * scale) / len(norm_sources)
                for source in norm_sources:
                    entry = self._update_bandit_conn(conn, owner, "source", source, per_source, now)
                    if entry:
                        updated.setdefault("source", {})[entry[0]] = entry[1]
        for dim, items in (("artist", artists), ("style", styles), ("mood", moods), ("tag", reason_tags)):
            norm_items = _norm_list(items)
            scale = dim_scale(dim)
            if not norm_items or not scale:
                continue
            divisor = 1 if dim == "tag" else max(1, min(len(norm_items), 3))
            per_item = (weight * scale) / divisor
            for item in norm_items[:8]:
                entry = self._update_bandit_conn(conn, owner, dim, item, per_item, now)
                if entry:
                    updated.setdefault(dim, {})[entry[0]] = entry[1]
        for dim, single in (("language", language), ("decade", decade)):
            scale = dim_scale(dim)
            if single and scale:
                entry = self._update_bandit_conn(conn, owner, dim, single, weight * scale, now)
                if entry:
                    updated.setdefault(dim, {})[entry[0]] = entry[1]
        return updated

    def record_feedback(self, owner, action, *, song_id=None, artists=(), styles=(), moods=(),
                        reason_tags=(), language=None, decade=None, sources=(), weight=None,
                        rating=None, scope=None, origin="explicit", explicit_dims=(),
                        note=None, idempotency_key=None, request_id=None, impression_id=None,
                        source_agent=None, source_channel=None, event_origin=None, now=None,
                        _conn=None, _defer_maintenance=False):
        if action not in FEEDBACK_WEIGHTS:
            raise ValueError(f"Unsupported feedback action: {action}")
        owner = str(owner)
        now = float(time.time() if now is None else now)
        effective_weight = float(FEEDBACK_WEIGHTS[action] if weight is None else weight)
        song_key = str(song_id) if song_id is not None else None
        clean_note = note.strip()[:300] if isinstance(note, str) and note.strip() else None
        clean_tags = _norm_list(reason_tags)[:8]
        clean_explicit = sorted(set(explicit_dims or ()))
        clean_idem = (
            idempotency_key.strip()[:120]
            if isinstance(idempotency_key, str) and idempotency_key.strip()
            else None
        )
        clean_req_id = request_id.strip()[:80] if isinstance(request_id, str) and request_id.strip() else None
        clean_imp_id = impression_id.strip()[:80] if isinstance(impression_id, str) and impression_id.strip() else None
        clean_agent = normalize_agent_name(source_agent)
        clean_channel = source_channel.strip()[:40] if isinstance(source_channel, str) and source_channel.strip() else None
        eff_event_origin = _infer_event_origin(origin, action, event_origin)

        # Strict guard: playlist_rotation / system_cleanup MUST NEVER mutate preference bandit negatively.
        if eff_event_origin in ("playlist_rotation", "system_cleanup") and effective_weight < 0:
            effective_weight = 0.0

        effective_scope = scope if scope in _SCOPE_MULTIPLIERS else (
            "vibe" if (effective_weight < 0 and song_key is not None and action not in ("block_artist",))
            else "full"
        )

        @contextmanager
        def _use_conn():
            if _conn is not None:
                yield _conn
            else:
                with self.connect(immediate=True) as c:
                    yield c

        with _use_conn() as conn:
            imp_artists, imp_styles, imp_moods, imp_sources = [], [], [], []
            imp_lang, imp_decade = None, None
            prev_converted = 0
            if song_key is not None:
                imp = conn.execute(
                    "SELECT sources, artists, styles, moods, language, decade, converted FROM rec_impressions "
                    "WHERE owner = ? AND song_id = ?",
                    (owner, song_key),
                ).fetchone()
                if imp:
                    imp_sources = _json_list(imp["sources"])
                    imp_artists = _json_list(imp["artists"])
                    imp_styles = _json_list(imp["styles"])
                    imp_moods = _json_list(imp["moods"])
                    imp_lang = imp["language"]
                    imp_decade = imp["decade"]
                    prev_converted = int(imp["converted"] or 0)
            merged_artists = _norm_list(list(artists) + imp_artists)
            merged_styles = _norm_list(list(styles) + imp_styles)
            merged_moods = _norm_list(list(moods) + imp_moods)
            merged_sources = _norm_list(list(sources) + imp_sources)
            merged_lang = language or imp_lang
            merged_decade = decade or imp_decade
            if not clean_channel and merged_sources:
                clean_channel = merged_sources[0]

            updated = {}
            if action in ("delivered", "impression", "audition"):
                if song_key is None:
                    raise ValueError(f"{action} requires song_id")
                imp_item = {
                    "id": song_key,
                    "sources": merged_sources,
                    "artist_list": merged_artists,
                    "styles": merged_styles,
                    "moods": merged_moods,
                    "language": merged_lang,
                    "decade": merged_decade,
                }
                shown_count, converted_state = self._upsert_impression_conn(
                    conn, owner, imp_item, now=now,
                    dedupe_window=(300.0 if action == "audition" else 0.0),
                    initial_converted=(2 if action == "audition" else 0),
                    exposure_kind="primary",
                )
                if not _defer_maintenance:
                    self._trim_impressions_conn(conn, owner)
                target_stage = "played" if action == "audition" else action
                linked_imp_id = self._advance_exposure_stage_conn(
                    conn, owner, stage=target_stage, now=now,
                    impression_id=clean_imp_id, request_id=clean_req_id,
                    song_id=song_key, source_agent=clean_agent, create_if_missing=True,
                )
                total = conn.execute("SELECT COUNT(*) FROM rec_feedback WHERE owner = ?", (owner,)).fetchone()[0]
                return {
                    "action": action,
                    "rating": None,
                    "scope": "song",
                    "weight": 0.0,
                    "reason_tags": [],
                    "attributed_sources": merged_sources,
                    "updated": {},
                    "shown_count": shown_count,
                    "impression_state": ("audited" if converted_state == 2 else target_stage),
                    "impression_id": linked_imp_id,
                    "request_id": clean_req_id,
                    "event_origin": eff_event_origin,
                    "total_feedback_events": total,
                }

            # Cross-agent idempotency, non-destructive enrichment & revision guard for explicit feedback.
            revised_row_id = None
            merged_with_existing = False
            previous_source_agent = None
            previous_action = None
            previous_rating = None
            if origin == "explicit" and action != "unblock":
                if clean_idem:
                    dup = conn.execute(
                        "SELECT id, action, rating, scope, weight, reason_tags, request_id, impression_id, source_agent "
                        "FROM rec_feedback WHERE owner = ? AND idempotency_key = ? LIMIT 1",
                        (owner, clean_idem),
                    ).fetchone()
                    if dup:
                        total = conn.execute("SELECT COUNT(*) FROM rec_feedback WHERE owner = ?", (owner,)).fetchone()[0]
                        return {
                            "feedback_id": dup["id"],
                            "action": dup["action"],
                            "rating": dup["rating"],
                            "scope": dup["scope"] or "full",
                            "weight": dup["weight"],
                            "reason_tags": _json_list(dup["reason_tags"]),
                            "attributed_sources": merged_sources,
                            "updated": {},
                            "deduplicated": True,
                            "request_id": dup["request_id"],
                            "impression_id": dup["impression_id"],
                            "source_agent": dup["source_agent"],
                            "existing_source_agent": dup["source_agent"],
                            "total_feedback_events": total,
                        }
                if song_key is not None:
                    recent = None
                    # 1. Exact cross-agent exposure match (even past 24h) prevents backfilling the same batch twice.
                    if clean_imp_id:
                        recent = conn.execute(
                            "SELECT id, action, rating, scope, weight, reason_tags, note, request_id, impression_id, source_agent "
                            "FROM rec_feedback WHERE owner = ? AND origin = 'explicit' AND song_id = ? "
                            "AND impression_id = ? AND action NOT IN ('unblock', 'delivered', 'impression', 'audition') "
                            "ORDER BY created_at DESC, id DESC LIMIT 1",
                            (owner, song_key, clean_imp_id),
                        ).fetchone()
                    if recent is None and clean_req_id:
                        recent = conn.execute(
                            "SELECT id, action, rating, scope, weight, reason_tags, note, request_id, impression_id, source_agent "
                            "FROM rec_feedback WHERE owner = ? AND origin = 'explicit' AND song_id = ? "
                            "AND request_id = ? AND action NOT IN ('unblock', 'delivered', 'impression', 'audition') "
                            "ORDER BY created_at DESC, id DESC LIMIT 1",
                            (owner, song_key, clean_req_id),
                        ).fetchone()
                    # 2. Same-day (24h) cross-agent song dedupe & non-destructive merge.
                    if recent is None:
                        recent = conn.execute(
                            "SELECT id, action, rating, scope, weight, reason_tags, note, request_id, impression_id, source_agent "
                            "FROM rec_feedback WHERE owner = ? AND origin = 'explicit' AND song_id = ? "
                            "AND action NOT IN ('unblock', 'delivered', 'impression', 'audition') "
                            "AND created_at >= ? ORDER BY created_at DESC, id DESC LIMIT 1",
                            (owner, song_key, now - 86400.0),
                        ).fetchone()
                    if recent:
                        prev_tags = _json_list(recent["reason_tags"])
                        prev_scope = recent["scope"] or "full"
                        prev_note = recent["note"]
                        prev_agent = recent["source_agent"]
                        same_verdict = (recent["action"] == action and recent["rating"] == rating)
                        if same_verdict:
                            prev_tags_norm = _norm_list(prev_tags)
                            merged_tags = _norm_list(prev_tags_norm + clean_tags)
                            added_tags = (merged_tags != prev_tags_norm)
                            added_note = bool(clean_note and (not prev_note or clean_note not in prev_note))
                            scope_changed = (scope is not None and effective_scope != prev_scope)
                            if not (added_tags or added_note or scope_changed):
                                total = conn.execute("SELECT COUNT(*) FROM rec_feedback WHERE owner = ?", (owner,)).fetchone()[0]
                                return {
                                    "feedback_id": recent["id"],
                                    "action": action,
                                    "rating": rating,
                                    "scope": prev_scope,
                                    "weight": effective_weight,
                                    "reason_tags": prev_tags,
                                    "attributed_sources": merged_sources,
                                    "updated": {},
                                    "deduplicated": True,
                                    "request_id": recent["request_id"],
                                    "impression_id": recent["impression_id"],
                                    "source_agent": prev_agent,
                                    "existing_source_agent": prev_agent,
                                    "total_feedback_events": total,
                                }
                            # Non-destructively merge newly provided tags/notes onto the existing same-verdict row!
                            clean_tags = merged_tags
                            if not clean_note:
                                clean_note = prev_note
                            elif prev_note and clean_note not in prev_note:
                                clean_note = f"{prev_note} | {clean_note}"[:300]
                            if scope is None:
                                effective_scope = prev_scope
                            revised_row_id = recent["id"]
                            merged_with_existing = True
                            previous_source_agent = prev_agent
                        else:
                            revised_row_id = recent["id"]
                            previous_source_agent = prev_agent
                            previous_action = recent["action"]
                            previous_rating = recent["rating"]

            if action == "unblock":
                if song_key is not None:
                    conn.execute("DELETE FROM rec_blocks WHERE owner = ? AND kind = 'song' AND value = ?",
                                 (owner, song_key))
                    conn.execute("DELETE FROM rec_bandit WHERE owner = ? AND dimension = 'song' AND key = ?",
                                 (owner, song_key))
                    conn.execute(
                        "UPDATE rec_impressions SET converted = 0 WHERE owner = ? AND song_id = ? AND converted = -1",
                        (owner, song_key),
                    )
                for artist in _norm_list(artists):
                    norm_artist = _norm_key(artist)
                    conn.execute("DELETE FROM rec_blocks WHERE owner = ? AND kind = 'artist' AND value = ?",
                                 (owner, norm_artist))
                    conn.execute("DELETE FROM rec_bandit WHERE owner = ? AND dimension = 'artist' AND key = ?",
                                 (owner, norm_artist))
            else:
                if origin == "explicit" and effective_weight > 0 and song_key is not None:
                    conn.execute(
                        "DELETE FROM rec_blocks WHERE owner = ? AND kind = 'song' AND value = ?",
                        (owner, song_key),
                    )
                if action == "block_song" and song_key is not None:
                    conn.execute("""
                        INSERT INTO rec_blocks (owner, kind, value, created_at, note)
                        VALUES (?, 'song', ?, ?, ?)
                        ON CONFLICT (owner, kind, value)
                        DO UPDATE SET created_at = excluded.created_at, note = COALESCE(excluded.note, rec_blocks.note)
                    """, (owner, song_key, now, clean_note))
                if action == "block_artist":
                    for artist in merged_artists:
                        conn.execute("""
                            INSERT INTO rec_blocks (owner, kind, value, created_at, note)
                            VALUES (?, 'artist', ?, ?, ?)
                            ON CONFLICT (owner, kind, value)
                            DO UPDATE SET created_at = excluded.created_at, note = COALESCE(excluded.note, rec_blocks.note)
                        """, (owner, _norm_key(artist), now, clean_note))

            # Link exposure event if present so feedback is always traceable back to request_id / impression_id.
            linked_imp_id = clean_imp_id
            if song_key is not None and action != "unblock":
                adv_imp = self._advance_exposure_stage_conn(
                    conn, owner, stage="feedback", now=now,
                    impression_id=clean_imp_id, request_id=clean_req_id,
                    song_id=song_key, source_agent=clean_agent, create_if_missing=False,
                )
                if adv_imp:
                    linked_imp_id = adv_imp
                    if not clean_req_id:
                        req_row = conn.execute(
                            "SELECT request_id FROM rec_exposure_events WHERE impression_id = ?",
                            (adv_imp,),
                        ).fetchone()
                        if req_row:
                            clean_req_id = req_row["request_id"]

            stored_artists = _norm_list(artists) if action == "unblock" else merged_artists
            artists_json = json.dumps(stored_artists, ensure_ascii=False) if stored_artists else None
            styles_json = json.dumps(merged_styles, ensure_ascii=False) if merged_styles else None
            moods_json = json.dumps(merged_moods, ensure_ascii=False) if merged_moods else None
            sources_json = json.dumps(merged_sources, ensure_ascii=False) if merged_sources else None
            explicit_json = json.dumps(clean_explicit, ensure_ascii=False) if clean_explicit else None
            tags_json = json.dumps(clean_tags, ensure_ascii=False) if clean_tags else None

            applied_weight = effective_weight
            if revised_row_id is not None:
                prev_row = conn.execute(
                    "SELECT action, song_id, artist, style, mood, language, decade, source, "
                    "artists_json, styles_json, moods_json, sources_json, explicit_dims_json "
                    "FROM rec_feedback WHERE owner = ? AND id = ?",
                    (owner, revised_row_id),
                ).fetchone()
                if prev_row is not None:
                    prev_artists = _json_list(prev_row["artists_json"]) or ([prev_row["artist"]] if prev_row["artist"] else [])
                    prev_styles = _json_list(prev_row["styles_json"]) or ([prev_row["style"]] if prev_row["style"] else [])
                    prev_moods = _json_list(prev_row["moods_json"]) or ([prev_row["mood"]] if prev_row["mood"] else [])
                    prev_sources = _json_list(prev_row["sources_json"]) or ([prev_row["source"]] if prev_row["source"] else [])
                    prev_explicit = _json_list(prev_row["explicit_dims_json"])
                    stored_artists = _norm_list(stored_artists + prev_artists)
                    merged_styles = _norm_list(merged_styles + prev_styles)
                    merged_moods = _norm_list(merged_moods + prev_moods)
                    merged_sources = _norm_list(merged_sources + prev_sources)
                    clean_explicit = sorted(set(clean_explicit) | set(prev_explicit))
                    merged_lang = merged_lang or prev_row["language"]
                    merged_decade = merged_decade or prev_row["decade"]
                    if not clean_channel and merged_sources:
                        clean_channel = merged_sources[0]
                    artists_json = json.dumps(stored_artists, ensure_ascii=False) if stored_artists else None
                    styles_json = json.dumps(merged_styles, ensure_ascii=False) if merged_styles else None
                    moods_json = json.dumps(merged_moods, ensure_ascii=False) if merged_moods else None
                    sources_json = json.dumps(merged_sources, ensure_ascii=False) if merged_sources else None
                    explicit_json = json.dumps(clean_explicit, ensure_ascii=False) if clean_explicit else None
                feedback_id = revised_row_id
                conn.execute("""
                    UPDATE rec_feedback SET
                        created_at = ?, updated_at = ?, action = ?, artist = ?, style = ?, mood = ?,
                        language = ?, decade = ?, source = ?, weight = ?, note = ?,
                        rating = ?, reason_tags = ?, scope = ?,
                        artists_json = ?, styles_json = ?, moods_json = ?,
                        sources_json = ?, explicit_dims_json = ?,
                        idempotency_key = COALESCE(idempotency_key, ?),
                        request_id = COALESCE(?, request_id),
                        impression_id = COALESCE(?, impression_id),
                        source_agent = COALESCE(?, source_agent),
                        source_channel = COALESCE(?, source_channel),
                        event_origin = COALESCE(?, event_origin)
                    WHERE id = ?
                """, (
                    now, now, action,
                    stored_artists[0] if stored_artists else None,
                    merged_styles[0] if merged_styles else None,
                    merged_moods[0] if merged_moods else None,
                    merged_lang, merged_decade,
                    merged_sources[0] if merged_sources else None,
                    effective_weight, clean_note, rating, tags_json, effective_scope,
                    artists_json, styles_json, moods_json, sources_json, explicit_json,
                    clean_idem, clean_req_id, linked_imp_id, clean_agent, clean_channel,
                    eff_event_origin, revised_row_id,
                ))
                if prev_row is not None:
                    self._sync_block_removal_conn(conn, owner, prev_row, new_action=action)
                if not _defer_maintenance:
                    self._rebuild_bandit_conn(conn, owner, now=now)
            else:
                if action != "unblock" and effective_weight != 0.0:
                    if origin == "explicit" and effective_weight < 0 and prev_converted == 1:
                        applied_weight = round(effective_weight - 0.5, 4)
                    updated = self._apply_signal_conn(
                        conn, owner, weight=applied_weight, now=now, song_id=song_key,
                        artists=merged_artists, styles=merged_styles, moods=merged_moods,
                        reason_tags=clean_tags, language=merged_lang, decade=merged_decade,
                        sources=merged_sources, scope=effective_scope, explicit_dims=clean_explicit,
                    )
                    if song_key is not None:
                        if action == "okay":
                            conn.execute(
                                "UPDATE rec_impressions SET converted = 2 WHERE owner = ? AND song_id = ? AND converted = 0",
                                (owner, song_key),
                            )
                        elif applied_weight > 0:
                            conn.execute(
                                "UPDATE rec_impressions SET converted = 1 WHERE owner = ? AND song_id = ?",
                                (owner, song_key),
                            )
                        elif applied_weight < 0:
                            conn.execute(
                                "UPDATE rec_impressions SET converted = -1 WHERE owner = ? AND song_id = ?",
                                (owner, song_key),
                            )
                cur = conn.execute("""
                    INSERT INTO rec_feedback
                        (owner, created_at, updated_at, action, song_id, artist, style, mood, language, decade, source,
                         weight, note, rating, reason_tags, scope, origin,
                         artists_json, styles_json, moods_json, sources_json, explicit_dims_json,
                         idempotency_key, request_id, impression_id, source_agent, source_channel, event_origin)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    owner, now, now, action, song_key,
                    stored_artists[0] if stored_artists else None,
                    merged_styles[0] if merged_styles else None,
                    merged_moods[0] if merged_moods else None,
                    merged_lang, merged_decade,
                    merged_sources[0] if merged_sources else None,
                    applied_weight, clean_note, rating, tags_json, effective_scope, origin,
                    artists_json, styles_json, moods_json, sources_json, explicit_json,
                    clean_idem, clean_req_id, linked_imp_id, clean_agent, clean_channel, eff_event_origin,
                ))
                feedback_id = cur.lastrowid
            if not _defer_maintenance:
                self._trim_feedback_and_bandit_conn(conn, owner)
            total = conn.execute("SELECT COUNT(*) FROM rec_feedback WHERE owner = ?", (owner,)).fetchone()[0]
        res = {
            "feedback_id": feedback_id,
            "action": action,
            "rating": rating,
            "scope": effective_scope,
            "weight": effective_weight,
            "reason_tags": clean_tags,
            "attributed_sources": merged_sources,
            "updated": updated,
            "request_id": clean_req_id,
            "impression_id": linked_imp_id,
            "source_agent": clean_agent,
            "source_channel": clean_channel,
            "event_origin": eff_event_origin,
            "total_feedback_events": total,
        }
        if revised_row_id is not None:
            res["revised"] = True
            if merged_with_existing:
                res["merged_with_existing"] = True
            if previous_source_agent:
                res["previous_source_agent"] = previous_source_agent
            if previous_action is not None:
                res["previous_action"] = previous_action
            if previous_rating is not None:
                res["previous_rating"] = previous_rating
        return res

    @staticmethod
    def _trim_feedback_and_bandit_conn(conn, owner):
        conn.execute("""
            DELETE FROM rec_feedback WHERE owner = ? AND id NOT IN (
                SELECT id FROM rec_feedback WHERE owner = ? ORDER BY created_at DESC, id DESC LIMIT ?
            )
        """, (owner, owner, _MAX_FEEDBACK_ROWS))
        conn.execute("""
            DELETE FROM rec_bandit WHERE owner = ? AND rowid NOT IN (
                SELECT rowid FROM rec_bandit WHERE owner = ? ORDER BY updated_at DESC LIMIT 4000
            )
        """, (owner, owner))

    def finalize_feedback_batch_conn(self, conn, owner, *, need_rebuild=False, trim_impressions=False, now=None):
        owner_s = str(owner)
        if need_rebuild:
            self._rebuild_bandit_conn(conn, owner_s, now=now)
        if trim_impressions:
            self._trim_impressions_conn(conn, owner_s)
        self._trim_feedback_and_bandit_conn(conn, owner_s)
        return conn.execute("SELECT COUNT(*) FROM rec_feedback WHERE owner = ?", (owner_s,)).fetchone()[0]

    @staticmethod
    def _sync_block_removal_conn(conn, owner, old_row, *, new_action=None):
        """Remove song/artist entries from rec_blocks when the latest explicit action is no longer a block."""
        old_action = old_row["action"]
        if old_action == "block_song" and new_action != "block_song" and old_row["song_id"]:
            latest_song = conn.execute(
                "SELECT action FROM rec_feedback WHERE owner = ? AND origin = 'explicit' AND song_id = ? "
                "AND action NOT IN ('delivered', 'impression', 'audition') "
                "ORDER BY created_at DESC, id DESC LIMIT 1",
                (owner, old_row["song_id"]),
            ).fetchone()
            if not (latest_song and latest_song["action"] == "block_song"):
                conn.execute(
                    "DELETE FROM rec_blocks WHERE owner = ? AND kind = 'song' AND value = ?",
                    (owner, old_row["song_id"]),
                )
        if old_action == "block_artist" and new_action != "block_artist":
            old_artists = _json_list(old_row["artists_json"]) or ([old_row["artist"]] if old_row["artist"] else [])
            if old_artists:
                rem_rows = conn.execute(
                    "SELECT action, artist, artists_json FROM rec_feedback "
                    "WHERE owner = ? AND action IN ('block_artist', 'unblock') "
                    "ORDER BY created_at ASC, id ASC",
                    (owner,),
                ).fetchall()
                active_blocked_artists = set()
                for r in rem_rows:
                    r_arts = {_norm_key(a) for a in (_json_list(r["artists_json"]) or ([r["artist"]] if r["artist"] else []))}
                    r_arts.discard("")
                    if r["action"] == "block_artist":
                        active_blocked_artists |= r_arts
                    else:
                        active_blocked_artists -= r_arts
                for art in old_artists:
                    norm_art = _norm_key(art)
                    if norm_art and norm_art not in active_blocked_artists:
                        conn.execute(
                            "DELETE FROM rec_blocks WHERE owner = ? AND kind = 'artist' AND value = ?",
                            (owner, norm_art),
                        )

    def _rebuild_bandit_conn(self, conn, owner, *, now=None):
        """Deterministically recompute rec_bandit and feedback-driven impression states from rec_feedback."""
        owner = str(owner)
        conn.execute("DELETE FROM rec_bandit WHERE owner = ?", (owner,))
        # Preserve converted = 2 (neutral audition) since audition calls do not write rec_feedback rows.
        conn.execute(
            "UPDATE rec_impressions SET converted = 0 WHERE owner = ? AND converted IN (1, -1)",
            (owner,),
        )
        imp_meta = {}
        for row in conn.execute(
            "SELECT song_id, sources, artists, styles, moods, language, decade FROM rec_impressions WHERE owner = ?",
            (owner,),
        ).fetchall():
            imp_meta[row["song_id"]] = row

        rows = conn.execute("""
            SELECT created_at, action, song_id, artist, style, mood, language, decade, source,
                   weight, reason_tags, scope, origin,
                   artists_json, styles_json, moods_json, sources_json, explicit_dims_json
            FROM rec_feedback
            WHERE owner = ?
            ORDER BY created_at ASC, id ASC
        """, (owner,)).fetchall()

        replayed = 0
        for row in rows:
            action = row["action"]
            song_key = row["song_id"]
            if action == "unblock":
                if song_key is not None:
                    conn.execute("DELETE FROM rec_bandit WHERE owner = ? AND dimension = 'song' AND key = ?",
                                 (owner, song_key))
                    conn.execute(
                        "UPDATE rec_impressions SET converted = 0 WHERE owner = ? AND song_id = ? AND converted = -1",
                        (owner, song_key),
                    )
                for artist in (_json_list(row["artists_json"]) or ([row["artist"]] if row["artist"] else [])):
                    conn.execute("DELETE FROM rec_bandit WHERE owner = ? AND dimension = 'artist' AND key = ?",
                                 (owner, _norm_key(artist)))
                continue
            if action == "audition":
                if song_key is not None:
                    conn.execute(
                        "UPDATE rec_impressions SET converted = 2 WHERE owner = ? AND song_id = ? AND converted = 0",
                        (owner, song_key),
                    )
                continue
            if action in ("delivered", "impression"):
                continue
            weight = float(row["weight"] or 0.0)
            if not weight:
                continue
            imp = imp_meta.get(song_key) if song_key else None
            artists = _json_list(row["artists_json"]) or _norm_list(
                ([row["artist"]] if row["artist"] else []) + (_json_list(imp["artists"]) if imp else [])
            )
            styles = _json_list(row["styles_json"]) or _norm_list(
                ([row["style"]] if row["style"] else []) + (_json_list(imp["styles"]) if imp else [])
            )
            moods = _json_list(row["moods_json"]) or _norm_list(
                ([row["mood"]] if row["mood"] else []) + (_json_list(imp["moods"]) if imp else [])
            )
            sources = _json_list(row["sources_json"]) or _norm_list(
                ([row["source"]] if row["source"] else []) + (_json_list(imp["sources"]) if imp else [])
            )
            tags = _json_list(row["reason_tags"])
            explicit_dims = _json_list(row["explicit_dims_json"])
            if not explicit_dims and song_key is None:
                explicit_dims = [
                    dim for dim, present in (
                        ("artist", artists), ("style", styles), ("mood", moods),
                        ("tag", tags), ("language", row["language"]), ("decade", row["decade"]),
                    ) if present
                ]
            scope = row["scope"] if row["scope"] in _SCOPE_MULTIPLIERS else "full"
            self._apply_signal_conn(
                conn, owner, weight=weight, now=float(row["created_at"]),
                song_id=song_key, artists=artists, styles=styles, moods=moods,
                reason_tags=tags, language=row["language"] or (imp["language"] if imp else None),
                decade=row["decade"] or (imp["decade"] if imp else None),
                sources=sources, scope=scope, explicit_dims=explicit_dims,
            )
            if song_key is not None:
                if action == "okay":
                    conn.execute(
                        "UPDATE rec_impressions SET converted = 2 WHERE owner = ? AND song_id = ? AND converted = 0",
                        (owner, song_key),
                    )
                elif weight > 0:
                    conn.execute(
                        "UPDATE rec_impressions SET converted = 1 WHERE owner = ? AND song_id = ?",
                        (owner, song_key),
                    )
                elif weight < 0:
                    conn.execute(
                        "UPDATE rec_impressions SET converted = -1 WHERE owner = ? AND song_id = ?",
                        (owner, song_key),
                    )
            replayed += 1
        return replayed

    def rebuild_bandit(self, owner, *, now=None):
        with self.connect(create=False, immediate=True) as conn:
            if conn is None:
                return 0
            return self._rebuild_bandit_conn(conn, owner, now=now)

    def purge_legacy_playlist_removals(self, owner, *, now=None):
        """Remove legacy playlist-rotation dislike artifacts and rebuild bandit cleanly."""
        owner = str(owner)
        with self.connect(create=False, immediate=True) as conn:
            if conn is None:
                return {"purged": 0, "rebuilt_events": 0}
            cur = conn.execute(
                "DELETE FROM rec_feedback WHERE owner = ? AND origin = 'implicit' "
                "AND note = 'Removed recommended track from playlist'",
                (owner,),
            )
            purged = int(cur.rowcount or 0)
            rebuilt = self._rebuild_bandit_conn(conn, owner, now=now)
            return {"purged": purged, "rebuilt_events": rebuilt}

    def _upsert_impression_conn(self, conn, owner, item, *, now, dedupe_window=0.0,
                                initial_converted=0, exposure_kind="primary"):
        song_id = str(item["id"])
        existing = conn.execute(
            "SELECT last_shown_at, shown_count, sources, artists, styles, moods, language, decade, "
            "converted, exposure_kind FROM rec_impressions WHERE owner = ? AND song_id = ?",
            (owner, song_id),
        ).fetchone()
        if existing and exposure_kind == "pool" and (existing["exposure_kind"] or "primary") == "primary":
            # Never downgrade or alter primary exposure history from candidate_pool rotation.
            return existing["shown_count"], int(existing["converted"] or 0)
        sources = _norm_list((_json_list(existing["sources"]) if existing else []) + list(item.get("sources") or ()))
        artists = _norm_list((_json_list(existing["artists"]) if existing else []) + list(item.get("artist_list") or ()))
        styles = _norm_list((_json_list(existing["styles"]) if existing else []) + list(item.get("styles") or ()))
        moods = _norm_list((_json_list(existing["moods"]) if existing else []) + list(item.get("moods") or ()))
        language = item.get("language") or (existing["language"] if existing else None)
        decade = item.get("decade") or (existing["decade"] if existing else None)
        promoted = bool(
            existing and exposure_kind == "primary" and (existing["exposure_kind"] or "primary") == "pool"
        )
        recent_dup = bool(
            existing and not promoted and dedupe_window > 0
            and (now - float(existing["last_shown_at"])) < dedupe_window
        )
        if promoted:
            shown_count = 1
            last_shown_at = now
        elif recent_dup:
            shown_count = existing["shown_count"]
            last_shown_at = float(existing["last_shown_at"])
        else:
            shown_count = (existing["shown_count"] + 1) if existing else 1
            last_shown_at = now
        if existing and not promoted:
            prev_conv = int(existing["converted"] or 0)
            converted = initial_converted if (initial_converted == 2 and prev_conv == 0) else prev_conv
        else:
            converted = initial_converted
        conn.execute("""
            INSERT INTO rec_impressions
                (owner, song_id, last_shown_at, shown_count, sources, artists, styles, moods,
                 language, decade, converted, exposure_kind)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (owner, song_id) DO UPDATE SET
                last_shown_at = excluded.last_shown_at,
                shown_count = excluded.shown_count,
                sources = excluded.sources,
                artists = excluded.artists,
                styles = excluded.styles,
                moods = excluded.moods,
                language = COALESCE(excluded.language, rec_impressions.language),
                decade = COALESCE(excluded.decade, rec_impressions.decade),
                converted = excluded.converted,
                exposure_kind = excluded.exposure_kind
        """, (
            owner, song_id, last_shown_at, shown_count,
            json.dumps(sources, ensure_ascii=False),
            json.dumps(artists, ensure_ascii=False),
            json.dumps(styles, ensure_ascii=False),
            json.dumps(moods, ensure_ascii=False),
            language, decade, converted, exposure_kind,
        ))
        return shown_count, converted

    @staticmethod
    def _trim_impressions_conn(conn, owner):
        conn.execute("""
            DELETE FROM rec_impressions WHERE owner = ? AND exposure_kind = 'primary' AND song_id NOT IN (
                SELECT song_id FROM rec_impressions
                WHERE owner = ? AND exposure_kind = 'primary'
                ORDER BY last_shown_at DESC LIMIT ?
            )
        """, (owner, owner, _MAX_IMPRESSION_ROWS))
        conn.execute("""
            DELETE FROM rec_impressions WHERE owner = ? AND exposure_kind = 'pool' AND song_id NOT IN (
                SELECT song_id FROM rec_impressions
                WHERE owner = ? AND exposure_kind = 'pool'
                ORDER BY last_shown_at DESC LIMIT ?
            )
        """, (owner, owner, _MAX_POOL_IMPRESSION_ROWS))

    def record_impressions(self, owner, items, *, now=None, dedupe_window=0.0, exposure_kind="primary"):
        if not items:
            return
        owner = str(owner)
        now = float(time.time() if now is None else now)
        with self.connect(immediate=True) as conn:
            for item in items:
                init_conv = int(item.get("initial_converted") or 0)
                self._upsert_impression_conn(
                    conn, owner, item, now=now, dedupe_window=dedupe_window,
                    initial_converted=init_conv, exposure_kind=exposure_kind,
                )
            self._trim_impressions_conn(conn, owner)

    def record_category_exploration(self, owner, categories, *, now=None):
        norm_cats = _norm_list(categories)
        if not norm_cats:
            return
        owner = str(owner)
        now = float(time.time() if now is None else now)
        with self.connect(immediate=True) as conn:
            for category in norm_cats:
                conn.execute("""
                    INSERT INTO rec_category_cooldown (owner, category, last_explored_at, explore_count)
                    VALUES (?, ?, ?, 1)
                    ON CONFLICT (owner, category) DO UPDATE SET
                        last_explored_at = excluded.last_explored_at,
                        explore_count = rec_category_cooldown.explore_count + 1
                """, (owner, category, now))

    def has_impression(self, owner, song_id):
        with self.connect(create=False) as conn:
            if conn is None:
                return False
            row = conn.execute(
                "SELECT 1 FROM rec_impressions WHERE owner = ? AND song_id = ? AND exposure_kind = 'primary'",
                (str(owner), str(song_id)),
            ).fetchone()
            return row is not None

    def reconcile_implicit_conversions(self, owner, strong_positive_ids, *, auditioned_ids=(), now=None):
        """Learn from genuine positive signals (red-heart/replays/completions) and early local skips.

        Differentiates save/repeat (0.95-1.05), single completion (0.65), and early skip (-0.50).
        A single audition play without completion stays neutral (converted=2), and unplayed songs
        NEVER generate synthetic negative preference feedback.
        """
        owner = str(owner)
        now = float(time.time() if now is None else now)
        strong_set = {str(sid) for sid in strong_positive_ids or ()}
        audition_set = {str(sid) for sid in auditioned_ids or ()} - strong_set
        converted, skipped, audited, ignored = [], [], [], []
        with self.connect(create=False, immediate=True) as conn:
            if conn is None:
                return {"converted_songs": [], "skipped_songs": [], "audited_songs": [], "ignored_songs": []}
            pending = conn.execute(
                "SELECT song_id, last_shown_at, shown_count, sources, artists, styles, moods, language, decade, converted "
                "FROM rec_impressions WHERE owner = ? AND exposure_kind = 'primary' AND converted IN (0, 2)",
                (owner,),
            ).fetchall()
            if not pending:
                return {"converted_songs": [], "skipped_songs": [], "audited_songs": [], "ignored_songs": []}
            explicit_rated = {
                r["song_id"] for r in conn.execute(
                    "SELECT DISTINCT song_id FROM rec_feedback "
                    "WHERE owner = ? AND origin = 'explicit' AND song_id IS NOT NULL "
                    "AND action NOT IN ('unblock', 'delivered', 'impression', 'audition')",
                    (owner,),
                ).fetchall()
            }
            listening_by_song = {}
            pending_song_ids = list({r["song_id"] for r in pending if r["song_id"]})
            min_shown_cutoff = min(float(r["last_shown_at"]) for r in pending) - 60.0
            for start_idx in range(0, len(pending_song_ids), 400):
                chunk_ids = pending_song_ids[start_idx:start_idx + 400]
                placeholders = ",".join("?" for _ in chunk_ids)
                for lr in conn.execute(
                    f"SELECT song_id, started_at, seconds FROM listening "
                    f"WHERE owner = ? AND started_at >= ? AND song_id IN ({placeholders})",
                    [owner, min_shown_cutoff, *chunk_ids],
                ).fetchall():
                    listening_by_song.setdefault(lr["song_id"], []).append(
                        (float(lr["started_at"]), float(lr["seconds"]))
                    )
            inserted_implicit = False
            for row in pending:
                sid = row["song_id"]
                prev_state = int(row["converted"] or 0)
                shown_cutoff = float(row["last_shown_at"]) - 60.0
                post_plays = [
                    (ts, sec) for ts, sec in listening_by_song.get(sid, ())
                    if ts >= shown_cutoff
                ]
                qualifying_repeats = sum(1 for _, sec in post_plays if sec >= 60.0)
                max_post_sec = max((sec for _, sec in post_plays), default=0.0)
                last_post_at = max((ts for ts, _ in post_plays), default=0.0)
                local_repeat = qualifying_repeats >= 2
                local_complete = max_post_sec >= 90.0 and not local_repeat
                short_skip = bool(
                    post_plays and 0.0 < max_post_sec < 20.0
                    and (now - last_post_at) >= 60.0
                    and sid not in strong_set
                    and sid not in explicit_rated
                )
                if sid in strong_set or local_repeat or local_complete:
                    artists = _json_list(row["artists"])
                    styles = _json_list(row["styles"])
                    moods = _json_list(row["moods"])
                    sources = _json_list(row["sources"])
                    if local_repeat:
                        imp_weight, imp_action, ev_origin = 1.05, "complete", "user_repeat"
                    elif sid in strong_set:
                        imp_weight, imp_action, ev_origin = 0.95, "save", "user_save"
                    else:
                        imp_weight, imp_action, ev_origin = 0.65, "complete", "user_complete"
                    self._apply_signal_conn(
                        conn, owner, weight=imp_weight, now=now, song_id=sid,
                        artists=artists, styles=styles, moods=moods,
                        language=row["language"], decade=row["decade"], sources=sources,
                    )
                    conn.execute(
                        "UPDATE rec_impressions SET converted = 1 WHERE owner = ? AND song_id = ?",
                        (owner, sid),
                    )
                    linked_imp = self._advance_exposure_stage_conn(
                        conn, owner, stage="feedback", now=now, song_id=sid,
                    )
                    req_id = None
                    if linked_imp:
                        req_row = conn.execute(
                            "SELECT request_id FROM rec_exposure_events WHERE impression_id = ?",
                            (linked_imp,),
                        ).fetchone()
                        req_id = req_row["request_id"] if req_row else None
                    conn.execute("""
                        INSERT INTO rec_feedback
                            (owner, created_at, updated_at, action, song_id, artist, style, mood, language, decade, source,
                             weight, note, scope, origin, artists_json, styles_json, moods_json, sources_json,
                             request_id, impression_id, source_channel, event_origin)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, 'full', 'implicit', ?, ?, ?, ?, ?, ?, ?, ?)
                    """, (
                        owner, now, now, imp_action, sid,
                        artists[0] if artists else None,
                        styles[0] if styles else None,
                        moods[0] if moods else None,
                        row["language"], row["decade"],
                        sources[0] if sources else None,
                        imp_weight,
                        json.dumps(artists, ensure_ascii=False) if artists else None,
                        json.dumps(styles, ensure_ascii=False) if styles else None,
                        json.dumps(moods, ensure_ascii=False) if moods else None,
                        json.dumps(sources, ensure_ascii=False) if sources else None,
                        req_id, linked_imp, sources[0] if sources else None, ev_origin,
                    ))
                    converted.append(int(sid))
                    inserted_implicit = True
                elif short_skip:
                    artists = _json_list(row["artists"])
                    styles = _json_list(row["styles"])
                    moods = _json_list(row["moods"])
                    sources = _json_list(row["sources"])
                    self._apply_signal_conn(
                        conn, owner, weight=-0.5, now=now, song_id=sid,
                        artists=artists, styles=styles, moods=moods,
                        language=row["language"], decade=row["decade"], sources=sources,
                        scope="vibe",
                    )
                    conn.execute(
                        "UPDATE rec_impressions SET converted = -1 WHERE owner = ? AND song_id = ?",
                        (owner, sid),
                    )
                    linked_imp = self._advance_exposure_stage_conn(
                        conn, owner, stage="feedback", now=now, song_id=sid,
                    )
                    req_id = None
                    if linked_imp:
                        req_row = conn.execute(
                            "SELECT request_id FROM rec_exposure_events WHERE impression_id = ?",
                            (linked_imp,),
                        ).fetchone()
                        req_id = req_row["request_id"] if req_row else None
                    conn.execute("""
                        INSERT INTO rec_feedback
                            (owner, created_at, updated_at, action, song_id, artist, style, mood, language, decade, source,
                             weight, note, scope, origin, artists_json, styles_json, moods_json, sources_json,
                             request_id, impression_id, source_channel, event_origin)
                        VALUES (?, ?, ?, 'skip', ?, ?, ?, ?, ?, ?, ?, -0.5, NULL, 'vibe', 'implicit', ?, ?, ?, ?, ?, ?, ?, 'user_skip')
                    """, (
                        owner, now, now, sid,
                        artists[0] if artists else None,
                        styles[0] if styles else None,
                        moods[0] if moods else None,
                        row["language"], row["decade"],
                        sources[0] if sources else None,
                        json.dumps(artists, ensure_ascii=False) if artists else None,
                        json.dumps(styles, ensure_ascii=False) if styles else None,
                        json.dumps(moods, ensure_ascii=False) if moods else None,
                        json.dumps(sources, ensure_ascii=False) if sources else None,
                        req_id, linked_imp, sources[0] if sources else None,
                    ))
                    skipped.append(int(sid))
                    inserted_implicit = True
                elif prev_state == 0 and sid in audition_set:
                    conn.execute(
                        "UPDATE rec_impressions SET converted = 2 WHERE owner = ? AND song_id = ?",
                        (owner, sid),
                    )
                    self._advance_exposure_stage_conn(
                        conn, owner, stage="played", now=now, song_id=sid,
                    )
                    audited.append(int(sid))
            if inserted_implicit:
                conn.execute("""
                    DELETE FROM rec_feedback WHERE owner = ? AND id NOT IN (
                        SELECT id FROM rec_feedback WHERE owner = ? ORDER BY created_at DESC, id DESC LIMIT ?
                    )
                """, (owner, owner, _MAX_FEEDBACK_ROWS))
        return {
            "converted_songs": converted,
            "skipped_songs": skipped,
            "audited_songs": audited,
            "ignored_songs": ignored,
        }

    @staticmethod
    def _prequential_offline_eval(fb_rows):
        """Chronological prequential evaluation: score each explicit pos/neg event using prior events only."""
        sim = {dim: {} for dim in BANDIT_HALF_LIVES}
        pos_scores, neg_scores = [], []
        seen_events = 0

        def get_aff(dim, key, ts):
            norm = _norm_bandit_dim_key(dim, key)
            entry = sim[dim].get(norm)
            if not entry:
                return None
            a, b = _decay_beta(dim, entry[0], entry[1], entry[2], ts)
            return 2.0 * (a / (a + b)) - 1.0

        def update_sim(dim, key, delta, ts):
            norm = _norm_bandit_dim_key(dim, key)
            if not norm or not delta:
                return
            entry = sim[dim].get(norm)
            if entry:
                a, b = _decay_beta(dim, entry[0], entry[1], entry[2], ts)
            else:
                a, b = PRIOR_ALPHA, PRIOR_BETA
            if delta > 0:
                a = min(200.0, a + delta)
            else:
                b = min(200.0, b + abs(delta))
            sim[dim][norm] = (a, b, ts)

        for row in fb_rows:
            action = row["action"]
            if action in ("unblock", "impression", "audition"):
                continue
            weight = float(row["weight"] or 0.0)
            if not weight:
                continue
            ts = float(row["created_at"])
            artists = _json_list(row["artists_json"]) or ([row["artist"]] if row["artist"] else [])
            styles = _json_list(row["styles_json"]) or ([row["style"]] if row["style"] else [])
            moods = _json_list(row["moods_json"]) or ([row["mood"]] if row["mood"] else [])
            sources = _json_list(row["sources_json"]) or ([row["source"]] if row["source"] else [])
            tags = _json_list(row["reason_tags"])

            if row["origin"] == "explicit" and seen_events >= 2 and abs(weight) >= 0.4:
                pred = 0.0
                for dim, vals, w_mult in (
                    ("artist", artists, 1.0),
                    ("style", styles, 0.8),
                    ("mood", moods, 0.5),
                    ("tag", tags, 1.2),
                    ("source", sources, 0.6),
                ):
                    hits = [a for v in vals if (a := get_aff(dim, v, ts)) is not None]
                    if hits:
                        pred += w_mult * (sum(hits) / len(hits))
                for dim, single, w_mult in (("language", row["language"], 0.35), ("decade", row["decade"], 0.35)):
                    if single and (a := get_aff(dim, single, ts)) is not None:
                        pred += w_mult * a
                if weight > 0:
                    pos_scores.append(pred)
                else:
                    neg_scores.append(pred)

            scope = row["scope"] if row["scope"] in _SCOPE_MULTIPLIERS else "full"
            mults = _SCOPE_MULTIPLIERS[scope]
            song_key = row["song_id"]
            for dim, vals in (("artist", artists), ("style", styles), ("mood", moods), ("tag", tags), ("source", sources)):
                if not vals:
                    continue
                scale = _DIMENSION_SCALES[dim] * mults.get(dim, 1.0)
                if dim == "style" and song_key is not None:
                    scale *= 0.45
                elif dim == "mood" and song_key is not None:
                    scale *= 0.55
                if not scale:
                    continue
                div = 1 if dim == "tag" else max(1, min(len(vals), 3))
                for val in vals[:8]:
                    update_sim(dim, val, (weight * scale) / div, ts)
            for dim, single in (("language", row["language"]), ("decade", row["decade"])):
                if single:
                    scale = _DIMENSION_SCALES[dim] * mults.get(dim, 1.0)
                    if scale:
                        update_sim(dim, single, weight * scale, ts)
            seen_events += 1

        auc = None
        if pos_scores and neg_scores:
            wins = 0.0
            total_pairs = len(pos_scores) * len(neg_scores)
            for p in pos_scores:
                for n in neg_scores:
                    if p > n:
                        wins += 1.0
                    elif p == n:
                        wins += 0.5
            auc = round(wins / total_pairs, 4)
        return {
            "evaluated_positive": len(pos_scores),
            "evaluated_negative": len(neg_scores),
            "mean_positive_score": round(sum(pos_scores) / len(pos_scores), 4) if pos_scores else None,
            "mean_negative_score": round(sum(neg_scores) / len(neg_scores), 4) if neg_scores else None,
            "pairwise_auc": auc,
        }

    def recommendation_memory(self, owner, *, now=None, recent_limit=10, include_quality_metrics=True):
        owner = str(owner)
        now = float(time.time() if now is None else now)
        empty = {
            "bandit": {dim: {} for dim in BANDIT_HALF_LIVES},
            "impressions": {},
            "pool_impressions": {},
            "category_cooldowns": {},
            "positive_song_ids": [],
            "negative_song_ids": [],
            "disliked_songs": set(),
            "disliked_song_details": [],
            "blocked_songs": set(),
            "blocked_song_details": [],
            "blocked_artists": set(),
            "feedback_stats": {"total": 0, "explicit": 0, "implicit": 0, "positive": 0, "negative": 0},
            "memory_sync": {
                "last_feedback_id": None,
                "last_feedback_at": None,
                "last_updated_at": None,
                "last_batch_at": None,
                "last_active_agent": None,
                "total_feedback_events": 0,
            },
            "agent_contributions": {},
            "recent_batches": [],
            "quality_metrics": {
                "explicit_hit_rate": None,
                "explicit_negative_rate": None,
                "primary_conversion_rate": None,
                "primary_audit_rate": None,
                "primary_repeat_rate": None,
                "recent_style_coverage": 0,
                "offline_eval": {
                    "evaluated_positive": 0, "evaluated_negative": 0,
                    "mean_positive_score": None, "mean_negative_score": None, "pairwise_auc": None,
                },
            },
            "recent_notes": [],
            "recent_feedback": [],
        }
        with self.connect(create=False) as conn:
            if conn is None:
                return empty
            bandit = {dim: {} for dim in BANDIT_HALF_LIVES}
            for row in conn.execute(
                "SELECT dimension, key, alpha, beta, updated_at FROM rec_bandit WHERE owner = ?",
                (owner,),
            ).fetchall():
                dim = row["dimension"]
                if dim not in bandit:
                    continue
                alpha, beta = _decay_beta(dim, row["alpha"], row["beta"], row["updated_at"], now)
                bandit[dim][row["key"]] = _beta_metrics(alpha, beta)

            impressions, pool_impressions = {}, {}
            recent_style_families = set()
            primary_rows_count = 0
            primary_converted = 0
            primary_audited = 0
            primary_repeated = 0
            for idx, row in enumerate(conn.execute(
                "SELECT song_id, last_shown_at, shown_count, converted, exposure_kind, styles "
                "FROM rec_impressions WHERE owner = ? ORDER BY last_shown_at DESC",
                (owner,),
            ).fetchall()):
                try:
                    sid = int(row["song_id"])
                except ValueError:
                    continue
                entry = {
                    "last_shown_at": row["last_shown_at"],
                    "shown_count": row["shown_count"],
                    "converted": row["converted"],
                }
                kind = row["exposure_kind"] or "primary"
                if kind == "pool":
                    pool_impressions[sid] = entry
                else:
                    impressions[sid] = entry
                    primary_rows_count += 1
                    if row["converted"] == 1:
                        primary_converted += 1
                    elif row["converted"] == 2:
                        primary_audited += 1
                    if int(row["shown_count"] or 0) > 1:
                        primary_repeated += 1
                    if primary_rows_count <= 50:
                        for st in _json_list(row["styles"]):
                            fam = st.split("-", 1)[0].split("/", 1)[0].strip().casefold()
                            if fam:
                                recent_style_families.add(fam)

            category_cooldowns = {}
            for row in conn.execute(
                "SELECT category, last_explored_at, explore_count FROM rec_category_cooldown WHERE owner = ?",
                (owner,),
            ).fetchall():
                category_cooldowns[row["category"]] = {
                    "last_explored_at": float(row["last_explored_at"]),
                    "explore_count": int(row["explore_count"] or 1),
                }

            blocked_songs, blocked_artists = set(), set()
            blocked_song_rows = []
            for row in conn.execute(
                "SELECT kind, value, created_at, note FROM rec_blocks WHERE owner = ? ORDER BY created_at DESC",
                (owner,),
            ).fetchall():
                if row["kind"] == "song":
                    try:
                        bsid = int(row["value"])
                        blocked_songs.add(bsid)
                        blocked_song_rows.append((bsid, float(row["created_at"]), row["note"]))
                    except ValueError:
                        pass
                elif row["kind"] == "artist":
                    blocked_artists.add(row["value"])

            stats_row = conn.execute(
                "SELECT COUNT(*) AS total, "
                "MAX(id) AS last_id, "
                "MAX(created_at) AS last_at, "
                "MAX(COALESCE(updated_at, created_at)) AS last_updated_at, "
                "SUM(CASE WHEN origin = 'explicit' AND action NOT IN ('unblock', 'delivered', 'impression', 'audition') THEN 1 ELSE 0 END) AS exp, "
                "SUM(CASE WHEN origin != 'explicit' THEN 1 ELSE 0 END) AS imp, "
                "SUM(CASE WHEN weight > 0 THEN 1 ELSE 0 END) AS pos, "
                "SUM(CASE WHEN weight < 0 THEN 1 ELSE 0 END) AS neg, "
                "SUM(CASE WHEN origin = 'explicit' AND weight > 0.3 THEN 1 ELSE 0 END) AS exp_pos, "
                "SUM(CASE WHEN origin = 'explicit' AND weight < -0.3 THEN 1 ELSE 0 END) AS exp_neg "
                "FROM rec_feedback WHERE owner = ?",
                (owner,),
            ).fetchone()

            agent_contributions = {}
            for ar in conn.execute(
                "SELECT COALESCE(source_agent, 'unattributed') AS agent, "
                "SUM(CASE WHEN origin = 'explicit' AND action NOT IN ('unblock', 'delivered', 'impression', 'audition') THEN 1 ELSE 0 END) AS exp, "
                "SUM(CASE WHEN origin != 'explicit' THEN 1 ELSE 0 END) AS imp, "
                "SUM(CASE WHEN weight > 0 THEN 1 ELSE 0 END) AS pos, "
                "SUM(CASE WHEN weight < 0 THEN 1 ELSE 0 END) AS neg, "
                "MAX(created_at) AS last_at "
                "FROM rec_feedback WHERE owner = ? GROUP BY 1",
                (owner,),
            ).fetchall():
                agent_contributions[ar["agent"]] = {
                    "explicit": int(ar["exp"] or 0),
                    "implicit": int(ar["imp"] or 0),
                    "positive": int(ar["pos"] or 0),
                    "negative": int(ar["neg"] or 0),
                    "batches": 0,
                    "last_active_at": float(ar["last_at"]) if ar["last_at"] is not None else None,
                }
            for br in conn.execute(
                "SELECT COALESCE(source_agent, 'unattributed') AS agent, COUNT(*) AS cnt, MAX(created_at) AS last_at "
                "FROM rec_batches WHERE owner = ? GROUP BY 1",
                (owner,),
            ).fetchall():
                entry = agent_contributions.setdefault(br["agent"], {
                    "explicit": 0, "implicit": 0, "positive": 0, "negative": 0,
                    "batches": 0, "last_active_at": None,
                })
                entry["batches"] = int(br["cnt"] or 0)
                b_at = float(br["last_at"]) if br["last_at"] is not None else None
                if b_at is not None and (entry["last_active_at"] is None or b_at > entry["last_active_at"]):
                    entry["last_active_at"] = b_at

            recent_batch_rows = conn.execute(
                "SELECT b.request_id, b.batch_id, b.source_agent, b.mode, b.delivered_count, b.created_at, "
                "(SELECT COUNT(*) FROM rec_exposure_events e WHERE e.owner = b.owner AND e.request_id = b.request_id "
                " AND e.stage != 'candidate' AND NOT EXISTS ("
                "   SELECT 1 FROM rec_feedback f WHERE f.owner = e.owner "
                "   AND f.action NOT IN ('unblock', 'delivered', 'impression', 'audition') "
                "   AND (f.impression_id = e.impression_id OR (f.impression_id IS NULL AND f.song_id = e.song_id AND f.created_at >= e.created_at - 60))"
                " )) AS unrated_count "
                "FROM rec_batches b WHERE b.owner = ? ORDER BY b.created_at DESC LIMIT 5",
                (owner,),
            ).fetchall()
            recent_batches = [
                {
                    "request_id": r["request_id"],
                    "batch_id": r["batch_id"],
                    "source_agent": r["source_agent"],
                    "mode": r["mode"],
                    "delivered_count": int(r["delivered_count"] or 0),
                    "unrated_count": int(r["unrated_count"] or 0),
                    "created_at": float(r["created_at"]),
                }
                for r in recent_batch_rows
            ]
            last_batch_at = recent_batches[0]["created_at"] if recent_batches else None
            last_active_row = conn.execute(
                "SELECT source_agent FROM rec_feedback WHERE owner = ? AND source_agent IS NOT NULL "
                "ORDER BY created_at DESC, id DESC LIMIT 1",
                (owner,),
            ).fetchone()
            last_active_agent = last_active_row["source_agent"] if last_active_row else (
                recent_batches[0]["source_agent"] if recent_batches else None
            )

            if include_quality_metrics:
                all_fb_chron = conn.execute("""
                    SELECT id, created_at, action, rating, song_id, artist, style, mood, language, decade, source,
                           weight, reason_tags, scope, note, source_agent, origin,
                           artists_json, styles_json, moods_json, sources_json
                    FROM rec_feedback WHERE owner = ? ORDER BY created_at ASC, id ASC
                """, (owner,)).fetchall()
                offline_eval = self._prequential_offline_eval(all_fb_chron)
                fb_for_ids = reversed(all_fb_chron)
            else:
                offline_eval = {
                    "evaluated_positive": 0, "evaluated_negative": 0,
                    "mean_positive_score": None, "mean_negative_score": None, "pairwise_auc": None,
                }
                fb_for_ids = conn.execute("""
                    SELECT id, created_at, song_id, action, rating, artist, scope, note, source_agent, weight, origin
                    FROM rec_feedback
                    WHERE owner = ? AND origin = 'explicit' AND song_id IS NOT NULL
                    ORDER BY created_at DESC, id DESC
                """, (owner,)).fetchall()

            pos_ids, neg_ids = [], []
            disliked_songs = set()
            disliked_song_rows = []
            seen_latest = set()
            for row in fb_for_ids:
                if row["origin"] != "explicit" or not row["song_id"]:
                    continue
                act = row["action"]
                if act in ("delivered", "impression", "audition"):
                    continue
                try:
                    sid = int(row["song_id"])
                except ValueError:
                    continue
                if sid in seen_latest:
                    continue
                seen_latest.add(sid)
                w = float(row["weight"] or 0.0)
                if act == "unblock":
                    continue
                if w >= 0.8:
                    if len(pos_ids) < 30:
                        pos_ids.append(sid)
                elif w <= -0.8:
                    disliked_songs.add(sid)
                    if len(disliked_song_rows) < 50:
                        disliked_song_rows.append((
                            sid, row["id"], act, row["rating"], row["scope"] or "full",
                            row["artist"], row["note"], row["source_agent"], float(row["created_at"]),
                        ))
                    if len(neg_ids) < 30:
                        neg_ids.append(sid)

            note_rows = conn.execute(
                "SELECT id AS feedback_id, action, rating, song_id, artist, style, mood, reason_tags, scope, note, "
                "source_agent, event_origin, request_id, impression_id, created_at "
                "FROM rec_feedback "
                "WHERE owner = ? AND (note IS NOT NULL OR reason_tags IS NOT NULL) "
                "ORDER BY created_at DESC, id DESC LIMIT ?",
                (owner, recent_limit),
            ).fetchall()
            fb_rows = conn.execute(
                "SELECT id AS feedback_id, action, rating, song_id, artist, style, mood, reason_tags, language, decade, "
                "source, scope, origin, event_origin, source_agent, request_id, impression_id, weight, note, created_at "
                "FROM rec_feedback WHERE owner = ? ORDER BY created_at DESC, id DESC LIMIT ?",
                (owner, recent_limit),
            ).fetchall()

            entity_lookup_ids = {
                str(r["song_id"]) for r in (*note_rows, *fb_rows) if r["song_id"]
            } | {str(bsid) for bsid, _, _ in blocked_song_rows[:30]} | {str(row[0]) for row in disliked_song_rows}
            ent_titles = {}
            if entity_lookup_ids:
                id_list = list(entity_lookup_ids)
                for er in conn.execute(
                    f"SELECT song_id, title, artist FROM song_entities WHERE song_id IN ({','.join('?' for _ in id_list)})",
                    id_list,
                ).fetchall():
                    ent_titles[str(er["song_id"])] = (er["title"], er["artist"])

        def pack_row(row, keys):
            out = {}
            for k in keys:
                val = row[k]
                if val is None:
                    continue
                if k == "reason_tags":
                    parsed = _json_list(val)
                    if parsed:
                        out[k] = parsed
                elif k == "song_id" and str(val).isdigit():
                    out[k] = int(val)
                else:
                    out[k] = val
            sid = out.get("song_id")
            if sid is not None and str(sid) in ent_titles:
                title, ent_art = ent_titles[str(sid)]
                if title and title != "?":
                    out["title"] = title
                if not out.get("artist") and ent_art and ent_art != "?":
                    out["artist"] = ent_art
            return out

        blocked_song_details = []
        for bsid, b_ts, b_note in blocked_song_rows[:30]:
            ent = ent_titles.get(str(bsid))
            item = {"song_id": bsid, "blocked_at": b_ts}
            if ent:
                if ent[0] and ent[0] != "?":
                    item["title"] = ent[0]
                if ent[1] and ent[1] != "?":
                    item["artist"] = ent[1]
            if b_note:
                item["note"] = b_note
            blocked_song_details.append(item)

        disliked_song_details = []
        for dsid, dfb_id, dact, drating, dscope, dart, dnote, dagent, dts in disliked_song_rows:
            ent = ent_titles.get(str(dsid))
            item = {
                "song_id": dsid,
                "feedback_id": dfb_id,
                "action": dact,
                "scope": dscope,
                "created_at": dts,
            }
            if drating is not None:
                item["rating"] = drating
            if ent and ent[0] and ent[0] != "?":
                item["title"] = ent[0]
            resolved_art = dart or (ent[1] if ent and ent[1] and ent[1] != "?" else None)
            if resolved_art:
                item["artist"] = resolved_art
            if dagent:
                item["source_agent"] = dagent
            if dnote:
                item["note"] = dnote
            disliked_song_details.append(item)

        exp_total = int(stats_row["exp"] or 0)
        exp_pos = int(stats_row["exp_pos"] or 0)
        exp_neg = int(stats_row["exp_neg"] or 0)
        total_fb = int(stats_row["total"] or 0)

        return {
            "bandit": bandit,
            "impressions": impressions,
            "pool_impressions": pool_impressions,
            "category_cooldowns": category_cooldowns,
            "positive_song_ids": pos_ids,
            "negative_song_ids": neg_ids,
            "disliked_songs": disliked_songs,
            "disliked_song_details": disliked_song_details,
            "blocked_songs": blocked_songs,
            "blocked_song_details": blocked_song_details,
            "blocked_artists": blocked_artists,
            "feedback_stats": {
                "total": total_fb,
                "explicit": exp_total,
                "implicit": int(stats_row["imp"] or 0),
                "positive": int(stats_row["pos"] or 0),
                "negative": int(stats_row["neg"] or 0),
            },
            "memory_sync": {
                "last_feedback_id": int(stats_row["last_id"]) if stats_row["last_id"] is not None else None,
                "last_feedback_at": float(stats_row["last_at"]) if stats_row["last_at"] is not None else None,
                "last_updated_at": float(stats_row["last_updated_at"]) if stats_row["last_updated_at"] is not None else None,
                "last_batch_at": last_batch_at,
                "last_active_agent": last_active_agent,
                "total_feedback_events": total_fb,
            },
            "agent_contributions": agent_contributions,
            "recent_batches": recent_batches,
            "quality_metrics": {
                "explicit_hit_rate": round(exp_pos / exp_total, 4) if exp_total else None,
                "explicit_negative_rate": round(exp_neg / exp_total, 4) if exp_total else None,
                "primary_conversion_rate": round(primary_converted / primary_rows_count, 4) if primary_rows_count else None,
                "primary_audit_rate": round(primary_audited / primary_rows_count, 4) if primary_rows_count else None,
                "primary_repeat_rate": round(primary_repeated / primary_rows_count, 4) if primary_rows_count else None,
                "recent_style_coverage": len(recent_style_families),
                "offline_eval": offline_eval,
            },
            "recent_notes": [
                pack_row(row, ("feedback_id", "action", "rating", "song_id", "artist", "style", "mood",
                               "reason_tags", "scope", "note", "source_agent", "event_origin",
                               "request_id", "impression_id", "created_at"))
                for row in note_rows
            ],
            "recent_feedback": [
                pack_row(row, ("feedback_id", "action", "rating", "song_id", "artist", "style", "mood",
                               "reason_tags", "language", "decade", "source", "scope", "origin",
                               "event_origin", "source_agent", "request_id", "impression_id",
                               "weight", "note", "created_at"))
                for row in fb_rows
            ],
        }

    def record_recommendation_batch(self, owner, *, request_id, batch_id, algorithm_version,
                                    mode=None, constraints=None, strategy_variant="mcp_raw",
                                    track_impressions=True, selected_events=(), pool_events=(),
                                    decision_context=None, source_agent=None, now=None):
        """Persist a full recommendation batch and per-item exposure lifecycle events."""
        owner = str(owner)
        now = float(time.time() if now is None else now)
        clean_agent = normalize_agent_name(source_agent)
        with self.connect(immediate=True) as conn:
            conn.execute("""
                INSERT OR REPLACE INTO rec_batches
                    (request_id, owner, batch_id, created_at, algorithm_version, mode,
                     constraints_json, strategy_variant, track_impressions,
                     candidate_count, delivered_count, source_agent, decision_context_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                request_id, owner, batch_id, now, algorithm_version, mode,
                json.dumps(constraints or {}, ensure_ascii=False),
                strategy_variant or "mcp_raw",
                1 if track_impressions else 0,
                len(selected_events) + len(pool_events),
                len(selected_events),
                clean_agent,
                json.dumps(decision_context or {}, ensure_ascii=False) if decision_context else None,
            ))
            for stage, items in (("delivered", selected_events), ("candidate", pool_events)):
                for rank_pos, ev in enumerate(items, start=1):
                    conn.execute("""
                        INSERT OR REPLACE INTO rec_exposure_events
                            (impression_id, request_id, batch_id, owner, song_id, canonical_id,
                             stage, rank_pos, tier, final_score, retrieval_json, evidence_json,
                             source_agent, created_at, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """, (
                        ev["impression_id"], request_id, batch_id, owner, str(ev["song_id"]),
                        ev.get("canonical_id"), ev.get("stage", stage),
                        ev.get("rank_pos", rank_pos), ev.get("tier"),
                        ev.get("final_score"),
                        json.dumps(ev.get("retrieval_evidence") or [], ensure_ascii=False),
                        json.dumps(ev.get("evidence_summary") or {}, ensure_ascii=False),
                        clean_agent, now, now,
                    ))
            conn.execute("""
                DELETE FROM rec_batches WHERE owner = ? AND request_id NOT IN (
                    SELECT request_id FROM rec_batches WHERE owner = ? ORDER BY created_at DESC LIMIT ?
                )
            """, (owner, owner, _MAX_BATCH_ROWS))
            conn.execute("""
                DELETE FROM rec_exposure_events WHERE owner = ? AND impression_id NOT IN (
                    SELECT impression_id FROM rec_exposure_events WHERE owner = ? ORDER BY created_at DESC LIMIT ?
                )
            """, (owner, owner, _MAX_EXPOSURE_EVENT_ROWS))

    def correct_feedback(self, owner, feedback_id, *, action=None, rating=None, scope=None,
                         reason_tags=None, note=None, delete=False, now=None):
        """Correct or delete a historical feedback record and deterministically rebuild bandit state."""
        owner = str(owner)
        now = float(time.time() if now is None else now)
        with self.connect(create=False, immediate=True) as conn:
            if conn is None:
                raise ValueError(f"Feedback {feedback_id} not found")
            row = conn.execute(
                "SELECT id, action, rating, scope, weight, reason_tags, note, song_id, artist, artists_json, event_origin "
                "FROM rec_feedback WHERE owner = ? AND id = ?",
                (owner, int(feedback_id)),
            ).fetchone()
            if row is None:
                raise ValueError(f"Feedback {feedback_id} not found")
            if delete:
                conn.execute("DELETE FROM rec_feedback WHERE owner = ? AND id = ?", (owner, int(feedback_id)))
                self._sync_block_removal_conn(conn, owner, row, new_action=None)
                rebuilt = self._rebuild_bandit_conn(conn, owner, now=now)
                return {"status": "deleted", "feedback_id": int(feedback_id), "rebuilt_events": rebuilt}
            action_to_rating = {"love": 5, "like": 4, "okay": 3, "dislike": 2, "veto": 1}
            if rating is not None:
                if isinstance(rating, bool) or not isinstance(rating, int) or rating not in RATING_TO_ACTION:
                    raise ValueError(f"Unsupported feedback rating: {rating}")
                new_rating = rating
            elif action is not None:
                new_rating = action_to_rating.get(action)
            else:
                new_rating = row["rating"]
            if action is not None:
                new_action = action
            elif rating is not None:
                new_action = RATING_TO_ACTION[new_rating]
            else:
                new_action = row["action"]
            if new_action not in FEEDBACK_WEIGHTS:
                raise ValueError(f"Unsupported feedback action: {new_action}")
            if action is not None or rating is not None:
                new_weight = float(FEEDBACK_WEIGHTS[new_action])
                if row["event_origin"] in ("playlist_rotation", "system_cleanup") and new_weight < 0:
                    new_weight = 0.0
            else:
                new_weight = float(row["weight"] or 0.0)
            if scope is not None:
                if scope not in _SCOPE_MULTIPLIERS:
                    raise ValueError(f"Unsupported feedback scope: {scope}")
                new_scope = scope
            else:
                old_weight = float(row["weight"] or 0.0)
                if (new_weight < 0) != (old_weight < 0):
                    new_scope = (
                        "vibe" if (new_weight < 0 and row["song_id"] and new_action != "block_artist")
                        else "full"
                    )
                else:
                    new_scope = row["scope"] or "full"
            new_tags = _norm_list(reason_tags)[:8] if reason_tags is not None else _json_list(row["reason_tags"])
            if note is not None:
                new_note = note.strip()[:300] if isinstance(note, str) and note.strip() else None
            else:
                new_note = row["note"]
            conn.execute("""
                UPDATE rec_feedback
                SET action = ?, rating = ?, scope = ?, weight = ?, reason_tags = ?, note = ?, updated_at = ?
                WHERE owner = ? AND id = ?
            """, (
                new_action, new_rating, new_scope, new_weight,
                json.dumps(new_tags, ensure_ascii=False) if new_tags else None,
                new_note, now, owner, int(feedback_id),
            ))
            self._sync_block_removal_conn(conn, owner, row, new_action=new_action)
            if new_action == "unblock":
                if row["song_id"]:
                    conn.execute("DELETE FROM rec_blocks WHERE owner = ? AND kind = 'song' AND value = ?",
                                 (owner, row["song_id"]))
                for art in (_json_list(row["artists_json"]) or ([row["artist"]] if row["artist"] else [])):
                    norm_art = _norm_key(art)
                    if norm_art:
                        conn.execute("DELETE FROM rec_blocks WHERE owner = ? AND kind = 'artist' AND value = ?",
                                     (owner, norm_art))
            elif new_weight > 0 and row["song_id"]:
                conn.execute("DELETE FROM rec_blocks WHERE owner = ? AND kind = 'song' AND value = ?",
                             (owner, row["song_id"]))
            if new_action == "block_song" and row["song_id"]:
                conn.execute("""
                    INSERT INTO rec_blocks (owner, kind, value, created_at, note)
                    VALUES (?, 'song', ?, ?, ?)
                    ON CONFLICT (owner, kind, value)
                    DO UPDATE SET created_at = excluded.created_at, note = COALESCE(excluded.note, rec_blocks.note)
                """, (owner, row["song_id"], now, new_note))
            elif new_action == "block_artist":
                for art in (_json_list(row["artists_json"]) or ([row["artist"]] if row["artist"] else [])):
                    norm_art = _norm_key(art)
                    if norm_art:
                        conn.execute("""
                            INSERT INTO rec_blocks (owner, kind, value, created_at, note)
                            VALUES (?, 'artist', ?, ?, ?)
                            ON CONFLICT (owner, kind, value)
                            DO UPDATE SET created_at = excluded.created_at, note = COALESCE(excluded.note, rec_blocks.note)
                        """, (owner, norm_art, now, new_note))
            rebuilt = self._rebuild_bandit_conn(conn, owner, now=now)
            return {
                "status": "corrected",
                "feedback_id": int(feedback_id),
                "action": new_action,
                "rating": new_rating,
                "scope": new_scope,
                "weight": new_weight,
                "reason_tags": new_tags,
                "note": new_note,
                "rebuilt_events": rebuilt,
            }

    def get_song_exposure_summary(self, owner, song_ids):
        """Bulk lookup exposure counts, last stage, last shown time, and feedback counts for song IDs."""
        clean_ids = [str(sid) for sid in (song_ids or ()) if sid is not None]
        if not clean_ids:
            return {}
        owner = str(owner)
        with self.connect(create=False) as conn:
            if conn is None:
                return {}
            placeholders = ",".join("?" for _ in clean_ids)
            out = {}
            for row in conn.execute(
                f"SELECT song_id, last_shown_at, shown_count, converted, exposure_kind "
                f"FROM rec_impressions WHERE owner = ? AND song_id IN ({placeholders})",
                [owner, *clean_ids],
            ).fetchall():
                sid = int(row["song_id"]) if str(row["song_id"]).isdigit() else row["song_id"]
                conv = int(row["converted"] or 0)
                out[sid] = {
                    "previously_shown": (row["exposure_kind"] or "primary") == "primary",
                    "exposure_kind": row["exposure_kind"] or "primary",
                    "shown_count": int(row["shown_count"] or 0),
                    "last_shown_at": float(row["last_shown_at"]),
                    "converted_state": {0: "unrated", 1: "positive", 2: "audited", -1: "negative", -2: "ignored"}.get(conv, "unrated"),
                    "latest_stage": None,
                    "latest_request_id": None,
                    "latest_impression_id": None,
                    "feedback_count": 0,
                    "latest_feedback_action": None,
                }
            for row in conn.execute(
                f"SELECT song_id, impression_id, request_id, stage, created_at "
                f"FROM rec_exposure_events WHERE owner = ? AND song_id IN ({placeholders}) "
                f"ORDER BY created_at DESC",
                [owner, *clean_ids],
            ).fetchall():
                sid = int(row["song_id"]) if str(row["song_id"]).isdigit() else row["song_id"]
                entry = out.setdefault(sid, {
                    "previously_shown": row["stage"] != "candidate",
                    "exposure_kind": "candidate" if row["stage"] == "candidate" else "primary",
                    "shown_count": 0,
                    "last_shown_at": float(row["created_at"]),
                    "converted_state": "unrated",
                    "latest_stage": None,
                    "latest_request_id": None,
                    "latest_impression_id": None,
                    "feedback_count": 0,
                    "latest_feedback_action": None,
                })
                if entry["latest_stage"] is None:
                    entry["latest_stage"] = row["stage"]
                    entry["latest_request_id"] = row["request_id"]
                    entry["latest_impression_id"] = row["impression_id"]
            for row in conn.execute(
                f"SELECT song_id, action, created_at FROM rec_feedback "
                f"WHERE owner = ? AND song_id IN ({placeholders}) ORDER BY created_at DESC, id DESC",
                [owner, *clean_ids],
            ).fetchall():
                sid = int(row["song_id"]) if str(row["song_id"]).isdigit() else row["song_id"]
                entry = out.setdefault(sid, {
                    "previously_shown": False,
                    "exposure_kind": None,
                    "shown_count": 0,
                    "last_shown_at": None,
                    "converted_state": "unrated",
                    "latest_stage": "feedback",
                    "latest_request_id": None,
                    "latest_impression_id": None,
                    "feedback_count": 0,
                    "latest_feedback_action": None,
                })
                entry["feedback_count"] += 1
                if entry["latest_feedback_action"] is None:
                    entry["latest_feedback_action"] = row["action"]
            return out

    @staticmethod
    def _agent_filter_clause(column, raw_agent, *, exclude=False):
        if raw_agent is None or (isinstance(raw_agent, str) and not raw_agent.strip()):
            return None, ()
        if isinstance(raw_agent, str) and raw_agent.strip().casefold() == "unattributed":
            return (f"{column} IS NOT NULL" if exclude else f"{column} IS NULL"), ()
        clean = normalize_agent_name(raw_agent)
        if clean is None:
            return ("1 = 1" if exclude else "1 = 0"), ()
        if exclude:
            return f"({column} IS NULL OR {column} != ?)", (clean,)
        return f"{column} = ?", (clean,)

    def get_recommendation_history(self, owner, *, since=None, until=None, song_id=None,
                                   request_id=None, batch_id=None, stage=None,
                                   source_agent=None, exclude_source_agent=None,
                                   unrated_only=False, include_candidates=False,
                                   limit=20, offset=0):
        """Query exposure ledger & recommendation batches with pagination and feedback linkage."""
        owner = str(owner)
        limit = max(1, min(int(limit), 100))
        offset = max(0, int(offset))
        b_ag_sql, b_ag_args = self._agent_filter_clause("source_agent", source_agent)
        b_ex_sql, b_ex_args = self._agent_filter_clause("source_agent", exclude_source_agent, exclude=True)
        e_ag_sql, e_ag_args = self._agent_filter_clause("e.source_agent", source_agent)
        e_ex_sql, e_ex_args = self._agent_filter_clause("e.source_agent", exclude_source_agent, exclude=True)
        has_agent_filter = b_ag_sql is not None
        with self.connect(create=False) as conn:
            if conn is None:
                return {"batches": [], "exposures": [], "total": 0, "has_more": False, "next_offset": None}

            # 1. Batches summary
            b_clauses, b_args = ["owner = ?"], [owner]
            if since is not None:
                b_clauses.append("created_at >= ?")
                b_args.append(float(since))
            if until is not None:
                b_clauses.append("created_at <= ?")
                b_args.append(float(until))
            if request_id:
                b_clauses.append("request_id = ?")
                b_args.append(str(request_id))
            if batch_id:
                b_clauses.append("batch_id = ?")
                b_args.append(str(batch_id))
            if b_ag_sql:
                b_clauses.append(b_ag_sql)
                b_args.extend(b_ag_args)
            if b_ex_sql:
                b_clauses.append(b_ex_sql)
                b_args.extend(b_ex_args)
            batch_rows = conn.execute(
                f"SELECT request_id, batch_id, created_at, algorithm_version, mode, constraints_json, "
                f"strategy_variant, track_impressions, candidate_count, delivered_count, source_agent "
                f"FROM rec_batches WHERE {' AND '.join(b_clauses)} ORDER BY created_at DESC LIMIT ?",
                [*b_args, min(limit, 30)],
            ).fetchall()
            batches = [
                {
                    "request_id": r["request_id"],
                    "batch_id": r["batch_id"],
                    "created_at": float(r["created_at"]),
                    "algorithm_version": r["algorithm_version"],
                    "mode": r["mode"],
                    "constraints": _json_obj(r["constraints_json"], {}),
                    "strategy_variant": r["strategy_variant"],
                    "track_impressions": bool(r["track_impressions"]),
                    "candidate_count": int(r["candidate_count"] or 0),
                    "delivered_count": int(r["delivered_count"] or 0),
                    "source_agent": r["source_agent"],
                }
                for r in batch_rows
            ]

            # 2. Exposure events (with feedback & legacy impression linkage)
            e_clauses, e_args = ["e.owner = ?"], [owner]
            if since is not None:
                e_clauses.append("e.created_at >= ?")
                e_args.append(float(since))
            if until is not None:
                e_clauses.append("e.created_at <= ?")
                e_args.append(float(until))
            if song_id is not None:
                e_clauses.append("e.song_id = ?")
                e_args.append(str(song_id))
            if request_id:
                e_clauses.append("e.request_id = ?")
                e_args.append(str(request_id))
            if batch_id:
                e_clauses.append("e.batch_id = ?")
                e_args.append(str(batch_id))
            if e_ag_sql:
                e_clauses.append(e_ag_sql)
                e_args.extend(e_ag_args)
            if e_ex_sql:
                e_clauses.append(e_ex_sql)
                e_args.extend(e_ex_args)
            if stage:
                e_clauses.append("e.stage = ?")
                e_args.append(str(stage))
            elif not include_candidates:
                e_clauses.append("e.stage != 'candidate'")
            if unrated_only:
                e_clauses.append(
                    "NOT EXISTS (SELECT 1 FROM rec_feedback f WHERE f.owner = e.owner "
                    "AND f.action NOT IN ('unblock', 'delivered', 'impression', 'audition') "
                    "AND (f.impression_id = e.impression_id OR (f.impression_id IS NULL AND f.song_id = e.song_id AND f.created_at >= e.created_at - 60)))"
                )

            where_sql = " AND ".join(e_clauses)
            total = conn.execute(
                f"SELECT COUNT(*) FROM rec_exposure_events e WHERE {where_sql}", e_args,
            ).fetchone()[0]
            rows = conn.execute(
                f"SELECT e.impression_id, e.request_id, e.batch_id, e.song_id, e.canonical_id, e.stage, "
                f"e.rank_pos, e.tier, e.final_score, e.retrieval_json, e.evidence_json, e.source_agent, "
                f"e.created_at, e.updated_at, "
                f"(SELECT COUNT(*) FROM rec_exposure_events e2 WHERE e2.owner = e.owner AND e2.song_id = e.song_id AND e2.stage != 'candidate') AS repeat_count, "
                f"(SELECT shown_count FROM rec_impressions i WHERE i.owner = e.owner AND i.song_id = e.song_id) AS legacy_shown_count "
                f"FROM rec_exposure_events e WHERE {where_sql} "
                f"ORDER BY e.created_at DESC, e.rank_pos ASC LIMIT ? OFFSET ?",
                [*e_args, limit, offset],
            ).fetchall()

            page_imp_ids = list({r["impression_id"] for r in rows if r["impression_id"]})
            page_song_ids = list({r["song_id"] for r in rows if r["song_id"]})
            fb_by_imp, fb_by_song = {}, {}
            if page_imp_ids or page_song_ids:
                fb_conds, fb_params = [], [owner]
                if page_imp_ids:
                    fb_conds.append(f"impression_id IN ({','.join('?' for _ in page_imp_ids)})")
                    fb_params.extend(page_imp_ids)
                if page_song_ids:
                    fb_conds.append(f"song_id IN ({','.join('?' for _ in page_song_ids)})")
                    fb_params.extend(page_song_ids)
                for fr in conn.execute(
                    f"SELECT id, action, rating, origin, event_origin, source_agent, created_at, song_id, impression_id "
                    f"FROM rec_feedback WHERE owner = ? AND ({' OR '.join(fb_conds)}) "
                    f"ORDER BY created_at DESC, id DESC",
                    fb_params,
                ).fetchall():
                    if fr["impression_id"]:
                        fb_by_imp.setdefault(fr["impression_id"], []).append(fr)
                    if fr["song_id"]:
                        fb_by_song.setdefault(fr["song_id"], []).append(fr)

            exposures = []
            for r in rows:
                sid_str = r["song_id"]
                ev_ts = float(r["created_at"]) - 60.0
                seen_fb = set()
                fb_rows = []
                for fr in fb_by_imp.get(r["impression_id"], ()):
                    if fr["id"] not in seen_fb:
                        seen_fb.add(fr["id"])
                        fb_rows.append(fr)
                for fr in fb_by_song.get(sid_str, ()):
                    if fr["id"] not in seen_fb and float(fr["created_at"]) >= ev_ts:
                        if fr["impression_id"] is None or fr["impression_id"] == r["impression_id"]:
                            seen_fb.add(fr["id"])
                            fb_rows.append(fr)
                fb_rows = fb_rows[:5]
                actions = [fr["action"] for fr in fb_rows]
                exposures.append({
                    "impression_id": r["impression_id"],
                    "request_id": r["request_id"],
                    "batch_id": r["batch_id"],
                    "song_id": int(sid_str) if sid_str.isdigit() else sid_str,
                    "canonical_id": r["canonical_id"],
                    "stage": r["stage"],
                    "rank_pos": r["rank_pos"],
                    "tier": r["tier"],
                    "final_score": r["final_score"],
                    "retrieval_evidence": _json_obj(r["retrieval_json"], []),
                    "evidence_summary": _json_obj(r["evidence_json"], {}),
                    "source_agent": r["source_agent"],
                    "created_at": float(r["created_at"]),
                    "updated_at": float(r["updated_at"]),
                    "repeat_exposure_count": max(int(r["repeat_count"] or 0), int(r["legacy_shown_count"] or 0)),
                    "played": r["stage"] in ("played", "feedback") or any(a in ("play", "complete", "skip", "audition") for a in actions),
                    "skipped": "skip" in actions,
                    "saved": "save" in actions or "love" in actions,
                    "feedback": [
                        {
                            "feedback_id": fr["id"],
                            "action": fr["action"],
                            "rating": fr["rating"],
                            "origin": fr["origin"],
                            "event_origin": fr["event_origin"],
                            "source_agent": fr["source_agent"],
                            "created_at": float(fr["created_at"]),
                        }
                        for fr in fb_rows
                    ],
                })

            # Fallback to legacy pre-v5 rec_impressions if no v5 exposure events match (e.g. historical queries).
            legacy_impressions = []
            if (total == 0 and not request_id and not batch_id and not has_agent_filter
                    and (not stage or stage in ("delivered", "impression"))):
                l_clauses, l_args = ["owner = ?", "exposure_kind = 'primary'"], [owner]
                if since is not None:
                    l_clauses.append("last_shown_at >= ?")
                    l_args.append(float(since))
                if until is not None:
                    l_clauses.append("last_shown_at <= ?")
                    l_args.append(float(until))
                if song_id is not None:
                    l_clauses.append("song_id = ?")
                    l_args.append(str(song_id))
                if unrated_only:
                    l_clauses.append("converted = 0")
                l_where = " AND ".join(l_clauses)
                total = conn.execute(f"SELECT COUNT(*) FROM rec_impressions WHERE {l_where}", l_args).fetchone()[0]
                l_rows = conn.execute(
                    f"SELECT song_id, last_shown_at, shown_count, sources, artists, styles, converted "
                    f"FROM rec_impressions WHERE {l_where} ORDER BY last_shown_at DESC LIMIT ? OFFSET ?",
                    [*l_args, limit, offset],
                ).fetchall()
                for r in l_rows:
                    conv = int(r["converted"] or 0)
                    legacy_impressions.append({
                        "impression_id": None,
                        "request_id": None,
                        "batch_id": None,
                        "song_id": int(r["song_id"]) if str(r["song_id"]).isdigit() else r["song_id"],
                        "stage": ("feedback" if conv in (1, -1) else ("played" if conv == 2 else "delivered")),
                        "legacy_record": True,
                        "last_shown_at": float(r["last_shown_at"]),
                        "repeat_exposure_count": int(r["shown_count"] or 1),
                        "sources": _json_list(r["sources"]),
                        "artists": _json_list(r["artists"]),
                        "styles": _json_list(r["styles"]),
                        "played": conv in (1, 2, -1),
                        "skipped": False,
                        "saved": conv == 1,
                    })
                exposures = legacy_impressions

        has_more = (offset + len(exposures)) < total
        return {
            "batches": batches,
            "exposures": exposures,
            "total": int(total),
            "limit": limit,
            "offset": offset,
            "has_more": has_more,
            "next_offset": (offset + len(exposures)) if has_more else None,
        }

    def get_feedback_history(self, owner, *, since=None, until=None, since_feedback_id=None,
                             since_updated_at=None, song_id=None, request_id=None, impression_id=None,
                             action=None, origin=None, event_origin=None, source_agent=None,
                             exclude_source_agent=None, limit=30, offset=0):
        """Return paginated full audit rows from rec_feedback with cursor sync & cached song titles."""
        owner = str(owner)
        limit = max(1, min(int(limit), 100))
        offset = max(0, int(offset))
        f_ag_sql, f_ag_args = self._agent_filter_clause("source_agent", source_agent)
        f_ex_sql, f_ex_args = self._agent_filter_clause("source_agent", exclude_source_agent, exclude=True)
        with self.connect(create=False) as conn:
            if conn is None:
                return {
                    "items": [], "total": 0, "limit": limit, "offset": offset,
                    "has_more": False, "next_offset": None, "latest_feedback_id": None,
                    "latest_updated_at": None,
                }
            clauses, args = ["owner = ?"], [owner]
            if since is not None:
                clauses.append("created_at >= ?")
                args.append(float(since))
            if until is not None:
                clauses.append("created_at <= ?")
                args.append(float(until))
            if since_feedback_id is not None:
                clauses.append("id > ?")
                args.append(int(since_feedback_id))
            if since_updated_at is not None:
                clauses.append("COALESCE(updated_at, created_at) > ?")
                args.append(float(since_updated_at))
            if song_id is not None:
                clauses.append("song_id = ?")
                args.append(str(song_id))
            if request_id:
                clauses.append("request_id = ?")
                args.append(str(request_id))
            if impression_id:
                clauses.append("impression_id = ?")
                args.append(str(impression_id))
            if action:
                clauses.append("action = ?")
                args.append(str(action))
            if origin:
                clauses.append("origin = ?")
                args.append(str(origin))
            if event_origin:
                clauses.append("event_origin = ?")
                args.append(str(event_origin))
            if f_ag_sql:
                clauses.append(f_ag_sql)
                args.extend(f_ag_args)
            if f_ex_sql:
                clauses.append(f_ex_sql)
                args.extend(f_ex_args)

            where_sql = " AND ".join(clauses)
            total = conn.execute(f"SELECT COUNT(*) FROM rec_feedback WHERE {where_sql}", args).fetchone()[0]
            latest_id_row = conn.execute(
                "SELECT MAX(id) AS latest_id, MAX(COALESCE(updated_at, created_at)) AS latest_upd "
                "FROM rec_feedback WHERE owner = ?",
                (owner,),
            ).fetchone()
            latest_feedback_id = int(latest_id_row["latest_id"]) if (latest_id_row and latest_id_row["latest_id"] is not None) else None
            latest_updated_at = float(latest_id_row["latest_upd"]) if (latest_id_row and latest_id_row["latest_upd"] is not None) else None
            if since_feedback_id is not None:
                order_sql = "ORDER BY id ASC"
            elif since_updated_at is not None:
                order_sql = "ORDER BY COALESCE(updated_at, created_at) ASC, id ASC"
            else:
                order_sql = "ORDER BY created_at DESC, id DESC"
            rows = conn.execute(
                f"SELECT id, created_at, updated_at, action, song_id, artist, style, mood, language, decade, source, "
                f"weight, note, rating, reason_tags, scope, origin, artists_json, styles_json, moods_json, "
                f"sources_json, request_id, impression_id, source_agent, source_channel, event_origin "
                f"FROM rec_feedback WHERE {where_sql} {order_sql} LIMIT ? OFFSET ?",
                [*args, limit, offset],
            ).fetchall()

            page_song_ids = list({str(r["song_id"]) for r in rows if r["song_id"]})
            ent_titles = {}
            if page_song_ids:
                for er in conn.execute(
                    f"SELECT song_id, title, artist FROM song_entities WHERE song_id IN ({','.join('?' for _ in page_song_ids)})",
                    page_song_ids,
                ).fetchall():
                    ent_titles[str(er["song_id"])] = (er["title"], er["artist"])

        items = []
        for r in rows:
            sid = int(r["song_id"]) if (r["song_id"] and str(r["song_id"]).isdigit()) else r["song_id"]
            ev_origin = r["event_origin"] or _infer_event_origin(r["origin"], r["action"])
            artists_out = _json_list(r["artists_json"]) or ([r["artist"]] if r["artist"] else [])
            ent = ent_titles.get(str(r["song_id"])) if r["song_id"] else None
            item = {
                "feedback_id": r["id"],
                "song_id": sid,
                "request_id": r["request_id"],
                "impression_id": r["impression_id"],
                "action": r["action"],
                "rating": r["rating"],
                "weight": float(r["weight"]),
                "scope": r["scope"] or "full",
                "reason_tags": _json_list(r["reason_tags"]),
                "note": r["note"],
                "source_agent": r["source_agent"],
                "source_channel": r["source_channel"] or r["source"],
                "created_at": float(r["created_at"]),
                "updated_at": float(r["updated_at"]) if r["updated_at"] is not None else float(r["created_at"]),
                "origin": r["origin"],
                "event_origin": ev_origin,
                "artists": artists_out,
                "styles": _json_list(r["styles_json"]) or ([r["style"]] if r["style"] else []),
                "moods": _json_list(r["moods_json"]) or ([r["mood"]] if r["mood"] else []),
                "sources": _json_list(r["sources_json"]) or ([r["source"]] if r["source"] else []),
                "language": r["language"],
                "decade": r["decade"],
            }
            if ent:
                if ent[0] and ent[0] != "?":
                    item["title"] = ent[0]
                if not artists_out and ent[1] and ent[1] != "?":
                    item["artists"] = [a.strip() for a in str(ent[1]).split(",") if a.strip()]
            items.append(item)
        has_more = (offset + len(items)) < total
        return {
            "items": items,
            "total": int(total),
            "limit": limit,
            "offset": offset,
            "has_more": has_more,
            "next_offset": (offset + len(items)) if has_more else None,
            "latest_feedback_id": latest_feedback_id,
            "latest_updated_at": latest_updated_at,
        }

    def upsert_song_entities(self, entities, *, now=None):
        """Persist unified song identity & provenance-tagged feature payloads."""
        if not entities:
            return 0
        now = float(time.time() if now is None else now)
        count = 0
        with self.connect(immediate=True) as conn:
            for ent in entities:
                sid = ent.get("id") if ent.get("id") is not None else ent.get("song_id")
                if sid is None:
                    continue
                conn.execute("""
                    INSERT INTO song_entities
                        (song_id, canonical_id, title, artist, album, duration_ms, isrc,
                         aliases_json, version_tag, origin_song_id, features_json,
                         metadata_provenance_json, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT (song_id) DO UPDATE SET
                        canonical_id = excluded.canonical_id,
                        title = COALESCE(NULLIF(NULLIF(excluded.title, '?'), ''), song_entities.title),
                        artist = COALESCE(NULLIF(NULLIF(excluded.artist, '?'), ''), song_entities.artist),
                        album = COALESCE(NULLIF(NULLIF(excluded.album, '?'), ''), song_entities.album),
                        duration_ms = COALESCE(excluded.duration_ms, song_entities.duration_ms),
                        isrc = COALESCE(excluded.isrc, song_entities.isrc),
                        aliases_json = COALESCE(excluded.aliases_json, song_entities.aliases_json),
                        version_tag = COALESCE(excluded.version_tag, song_entities.version_tag),
                        origin_song_id = COALESCE(excluded.origin_song_id, song_entities.origin_song_id),
                        features_json = COALESCE(excluded.features_json, song_entities.features_json),
                        metadata_provenance_json = COALESCE(excluded.metadata_provenance_json, song_entities.metadata_provenance_json),
                        updated_at = excluded.updated_at
                """, (
                    str(sid),
                    ent.get("canonical_id") or f"netease_{sid}",
                    ent.get("title"),
                    ent.get("artist"),
                    ent.get("album"),
                    ent.get("duration_ms"),
                    ent.get("isrc"),
                    json.dumps(ent.get("aliases") or [], ensure_ascii=False) if ent.get("aliases") else None,
                    ent.get("version_tag"),
                    str(ent["origin_song_id"]) if ent.get("origin_song_id") is not None else None,
                    json.dumps(ent.get("features"), ensure_ascii=False) if ent.get("features") is not None else None,
                    json.dumps(ent.get("metadata_provenance"), ensure_ascii=False) if ent.get("metadata_provenance") is not None else None,
                    now,
                ))
                count += 1
            conn.execute("""
                DELETE FROM song_entities WHERE song_id NOT IN (
                    SELECT song_id FROM song_entities ORDER BY updated_at DESC LIMIT ?
                )
            """, (_MAX_SONG_ENTITY_ROWS,))
        return count

    def get_song_entities(self, song_ids):
        clean_ids = [str(sid) for sid in (song_ids or ()) if sid is not None]
        if not clean_ids:
            return {}
        with self.connect(create=False) as conn:
            if conn is None:
                return {}
            placeholders = ",".join("?" for _ in clean_ids)
            rows = conn.execute(
                f"SELECT song_id, canonical_id, title, artist, album, duration_ms, isrc, aliases_json, "
                f"version_tag, origin_song_id, features_json, metadata_provenance_json, updated_at "
                f"FROM song_entities WHERE song_id IN ({placeholders})",
                clean_ids,
            ).fetchall()
        out = {}
        for r in rows:
            sid = int(r["song_id"]) if str(r["song_id"]).isdigit() else r["song_id"]
            out[sid] = {
                "song_id": sid,
                "canonical_id": r["canonical_id"],
                "title": r["title"],
                "artist": r["artist"],
                "album": r["album"],
                "duration_ms": r["duration_ms"],
                "isrc": r["isrc"],
                "aliases": _json_list(r["aliases_json"]),
                "version_tag": r["version_tag"],
                "origin_song_id": int(r["origin_song_id"]) if (r["origin_song_id"] and str(r["origin_song_id"]).isdigit()) else None,
                "features": _json_obj(r["features_json"]),
                "metadata_provenance": _json_obj(r["metadata_provenance_json"]),
                "updated_at": float(r["updated_at"]),
            }
        return out

    def get_entity_versions(self, canonical_ids):
        clean_cids = [str(c) for c in (canonical_ids or ()) if isinstance(c, str) and c]
        if not clean_cids:
            return {}
        with self.connect(create=False) as conn:
            if conn is None:
                return {}
            placeholders = ",".join("?" for _ in clean_cids)
            rows = conn.execute(
                f"SELECT song_id, canonical_id, title, version_tag FROM song_entities "
                f"WHERE canonical_id IN ({placeholders}) ORDER BY updated_at DESC",
                clean_cids,
            ).fetchall()
        grouped = {}
        for r in rows:
            sid = int(r["song_id"]) if str(r["song_id"]).isdigit() else r["song_id"]
            grouped.setdefault(r["canonical_id"], []).append({
                "song_id": sid,
                "title": r["title"],
                "version_tag": r["version_tag"] or "studio",
            })
        return grouped

    def save_listening_sessions(self, owner, sessions, *, now=None):
        if not sessions:
            return 0
        owner = str(owner)
        now = float(time.time() if now is None else now)
        with self.connect(immediate=True) as conn:
            for s in sessions:
                conn.execute("""
                    INSERT INTO listening_sessions
                        (owner, session_id, started_at, ended_at, track_count, measured_count,
                         dominant_styles_json, transition_json, context_label, context_confidence,
                         events_json, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT (owner, session_id) DO UPDATE SET
                        started_at = excluded.started_at,
                        ended_at = excluded.ended_at,
                        track_count = excluded.track_count,
                        measured_count = excluded.measured_count,
                        dominant_styles_json = excluded.dominant_styles_json,
                        transition_json = excluded.transition_json,
                        context_label = excluded.context_label,
                        context_confidence = excluded.context_confidence,
                        events_json = excluded.events_json,
                        updated_at = excluded.updated_at
                """, (
                    owner, s["session_id"], float(s["started_at"]), float(s["ended_at"]),
                    int(s.get("track_count") or 0), int(s.get("measured_count") or 0),
                    json.dumps(s.get("dominant_styles") or [], ensure_ascii=False),
                    json.dumps(s.get("style_transition"), ensure_ascii=False) if s.get("style_transition") else None,
                    s.get("context_label"),
                    float(s.get("context_confidence") or 0.0),
                    json.dumps(s.get("events") or [], ensure_ascii=False),
                    now,
                ))
            conn.execute("""
                DELETE FROM listening_sessions WHERE owner = ? AND session_id NOT IN (
                    SELECT session_id FROM listening_sessions WHERE owner = ? ORDER BY started_at DESC LIMIT ?
                )
            """, (owner, owner, _MAX_SESSION_ROWS))
        return len(sessions)

    def get_listening_sessions(self, owner, *, since=None, until=None, limit=10, offset=0):
        owner = str(owner)
        limit = max(1, min(int(limit), 50))
        offset = max(0, int(offset))
        with self.connect(create=False) as conn:
            if conn is None:
                return {"sessions": [], "total": 0, "limit": limit, "offset": offset, "has_more": False, "next_offset": None}
            clauses, args = ["owner = ?"], [owner]
            if since is not None:
                clauses.append("ended_at >= ?")
                args.append(float(since))
            if until is not None:
                clauses.append("started_at <= ?")
                args.append(float(until))
            where_sql = " AND ".join(clauses)
            total = conn.execute(f"SELECT COUNT(*) FROM listening_sessions WHERE {where_sql}", args).fetchone()[0]
            rows = conn.execute(
                f"SELECT session_id, started_at, ended_at, track_count, measured_count, "
                f"dominant_styles_json, transition_json, context_label, context_confidence, events_json, updated_at "
                f"FROM listening_sessions WHERE {where_sql} ORDER BY started_at DESC LIMIT ? OFFSET ?",
                [*args, limit, offset],
            ).fetchall()
        sessions = [
            {
                "session_id": r["session_id"],
                "started_at": float(r["started_at"]),
                "ended_at": float(r["ended_at"]),
                "duration_seconds": round(max(0.0, float(r["ended_at"]) - float(r["started_at"])), 1),
                "track_count": int(r["track_count"] or 0),
                "measured_count": int(r["measured_count"] or 0),
                "dominant_styles": _json_list(r["dominant_styles_json"]),
                "style_transition": _json_obj(r["transition_json"]),
                "context_label": r["context_label"],
                "context_confidence": float(r["context_confidence"] or 0.0),
                "events": _json_obj(r["events_json"], []),
                "updated_at": float(r["updated_at"]),
            }
            for r in rows
        ]
        has_more = (offset + len(sessions)) < total
        return {
            "sessions": sessions,
            "total": int(total),
            "limit": limit,
            "offset": offset,
            "has_more": has_more,
            "next_offset": (offset + len(sessions)) if has_more else None,
        }

    def get_cached_song_metadata(self, song_ids, *, now=None, hit_ttl=14 * 86400.0, empty_ttl=86400.0):
        """Read unexpired encyclopedia metadata rows from the persistent SQLite L2 cache."""
        clean_ids = [str(sid) for sid in dict.fromkeys(song_ids or ()) if sid is not None]
        if not clean_ids:
            return {}
        now = float(time.time() if now is None else now)
        out = {}
        with self.connect(create=False) as conn:
            if conn is None:
                return {}
            for start in range(0, len(clean_ids), 450):
                chunk = clean_ids[start:start + 450]
                placeholders = ",".join("?" for _ in chunk)
                for r in conn.execute(
                    f"SELECT song_id, styles_json, tags_json, language, bpm, has_wiki, updated_at "
                    f"FROM song_metadata_cache WHERE song_id IN ({placeholders})",
                    chunk,
                ).fetchall():
                    has_wiki = int(r["has_wiki"] or 0)
                    ttl = hit_ttl if has_wiki else empty_ttl
                    if (now - float(r["updated_at"])) >= ttl:
                        continue
                    sid = int(r["song_id"]) if str(r["song_id"]).isdigit() else r["song_id"]
                    if not has_wiki:
                        out[sid] = {}
                        continue
                    info = {}
                    styles = _json_list(r["styles_json"])
                    tags = _json_list(r["tags_json"])
                    if styles:
                        info["styles"] = styles
                    if tags:
                        info["tags"] = tags
                    if r["language"]:
                        info["language"] = r["language"]
                    if type(r["bpm"]) is int and 0 < r["bpm"] <= 400:
                        info["bpm"] = r["bpm"]
                    out[sid] = info
        return out

    def upsert_cached_song_metadata(self, entries, *, now=None):
        """Persist confirmed (HTTP 200) song encyclopedia lookups to SQLite L2 cache."""
        rows = [(str(sid), info or {}) for sid, info in (entries or ()) if sid is not None]
        if not rows:
            return 0
        now = float(time.time() if now is None else now)
        with self.connect(immediate=True) as conn:
            for sid_str, info in rows:
                has_wiki = 1 if info else 0
                styles = info.get("styles")
                tags = info.get("tags")
                conn.execute("""
                    INSERT INTO song_metadata_cache
                        (song_id, styles_json, tags_json, language, bpm, has_wiki, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT (song_id) DO UPDATE SET
                        styles_json = excluded.styles_json,
                        tags_json = excluded.tags_json,
                        language = excluded.language,
                        bpm = excluded.bpm,
                        has_wiki = excluded.has_wiki,
                        updated_at = excluded.updated_at
                """, (
                    sid_str,
                    json.dumps(styles, ensure_ascii=False) if styles else None,
                    json.dumps(tags, ensure_ascii=False) if tags else None,
                    info.get("language"),
                    info.get("bpm") if type(info.get("bpm")) is int else None,
                    has_wiki,
                    now,
                ))
            cnt = conn.execute("SELECT COUNT(*) FROM song_metadata_cache").fetchone()[0]
            if cnt > _MAX_METADATA_CACHE_ROWS:
                conn.execute("""
                    DELETE FROM song_metadata_cache WHERE song_id NOT IN (
                        SELECT song_id FROM song_metadata_cache ORDER BY updated_at DESC LIMIT ?
                    )
                """, (_MAX_METADATA_CACHE_ROWS,))
        return len(rows)

    def record_experiment_arm(self, owner, *, arm_id, arm_type, final_song_ids,
                              request_id=None, batch_id=None, source_agent=None,
                              candidate_pool_ids=(), rejected=(), rationale=None, now=None):
        """Persist a real experimental arm output (v3_raw, v4_raw, llm_reranked, llm_curated)."""
        owner = str(owner)
        now = float(time.time() if now is None else now)
        clean_agent = normalize_agent_name(source_agent)
        with self.connect(immediate=True) as conn:
            conn.execute("""
                INSERT INTO rec_experiment_arms
                    (owner, arm_id, request_id, batch_id, arm_type, source_agent,
                     candidate_pool_ids_json, final_song_ids_json, rejected_json, rationale_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (owner, arm_id) DO UPDATE SET
                    request_id = excluded.request_id,
                    batch_id = excluded.batch_id,
                    arm_type = excluded.arm_type,
                    source_agent = excluded.source_agent,
                    candidate_pool_ids_json = excluded.candidate_pool_ids_json,
                    final_song_ids_json = excluded.final_song_ids_json,
                    rejected_json = excluded.rejected_json,
                    rationale_json = excluded.rationale_json,
                    created_at = excluded.created_at
            """, (
                owner, str(arm_id), request_id, batch_id, str(arm_type), clean_agent,
                json.dumps([int(x) for x in (candidate_pool_ids or ())]),
                json.dumps([int(x) for x in (final_song_ids or ())]),
                json.dumps(list(rejected or ()), ensure_ascii=False),
                json.dumps(rationale or {}, ensure_ascii=False),
                now,
            ))
            conn.execute("""
                DELETE FROM rec_experiment_arms WHERE owner = ? AND arm_id NOT IN (
                    SELECT arm_id FROM rec_experiment_arms WHERE owner = ? ORDER BY created_at DESC LIMIT 500
                )
            """, (owner, owner))

    def list_experiment_arms(self, owner, *, request_id=None, batch_id=None, limit=50):
        owner = str(owner)
        with self.connect(create=False) as conn:
            if conn is None:
                return []
            clauses, args = ["owner = ?"], [owner]
            if request_id:
                clauses.append("request_id = ?")
                args.append(str(request_id))
            if batch_id:
                clauses.append("batch_id = ?")
                args.append(str(batch_id))
            rows = conn.execute(
                f"SELECT arm_id, request_id, batch_id, arm_type, source_agent, "
                f"candidate_pool_ids_json, final_song_ids_json, rejected_json, rationale_json, created_at "
                f"FROM rec_experiment_arms WHERE {' AND '.join(clauses)} ORDER BY created_at DESC LIMIT ?",
                [*args, int(limit)],
            ).fetchall()
        return [
            {
                "arm_id": r["arm_id"],
                "request_id": r["request_id"],
                "batch_id": r["batch_id"],
                "arm_type": r["arm_type"],
                "source_agent": r["source_agent"],
                "candidate_pool_ids": _json_obj(r["candidate_pool_ids_json"], []),
                "final_song_ids": _json_obj(r["final_song_ids_json"], []),
                "rejected": _json_obj(r["rejected_json"], []),
                "rationale": _json_obj(r["rationale_json"], {}),
                "created_at": float(r["created_at"]),
            }
            for r in rows
        ]
