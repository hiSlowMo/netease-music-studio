"""Local SQLite storage for account-specific listening events and automation."""

import os
import sqlite3
import threading
from contextlib import closing, contextmanager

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
"""


class MusicState:
    """Own the state file without storing NetEase credentials."""

    def __init__(self, path):
        self.path = os.path.abspath(os.path.expanduser(path))
        self.initialized = False
        self.lock = threading.Lock()

    def _prepare(self):
        with self.lock:
            if self.initialized and os.path.isfile(self.path):
                return
            os.makedirs(os.path.dirname(self.path), mode=0o700, exist_ok=True)
            try:
                descriptor = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                pass
            else:
                os.close(descriptor)
            with closing(sqlite3.connect(self.path, timeout=5)) as conn:
                conn.executescript(_STATE_SCHEMA)
            self.initialized = True

    @contextmanager
    def connect(self, *, create=True):
        if not create and not os.path.isfile(self.path):
            yield None
            return
        self._prepare()
        with closing(sqlite3.connect(self.path, timeout=5)) as conn, conn:
            conn.row_factory = sqlite3.Row
            yield conn

    def record_play(self, owner, event_id, song_id, started_at, seconds):
        with self.connect() as conn:
            conn.execute("""
                INSERT INTO listening (owner, event_id, song_id, started_at, seconds)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT (owner, event_id) DO UPDATE SET seconds = max(seconds, excluded.seconds)
            """, (str(owner), event_id, str(song_id), started_at, seconds))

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
                SELECT DISTINCT song_id FROM listening
                WHERE owner = ? AND seconds > 0
                ORDER BY song_id LIMIT ?
            """, (str(owner), limit + 1)).fetchall()
        return [int(row[0]) for row in rows[:limit]], len(rows) > limit
