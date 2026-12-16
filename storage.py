"""SQLite persistence: deduplication, delivery status, and bot metadata."""

from __future__ import annotations

import logging
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path

from fetcher import Post

logger = logging.getLogger(__name__)

PENDING = "pending"  # matched the filters, waiting to be delivered to Telegram
SENT = "sent"  # delivered
SKIPPED = "skipped"  # stored for deduplication only (keyword mismatch or first-run baseline)

TABLES_SQL = """
CREATE TABLE IF NOT EXISTS posts (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    post_uid      TEXT    NOT NULL UNIQUE,
    feed          TEXT    NOT NULL DEFAULT '',
    title         TEXT    NOT NULL DEFAULT '',
    link          TEXT    NOT NULL DEFAULT '',
    excerpt       TEXT    NOT NULL DEFAULT '',
    published_at  TEXT,
    first_seen_at TEXT    NOT NULL DEFAULT '',
    keyword_match INTEGER NOT NULL DEFAULT 1,
    status        TEXT    NOT NULL DEFAULT 'pending'
);
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

# Created only after migration, because they reference columns an old database may lack.
INDEXES_SQL = """
CREATE INDEX IF NOT EXISTS idx_posts_feed   ON posts(feed);
CREATE INDEX IF NOT EXISTS idx_posts_status ON posts(status);
"""

# Columns added to older databases that lack them: name -> column definition.
_MIGRATION_COLUMNS: dict[str, str] = {
    "feed": "TEXT NOT NULL DEFAULT ''",
    "title": "TEXT NOT NULL DEFAULT ''",
    "link": "TEXT NOT NULL DEFAULT ''",
    "excerpt": "TEXT NOT NULL DEFAULT ''",
    "published_at": "TEXT",
    "first_seen_at": "TEXT NOT NULL DEFAULT ''",
    "keyword_match": "INTEGER NOT NULL DEFAULT 1",
    "status": "TEXT NOT NULL DEFAULT 'sent'",  # rows from an old schema were already handled
}

_SORT_KEY = "COALESCE(published_at, first_seen_at)"


def _utc_iso(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat(timespec="seconds")


def _row_to_post(row: sqlite3.Row) -> Post:
    published: datetime | None = None
    if row["published_at"]:
        try:
            published = datetime.fromisoformat(row["published_at"])
        except ValueError:
            logger.warning("Bad timestamp in database for post %s", row["post_uid"])
    return Post(
        uid=row["post_uid"],
        feed=row["feed"],
        title=row["title"],
        link=row["link"],
        excerpt=row["excerpt"],
        published=published,
    )


class Storage:
    """Thread-safe wrapper around a single SQLite connection."""

    def __init__(self, db_path: Path | str) -> None:
        self._lock = threading.RLock()
        path = Path(db_path)
        if path.parent and not path.parent.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._migrate()
            self._conn.executescript(TABLES_SQL)
            self._upgrade_columns()
            self._conn.executescript(INDEXES_SQL)
            self._conn.commit()
        logger.info("Database ready at %s", path)

    # ------------------------------------------------------------------ schema upgrades

    def _columns(self, table: str) -> set[str]:
        return {str(row["name"]) for row in self._conn.execute(f"PRAGMA table_info({table})")}

    def _migrate(self) -> None:
        """Handle a ``posts`` table created by an older version of the bot.

        If it has no ``post_uid`` column, its rows cannot be mapped to the current identity
        scheme, so it is kept under a ``posts_legacy_<timestamp>`` name (nothing is deleted)
        and a fresh table is created. Existing feeds then start with a silent baseline, so no
        old announcement is re-sent.
        """
        columns = self._columns("posts")
        if columns and "post_uid" not in columns:
            legacy = f"posts_legacy_{datetime.now(timezone.utc):%Y%m%d%H%M%S}"
            logger.warning(
                "Old database schema detected (columns: %s). Renaming table 'posts' to '%s' "
                "and starting a fresh one.",
                ", ".join(sorted(columns)),
                legacy,
            )
            self._conn.execute(f"ALTER TABLE posts RENAME TO {legacy}")
            # Indexes follow a renamed table under their old names and would block new ones.
            self._conn.execute("DROP INDEX IF EXISTS idx_posts_feed")
            self._conn.execute("DROP INDEX IF EXISTS idx_posts_status")
            self._conn.commit()

    def _upgrade_columns(self) -> None:
        """Add any column missing from an older but compatible ``posts`` table."""
        existing = self._columns("posts")
        for name, definition in _MIGRATION_COLUMNS.items():
            if name not in existing:
                logger.info("Migrating database: adding column posts.%s", name)
                self._conn.execute(f"ALTER TABLE posts ADD COLUMN {name} {definition}")

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except sqlite3.Error:
                logger.exception("Error while closing the database")

    # ------------------------------------------------------------------ posts

    def has_post(self, uid: str) -> bool:
        with self._lock:
            row = self._conn.execute("SELECT 1 FROM posts WHERE post_uid = ?", (uid,)).fetchone()
        return row is not None

    def count_for_feed(self, feed: str) -> int:
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*) FROM posts WHERE feed = ?", (feed,)).fetchone()
        return int(row[0])

    def add_post(self, post: Post, *, keyword_match: bool, status: str) -> bool:
        """Insert a post. Returns False if it was already stored (duplicate)."""
        with self._lock:
            cursor = self._conn.execute(
                """
                INSERT OR IGNORE INTO posts
                    (post_uid, feed, title, link, excerpt, published_at,
                     first_seen_at, keyword_match, status)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    post.uid,
                    post.feed,
                    post.title,
                    post.link,
                    post.excerpt,
                    _utc_iso(post.published) if post.published else None,
                    _utc_iso(datetime.now(timezone.utc)),
                    1 if keyword_match else 0,
                    status,
                ),
            )
            self._conn.commit()
            return cursor.rowcount == 1

    def set_status(self, uid: str, status: str) -> None:
        with self._lock:
            self._conn.execute("UPDATE posts SET status = ? WHERE post_uid = ?", (status, uid))
            self._conn.commit()

    def pending(self, limit: int) -> list[Post]:
        """Posts waiting for delivery, oldest first."""
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM posts WHERE status = ? ORDER BY {_SORT_KEY} ASC, id ASC LIMIT ?",
                (PENDING, limit),
            ).fetchall()
        return [_row_to_post(r) for r in rows]

    def latest(self, limit: int, *, matched_only: bool = True) -> list[Post]:
        """Most recent tracked posts, newest first."""
        where = "WHERE keyword_match = 1" if matched_only else ""
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM posts {where} ORDER BY {_SORT_KEY} DESC, id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [_row_to_post(r) for r in rows]

    def stats(self) -> dict[str, int]:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT COUNT(*)                          AS total,
                       COALESCE(SUM(status = 'sent'), 0)    AS sent,
                       COALESCE(SUM(status = 'pending'), 0) AS pending,
                       COALESCE(SUM(keyword_match), 0)      AS matched
                FROM posts
                """
            ).fetchone()
        return {key: int(row[key]) for key in row.keys()}

    # ------------------------------------------------------------------ meta

    def set_meta(self, key: str, value: str) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO meta (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )
            self._conn.commit()

    def get_meta(self, key: str) -> str | None:
        with self._lock:
            row = self._conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return str(row["value"]) if row else None