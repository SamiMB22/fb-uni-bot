"""Feed fetching and normalization.

The bot consumes standard RSS/Atom feeds, so the data source is a simple
swappable layer: point FEED_URLS at any department portal feed, or at an
RSS/Atom bridge URL for a Facebook page (see README.md for why the official
Facebook Graph API cannot be used directly for third-party pages).
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any

import feedparser
import httpx

logger = logging.getLogger(__name__)

_REQUEST_HEADERS = {
    "User-Agent": "UniversityAnnouncementsBot/1.0 (+https://example.edu)",
}
FEED_TIMEOUT_SECONDS: float = 20.0
EXCERPT_MAX_CHARS: int = 280


@dataclass(frozen=True)
class Post:
    """A normalized announcement regardless of the source feed format."""

    post_id: str
    title: str
    link: str
    excerpt: str
    published: datetime | None


_TAG_RE = re.compile(r"<[^>]+>")
_WHITESPACE_RE = re.compile(r"\s+")


def _strip_html(raw: str) -> str:
    text = _TAG_RE.sub(" ", raw or "")
    return _WHITESPACE_RE.sub(" ", text).strip()


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def _parse_date(entry: Any) -> datetime | None:
    """Best-effort date extraction from a feedparser entry."""
    for attr in ("published_parsed", "updated_parsed", "created_parsed"):
        parsed = getattr(entry, attr, None)
        if parsed:
            try:
                return datetime(*parsed[:6], tzinfo=timezone.utc)
            except (TypeError, ValueError):
                continue
    raw = entry.get("published") or entry.get("updated")
    if raw:
        try:
            return parsedate_to_datetime(str(raw))
        except (TypeError, ValueError):
            return None
    return None


def fetch_posts(feed_url: str) -> list[Post]:
    """Fetch and normalize posts from one RSS/Atom feed.

    Raises:
        httpx.HTTPError: on network/HTTP failure.
        ValueError: if the payload cannot be parsed as a feed.
    """
    with httpx.Client(
        timeout=FEED_TIMEOUT_SECONDS, follow_redirects=True
    ) as client:
        response = client.get(feed_url, headers=_REQUEST_HEADERS)
        response.raise_for_status()

    feed = feedparser.parse(response.content)
    if feed.bozo and not getattr(feed, "entries", None):
        exc = feed.get("bozo_exception")
        raise ValueError(f"Could not parse feed {feed_url!r}: {exc!r}")

    posts: list[Post] = []
    for entry in feed.get("entries", []):
        link = str(entry.get("link", feed_url)).strip() or feed_url
        post_id = str(entry.get("id") or link).strip()
        title = _strip_html(str(entry.get("title", "Untitled"))) or "Untitled"
        summary = str(
            entry.get("summary") or entry.get("description") or ""
        )
        excerpt = _truncate(_strip_html(summary), EXCERPT_MAX_CHARS)
        posts.append(
            Post(
                post_id=post_id,
                title=title,
                link=link,
                excerpt=excerpt,
                published=_parse_date(entry),
            )
        )

    logger.info("Fetched %d posts from %s", len(posts), feed_url)
    return posts