"""SQLite-backed storage: post deduplication, history, and bot state."""

from __future__ import annotations

import logging
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path

from fetcher import Post

logger = logging.getLogger(__name__)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS posts (
    post_id    TEXT PRIMARY KEY,
    feed_url   TEXT NOT NULL,
    link       TEXT NOT NULL,
    title      TEXT NOT NULL,
    excerpt    TEXT NOT NULL DEFAULT '',
    published  TEXT,
    matched    INTEGER NOT NULL DEFAULT 0,
    first_seen TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


class Storage:
    """Thread-safe SQLite wrapper used for dedup and status queries."""

    def __init__(self, db_path: str | Path = "bot_state.db") -> None:
        self._path = str(db_path)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(
            self._path, check_same_thread=False, timeout=30
        )
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.executescript(_SCHEMA)
            self._conn.commit()
        logger.info("Storage initialised at %s", self._path)

    # -- state ---------------------------------------------------------------

    def set_last_poll(self, when: datetime | None = None) -> None:
        """Record the last time a poll ran (successfully or not)."""
        stamp = (when or datetime.now(timezone.utc)).isoformat()
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES ('last_poll', ?)",
                (stamp,),
            )
            self._conn.commit()

    def get_last_poll(self) -> str | None:
        """Return the ISO timestamp of the last poll, or None."""
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM meta WHERE key = 'last_poll'"
            ).fetchone()
        return str(row["value"]) if row else None

    # -- posts ---------------------------------------------------------------

    def add_post(self, post: Post, feed_url: str, matched: bool) -> bool:
        """Insert a post if unseen. Returns True only if newly inserted."""
        with self._lock:
            cursor = self._conn.execute(
                """
                INSERT OR IGNORE INTO posts
                    (post_id, feed_url, link, title, excerpt,
                     published, matched, first_seen)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    post.post_id,
                    feed_url,
                    post.link,
                    post.title,
                    post.excerpt,
                    post.published.isoformat() if post.published else None,
                    int(matched),
                    datetime.now(timezone.utc).isoformat(),
                ),
            )
            self._conn.commit()
            inserted: bool = cursor.rowcount > 0
        if inserted:
            logger.debug("New post stored: %s", post.post_id)
        return inserted

    def total_posts(self) -> int:
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*) AS n FROM posts").fetchone()
        return int(row["n"])

    def latest(self, limit: int = 5) -> list[sqlite3.Row]:
        """Return the most recently tracked posts (all feeds, matched or not)."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT post_id, link, title, excerpt, published,
                       matched, first_seen, feed_url
                FROM posts
                ORDER BY first_seen DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return list(rows)

    def close(self) -> None:
        with self._lock:
            self._conn.close()