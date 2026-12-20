"""SQLite store: jobs, job events, and key/value config.

One connection, guarded by a lock: the worker thread and the API threads share
this process, and SQLite handles concurrent readers but not concurrent writers.
"""
from __future__ import annotations

import json
import os
import secrets
import sqlite3
import threading
import time
import uuid
from typing import Any, Optional

DEFAULT_CONFIG = {
    # LLM used by the bundled browser extension.
    "llm_provider": "openai",
    "llm_base_url": "https://api.openai.com/v1",
    "llm_model": "gpt-4o-mini",
    "llm_api_key": "",
    "max_tokens": 700,
    # Job limits.
    "max_minutes": 45,
    "start_delay_ms": 1500,
    # Homework review (General tab): same model, its own budget and rules.
    "review_max_tokens": 900,
    "review_min_score": 78,
    "max_revisions": 6,
    # Optional telerouter MCP bridge for the Google Classroom overview.
    "telerouter_url": "",
    "telerouter_token": "",
    # Bearer token for agents hitting /mcp and /agent/*.
    "api_token": "",
    # Hash of the settings last pushed into the extension.
    "applied_hash": "",
}

TERMINAL_STATES = ("succeeded", "failed", "cancelled")


class Store:
    def __init__(self, path: str):
        self.path = path
        self._lock = threading.RLock()
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self._conn = sqlite3.connect(path, check_same_thread=False, timeout=30)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        # Columns added after the first release: an existing db gets them in place.
        for ddl in ("ALTER TABLE homework ADD COLUMN paper INTEGER NOT NULL DEFAULT 0",):
            try:
                self._conn.execute(ddl)
            except sqlite3.OperationalError:
                pass
        self._migrate()
        self._ensure_token()

    # ------------------------------------------------------------------ schema
    def _migrate(self) -> None:
        with self._lock, self._conn:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS jobs (
                    id TEXT PRIMARY KEY,
                    url TEXT NOT NULL,
                    label TEXT NOT NULL DEFAULT '',
                    state TEXT NOT NULL,
                    message TEXT NOT NULL DEFAULT '',
                    progress TEXT NOT NULL DEFAULT '',
                    source TEXT NOT NULL DEFAULT 'ui',
                    screenshot TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    started_at REAL,
                    finished_at REAL
                );
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    job_id TEXT NOT NULL,
                    at REAL NOT NULL,
                    level TEXT NOT NULL DEFAULT 'info',
                    message TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS config (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS homework (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL DEFAULT '',
                    subject TEXT NOT NULL DEFAULT '',
                    course TEXT NOT NULL DEFAULT '',
                    course_id TEXT NOT NULL DEFAULT '',
                    coursework_id TEXT NOT NULL DEFAULT '',
                    page_url TEXT NOT NULL DEFAULT '',
                    due_at TEXT NOT NULL DEFAULT '',
                    instructions TEXT NOT NULL DEFAULT '',
                    submission TEXT NOT NULL DEFAULT '',
                    submission_file TEXT NOT NULL DEFAULT '',
                    submission_pages INTEGER NOT NULL DEFAULT 0,
                    sources TEXT NOT NULL DEFAULT '[]',
                    state TEXT NOT NULL DEFAULT 'submitted',
                    verdict TEXT NOT NULL DEFAULT '',
                    review TEXT NOT NULL DEFAULT '',
                    review_score REAL,
                    user_note TEXT NOT NULL DEFAULT '',
                    draft_at REAL,
                    revision INTEGER NOT NULL DEFAULT 0,
                    paper INTEGER NOT NULL DEFAULT 0,
                    finished_file TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    finished_at REAL
                );
                CREATE TABLE IF NOT EXISTS homework_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    homework_id TEXT NOT NULL,
                    at REAL NOT NULL,
                    level TEXT NOT NULL DEFAULT 'info',
                    message TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS events_job ON events(job_id, id);
                CREATE INDEX IF NOT EXISTS jobs_created ON jobs(created_at DESC);
                CREATE INDEX IF NOT EXISTS homework_created ON homework(created_at DESC);
                CREATE INDEX IF NOT EXISTS homework_events_hw ON homework_events(homework_id, id);
                """
            )
            for key, value in DEFAULT_CONFIG.items():
                self._conn.execute(
                    "INSERT OR IGNORE INTO config(key, value) VALUES (?, ?)",
                    (key, json.dumps(value)),
                )
            columns = {row["name"] for row in self._conn.execute("PRAGMA table_info(homework)")}
            for name, ddl in (
                ("submission_file", "TEXT NOT NULL DEFAULT ''"),
                ("submission_pages", "INTEGER NOT NULL DEFAULT 0"),
                ("user_note", "TEXT NOT NULL DEFAULT ''"),
                ("draft_at", "REAL"),
            ):
                if name not in columns:
                    self._conn.execute(f"ALTER TABLE homework ADD COLUMN {name} {ddl}")

    def _ensure_token(self) -> None:
        if os.environ.get("API_TOKEN"):
            return
        if not self.get("api_token"):
            self.set("api_token", secrets.token_urlsafe(32))

    # ------------------------------------------------------------------ config
    def get(self, key: str, default: Any = None) -> Any:
        with self._lock:
            row = self._conn.execute("SELECT value FROM config WHERE key=?", (key,)).fetchone()
        if row is None:
            return DEFAULT_CONFIG.get(key, default)
        try:
            return json.loads(row["value"])
        except (TypeError, ValueError):
            return row["value"]

    def set(self, key: str, value: Any) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO config(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, json.dumps(value)),
            )

    def config(self) -> dict:
        out = dict(DEFAULT_CONFIG)
        with self._lock:
            rows = self._conn.execute("SELECT key, value FROM config").fetchall()
        for row in rows:
            try:
                out[row["key"]] = json.loads(row["value"])
            except (TypeError, ValueError):
                out[row["key"]] = row["value"]
        return out

    def token(self) -> str:
        return os.environ.get("API_TOKEN") or str(self.get("api_token") or "")

    # -------------------------------------------------------------------- jobs
    def create_job(self, url: str, label: str = "", source: str = "ui") -> dict:
        job_id = uuid.uuid4().hex[:12]
        now = time.time()
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO jobs(id, url, label, state, source, created_at) "
                "VALUES (?, ?, ?, 'queued', ?, ?)",
                (job_id, url, label, source, now),
            )
        return self.job(job_id)

    def job(self, job_id: str) -> Optional[dict]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        return dict(row) if row else None

    def jobs(self, limit: int = 50) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM jobs ORDER BY created_at DESC LIMIT ?", (max(1, limit),)
            ).fetchall()
        return [dict(r) for r in rows]

    def update_job(self, job_id: str, **fields: Any) -> None:
        if not fields:
            return
        allowed = {
            "state", "message", "progress", "started_at", "finished_at", "screenshot", "label",
        }
        patch = {k: v for k, v in fields.items() if k in allowed}
        if not patch:
            return
        cols = ", ".join(f"{k}=?" for k in patch)
        with self._lock, self._conn:
            self._conn.execute(f"UPDATE jobs SET {cols} WHERE id=?", (*patch.values(), job_id))

    def next_queued(self) -> Optional[dict]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM jobs WHERE state='queued' ORDER BY created_at LIMIT 1"
            ).fetchone()
        return dict(row) if row else None

    def requeue_running(self) -> int:
        """Called at boot: a container restart leaves jobs 'running' forever."""
        with self._lock, self._conn:
            cur = self._conn.execute(
                "UPDATE jobs SET state='failed', message='interrupted by a restart', "
                "finished_at=? WHERE state IN ('running','starting')",
                (time.time(),),
            )
            return cur.rowcount or 0

    def cancel(self, job_id: str) -> bool:
        job = self.job(job_id)
        if not job or job["state"] in TERMINAL_STATES:
            return False
        self.update_job(job_id, state="cancelled", finished_at=time.time(), message="cancelled")
        self.event(job_id, "cancelled by request", level="warn")
        return True

    # ------------------------------------------------------------------ events
    def event(self, job_id: str, message: str, level: str = "info") -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO events(job_id, at, level, message) VALUES (?, ?, ?, ?)",
                (job_id, time.time(), level, message),
            )

    def events(self, job_id: str, limit: int = 200) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM events WHERE job_id=? ORDER BY id DESC LIMIT ?",
                (job_id, max(1, limit)),
            ).fetchall()
        return [dict(r) for r in rows][::-1]

    # --------------------------------------------------------------- homework
    """General homework (the General tab): not driven by the browser.

    An agent reads Google Classroom, solves the work and submits it here; the
    app's own model reviews the submission for human-likeness, the agent revises
    until the review passes, the user uploads the finished file and the entry is
    marked finished.
    """

    def create_homework(self, **fields: Any) -> dict:
        homework_id = "hw_" + uuid.uuid4().hex[:12]
        now = time.time()
        allowed = {
            "title", "subject", "course", "course_id", "coursework_id", "page_url",
            "due_at", "instructions", "submission", "sources",
        }
        patch = {k: v for k, v in fields.items() if k in allowed}
        columns = ["id", "created_at", "updated_at", *patch.keys()]
        values = [homework_id, now, now, *patch.values()]
        placeholders = ", ".join("?" for _ in columns)
        with self._lock, self._conn:
            self._conn.execute(
                f"INSERT INTO homework({', '.join(columns)}) VALUES ({placeholders})", values
            )
        created = self.homework(homework_id)
        assert created is not None
        return created

    def homework(self, homework_id: str) -> Optional[dict]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM homework WHERE id=?", (homework_id,)).fetchone()
        return dict(row) if row else None

    def homeworks(self, limit: int = 50, states: Optional[list[str]] = None) -> list[dict]:
        sql = "SELECT * FROM homework"
        params: list[Any] = []
        if states:
            sql += f" WHERE state IN ({', '.join('?' for _ in states)})"
            params.extend(states)
        sql += " ORDER BY created_at DESC LIMIT ?"
        params.append(max(1, limit))
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def update_homework(self, homework_id: str, **fields: Any) -> None:
        if not fields:
            return
        allowed = {
            "title", "subject", "course", "course_id", "coursework_id", "page_url",
            "due_at", "instructions", "submission", "sources", "state", "verdict",
            "review", "review_score", "revision", "finished_file", "finished_at",
            "submission_file", "submission_pages", "user_note", "draft_at", "paper",
        }
        patch = {k: v for k, v in fields.items() if k in allowed}
        if not patch:
            return
        if "submission_file" in patch:
            # Revisions can overwrite the same path with a different PDF.
            patch["draft_at"] = None
        patch["updated_at"] = time.time()
        cols = ", ".join(f"{k}=?" for k in patch)
        with self._lock, self._conn:
            self._conn.execute(f"UPDATE homework SET {cols} WHERE id=?", (*patch.values(), homework_id))

    def confirm_draft(self, homework_id: str, updated_at: float) -> bool:
        """Stamp only the snapshot sent to Classroom, even if a PDF path was reused."""
        now = time.time()
        with self._lock, self._conn:
            result = self._conn.execute(
                "UPDATE homework SET draft_at=?, updated_at=? WHERE id=? AND updated_at=?",
                (now, now, homework_id, updated_at),
            )
            return result.rowcount == 1

    def homework_event(self, homework_id: str, message: str, level: str = "info") -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO homework_events(homework_id, at, level, message) VALUES (?, ?, ?, ?)",
                (homework_id, time.time(), level, message),
            )

    def homework_events(self, homework_id: str, limit: int = 200) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM homework_events WHERE homework_id=? ORDER BY id DESC LIMIT ?",
                (homework_id, max(1, limit)),
            ).fetchall()
        return [dict(r) for r in rows][::-1]

    def homework_counts(self) -> dict[str, int]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT state, COUNT(*) AS n FROM homework GROUP BY state"
            ).fetchall()
        return {row["state"]: row["n"] for row in rows}
