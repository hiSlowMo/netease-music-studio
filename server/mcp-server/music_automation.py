"""Durable schedule claims and calendar recurrence for music workflows."""

import json
import logging
import sqlite3
import threading
import time
import uuid
from calendar import monthrange
from datetime import datetime, timezone

CADENCES = ("daily", "weekly", "monthly")
WORKFLOWS = ("discover", "organize_likes", "listening_report")
_LEASE_SECONDS = 900


def _timestamp(value):
    return datetime.fromtimestamp(value, timezone.utc).isoformat() if value is not None else None


def next_occurrence(anchor, cadence, now):
    """Return the next scheduled instant strictly after now, preserving the original anchor."""
    first = datetime.fromisoformat(anchor)
    first_ts = first.timestamp()
    if first_ts > now:
        return first_ts
    if cadence in ("daily", "weekly"):
        step = 86400 if cadence == "daily" else 7 * 86400
        return first_ts + ((now - first_ts) // step + 1) * step
    dt = datetime.fromtimestamp(now, first.tzinfo)
    month_index = dt.year * 12 + dt.month - 1
    for index in (month_index, month_index + 1):
        year, month = divmod(index, 12)
        month += 1
        day = min(first.day, monthrange(year, month)[1])
        candidate = first.replace(year=year, month=month, day=day).timestamp()
        if candidate > now:
            return candidate


def schedule_view(row, *, include_result=False, now=None):
    instant = time.time() if now is None else now
    status = row["last_status"]
    if status == "running" and (row["lease_until"] is None or row["lease_until"] <= instant):
        status = "interrupted"
    result = {
        "schedule_id": row["id"], "workflow": row["workflow"], "options": json.loads(row["options"]),
        "playlist_id": int(row["playlist_id"]) if row["playlist_id"] else None, "cadence": row["cadence"],
        "enabled": bool(row["enabled"]), "next_run": _timestamp(row["next_run"]),
        "last_run": _timestamp(row["last_run"]), "last_status": status,
    }
    if include_result:
        result["last_result"] = json.loads(row["last_result"]) if row["last_result"] else None
    return result


class MusicScheduler:
    """Serialize manual and background claims, storing one result per schedule."""

    def __init__(self, store, identity_for, run_workflow):
        self.store = store
        self.identity_for = identity_for
        self.run_workflow = run_workflow
        self.closed = threading.Event()
        self.thread = None
        self.logger = logging.getLogger("mcp-netease.automation")

    def create(self, owner, workflow, options, playlist_id, cadence, anchor, first_run):
        schedule_id = uuid.uuid4().hex
        with self.store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            count = conn.execute("SELECT count(*) FROM schedules WHERE owner = ?", (str(owner),)).fetchone()[0]
            if count >= 50:
                return {"error": "A NetEase account can have up to 50 music schedules."}
            conn.execute("""
                INSERT INTO schedules (id, owner, workflow, options, playlist_id, cadence, anchor, next_run)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, (schedule_id, str(owner), workflow, json.dumps(options, ensure_ascii=False),
                  str(playlist_id) if playlist_id is not None else None, cadence, anchor, first_run))
            row = conn.execute("SELECT * FROM schedules WHERE id = ?", (schedule_id,)).fetchone()
        return schedule_view(row)

    def list(self, owner):
        with self.store.connect(create=False) as conn:
            if conn is None:
                return []
            rows = conn.execute("SELECT * FROM schedules WHERE owner = ? ORDER BY next_run, id",
                                (str(owner),)).fetchall()
        return [schedule_view(row) for row in rows]

    def get(self, owner, schedule_id):
        with self.store.connect(create=False) as conn:
            row = None if conn is None else conn.execute(
                "SELECT * FROM schedules WHERE id = ? AND owner = ?", (schedule_id, str(owner)),
            ).fetchone()
        if row is None:
            return {"error": "Music schedule not found."}
        return schedule_view(row, include_result=True)

    def set_enabled(self, owner, schedule_id, action):
        with self.store.connect(create=False) as conn:
            if conn is None:
                return {"error": "Music schedule not found."}
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM schedules WHERE id = ? AND owner = ?",
                               (schedule_id, str(owner))).fetchone()
            if row is None:
                return {"error": "Music schedule not found."}
            now = time.time()
            if action == "remove":
                if row["last_status"] == "running" and row["lease_until"] is not None and row["lease_until"] > now:
                    return {"error": "This music schedule is running."}
                conn.execute("DELETE FROM schedules WHERE id = ?", (schedule_id,))
                return {"schedule_id": schedule_id, "status": "removed"}
            if action == "pause":
                conn.execute("UPDATE schedules SET enabled = 0 WHERE id = ?", (schedule_id,))
            elif not row["enabled"]:
                next_run = next_occurrence(row["anchor"], row["cadence"], now)
                conn.execute("UPDATE schedules SET enabled = 1, next_run = ? WHERE id = ?",
                             (next_run, schedule_id))
            row = conn.execute("SELECT * FROM schedules WHERE id = ?", (schedule_id,)).fetchone()
        return schedule_view(row)

    def _claim(self, owner, now, schedule_id=None):
        with self.store.connect(create=False) as conn:
            if conn is None:
                return None
            conn.execute("BEGIN IMMEDIATE")
            if schedule_id:
                row = conn.execute("SELECT * FROM schedules WHERE id = ? AND owner = ?",
                                   (schedule_id, str(owner))).fetchone()
                if row is None:
                    return {"error": "Music schedule not found."}
                if not row["enabled"]:
                    return {"error": "Music schedule is paused."}
                if row["last_status"] == "running" and row["lease_until"] is not None and row["lease_until"] > now:
                    return {"error": "This music schedule is already running."}
            else:
                row = conn.execute("""
                    SELECT * FROM schedules
                    WHERE owner = ? AND enabled = 1 AND next_run <= ?
                        AND (lease_until IS NULL OR lease_until <= ?)
                    ORDER BY next_run, id LIMIT 1
                """, (str(owner), now, now)).fetchone()
                if row is None:
                    return None
            next_run = row["next_run"]
            if next_run <= now:
                next_run = next_occurrence(row["anchor"], row["cadence"], now)
            run_id = uuid.uuid4().hex
            conn.execute("""
                UPDATE schedules SET next_run = ?, last_run = ?, last_status = 'running',
                    last_result = NULL, run_id = ?, lease_until = ? WHERE id = ?
            """, (next_run, now, run_id, now + _LEASE_SECONDS, row["id"]))
        return dict(row, run_id=run_id)

    def can_write(self, schedule_id, run_id):
        with self.store.connect(create=False) as conn:
            if conn is None:
                return False
            row = conn.execute("SELECT enabled, run_id, lease_until FROM schedules WHERE id = ?",
                               (schedule_id,)).fetchone()
            return bool(
                row and row["enabled"] and row["run_id"] == run_id
                and row["lease_until"] is not None and row["lease_until"] > time.time()
            )

    def run(self, identity, schedule_id=None):
        owner = identity[0]
        selected = self._claim(owner, time.time(), schedule_id)
        if selected is None:
            return {"error": "Music schedule not found."} if schedule_id else None
        if "error" in selected:
            return selected
        try:
            result = self.run_workflow(self, selected, identity)
        except Exception as error:
            self.logger.warning("Scheduled workflow failed (%s)", type(error).__name__)
            result = {"error": "Scheduled workflow failed."}
        status = "failed" if "error" in result else "succeeded"
        with self.store.connect() as conn:
            updated = conn.execute("""
                UPDATE schedules SET last_status = ?, last_result = ?, run_id = NULL, lease_until = NULL
                WHERE id = ? AND run_id = ?
            """, (status, json.dumps(result, ensure_ascii=False), selected["id"], selected["run_id"]))
            if updated.rowcount != 1:
                return {"error": "The schedule claim expired before completion could be recorded."}
            row = conn.execute("SELECT * FROM schedules WHERE id = ?", (selected["id"],)).fetchone()
        return schedule_view(row, include_result=True)

    def tick(self):
        if self.closed.is_set():
            return None
        now = time.time()
        with self.store.connect(create=False) as conn:
            if conn is None or conn.execute("""
                SELECT 1 FROM schedules WHERE enabled = 1 AND next_run <= ?
                    AND (lease_until IS NULL OR lease_until <= ?) LIMIT 1
            """, (now, now)).fetchone() is None:
                return None
        identity = self.identity_for()
        return self.run(identity) if identity else None

    def start(self):
        def loop():
            while not self.closed.is_set():
                try:
                    completed = self.tick()
                except Exception as error:
                    self.logger.warning("Could not process music schedule (%s)", type(error).__name__)
                    completed = None
                self.closed.wait(1 if completed else 15)
        self.thread = threading.Thread(target=loop, name="netease-automation", daemon=True)
        self.thread.start()

    def close(self):
        self.closed.set()
        if self.thread:
            self.thread.join(timeout=2)
