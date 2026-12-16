"""Data-source layer: fetches posts from feeds and normalises them into ``Post`` objects.

To add a new data source, implement the ``Source`` protocol (a ``label`` attribute and an
async ``fetch`` method returning ``list[Post]``) and register it in ``build_sources``.
"""

from __future__ import annotations

import asyncio
import hashlib
import html
import logging
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timezone
from html.parser import HTMLParser
from typing import Any, Iterable, Protocol, Sequence
from urllib.parse import urlparse

import feedparser
import httpx

logger = logging.getLogger(__name__)

EXCERPT_MAX_CHARS = 500
TITLE_FROM_BODY_CHARS = 80
GRAPH_API_VERSION = "v21.0"
GRAPH_POST_LIMIT = 20
USER_AGENT = "UniAnnouncementsBot/1.0"
_BLOCK_TAGS = {"p", "br", "div", "li", "tr", "ul", "ol", "h1", "h2", "h3", "h4", "h5", "h6"}


class FetchError(Exception):
    """A source could not be fetched or parsed. The message is safe to log (no secrets)."""


@dataclass(frozen=True)
class Post:
    """A single announcement, independent of where it came from."""

    uid: str
    feed: str
    title: str
    link: str
    excerpt: str
    published: datetime | None
    # Full searchable text; used for keyword matching only and never persisted.
    search_text: str = field(default="", compare=False, repr=False)


class Source(Protocol):
    """Interface every data source must implement."""

    feed: str  # Stable identifier stored in the database.
    label: str  # Short, secret-free name for logs and error messages.

    async def fetch(self, client: httpx.AsyncClient) -> list[Post]: ...


@dataclass
class FetchReport:
    posts: list[Post]
    sources_ok: int
    errors: list[str]


# --------------------------------------------------------------------------- text helpers


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _BLOCK_TAGS:
            self._parts.append(" ")

    def handle_endtag(self, tag: str) -> None:
        if tag in _BLOCK_TAGS:
            self._parts.append(" ")

    def handle_data(self, data: str) -> None:
        self._parts.append(data)

    def text(self) -> str:
        return "".join(self._parts)


def collapse_whitespace(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def html_to_text(raw: str | None) -> str:
    """Convert an HTML fragment to plain text with collapsed whitespace."""
    if not raw:
        return ""
    parser = _TextExtractor()
    try:
        parser.feed(raw)
        parser.close()
        text = parser.text()
    except Exception:  # noqa: BLE001 - malformed markup must never crash a poll
        text = html.unescape(re.sub(r"<[^>]+>", " ", raw))
    return collapse_whitespace(text)


def normalize_text(text: str) -> str:
    """Normalise text for case/accents-insensitive matching (French, Arabic, English).

    * NFKD + removal of combining marks: strips French accents and Arabic diacritics
      (tashkeel) and folds alef variants (أ إ آ -> ا).
    * Removes the Arabic tatweel (kashida) and applies ``casefold``.
    """
    decomposed = unicodedata.normalize("NFKD", text)
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return stripped.replace("\u0640", "").casefold()


def prepare_keywords(keywords: Iterable[str]) -> tuple[str, ...]:
    """Normalise configured keywords once so matching is cheap."""
    prepared = (normalize_text(k).strip() for k in keywords)
    return tuple(k for k in prepared if k)


def matches_keywords(text: str, normalized_keywords: Sequence[str]) -> bool:
    """Return True if any keyword occurs in ``text``. No keywords means match everything."""
    if not normalized_keywords:
        return True
    haystack = normalize_text(text)
    return any(keyword in haystack for keyword in normalized_keywords)


def _shorten(text: str, limit: int = EXCERPT_MAX_CHARS) -> str:
    if len(text) <= limit:
        return text
    cut = text[: limit - 1]
    if " " in cut[limit // 2 :]:
        cut = cut.rsplit(" ", 1)[0]
    return cut.rstrip() + "\u2026"


def _split_title(body: str) -> tuple[str, str]:
    """Derive (title, excerpt) from a body when the source provides no title."""
    body = collapse_whitespace(body)
    if not body:
        return "(untitled post)", ""
    if len(body) <= TITLE_FROM_BODY_CHARS:
        return body, ""
    cut = body[:TITLE_FROM_BODY_CHARS]
    if " " in cut:
        cut = cut.rsplit(" ", 1)[0]
    return cut.rstrip() + "\u2026", body[len(cut) :].strip()


def label_for(url: str) -> str:
    """A short label (host + truncated path) that never includes query strings or tokens."""
    parsed = urlparse(url)
    path = parsed.path if len(parsed.path) <= 40 else parsed.path[:37] + "..."
    return f"{parsed.netloc}{path}" or url[:40]


# --------------------------------------------------------------------------- HTTP helper


async def _get_with_retries(
    client: httpx.AsyncClient,
    url: str,
    *,
    params: dict[str, Any] | None = None,
    retries: int = 2,
) -> httpx.Response:
    """GET with exponential backoff on transient errors.

    Errors are re-raised as ``FetchError`` without the URL so query-string tokens never leak.
    """
    for attempt in range(retries + 1):
        try:
            response = await client.get(url, params=params)
            response.raise_for_status()
            return response
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            transient = status >= 500 or status == 429
            if not transient or attempt == retries:
                raise FetchError(f"HTTP {status}") from None
        except httpx.RequestError as exc:
            if attempt == retries:
                raise FetchError(f"network error ({type(exc).__name__})") from None
        await asyncio.sleep(2**attempt)
    raise FetchError("exhausted retries")  # pragma: no cover - loop always returns or raises


# --------------------------------------------------------------------------- RSS / Atom


def _entry_datetime(entry: Any) -> datetime | None:
    for key in ("published_parsed", "updated_parsed", "created_parsed"):
        value = entry.get(key)
        if value:
            try:
                return datetime(*value[:6], tzinfo=timezone.utc)
            except (TypeError, ValueError):
                continue
    return None


def _post_from_entry(entry: Any, feed: str) -> Post:
    link = (entry.get("link") or "").strip()

    raw_body = entry.get("summary") or ""
    content = entry.get("content")
    if content:
        try:
            candidate = content[0].get("value") or ""
        except (AttributeError, IndexError, TypeError):
            candidate = ""
        if len(candidate) > len(raw_body):
            raw_body = candidate
    body = html_to_text(raw_body)

    title = html_to_text(entry.get("title") or "")
    if title:
        excerpt = "" if body == title else _shorten(body)
    else:
        title, rest = _split_title(body)
        excerpt = _shorten(rest)

    published = _entry_datetime(entry)
    identifier = (entry.get("id") or link or "").strip()
    if not identifier:
        identifier = hashlib.sha1(f"{title}|{published}".encode("utf-8")).hexdigest()

    return Post(
        uid=identifier,
        feed=feed,
        title=title,
        link=link or feed,
        excerpt=excerpt,
        published=published,
        search_text=f"{title} {body}",
    )


class RssSource:
    """Any RSS/Atom feed: official site feeds, Moodle, RSSHub, RSS-Bridge, commercial bridges."""

    def __init__(self, url: str) -> None:
        self.url = url
        self.feed = url
        self.label = label_for(url)

    async def fetch(self, client: httpx.AsyncClient) -> list[Post]:
        host = urlparse(self.url).netloc.lower()
        if host == "facebook.com" or host.endswith((".facebook.com", ".fb.com")) or host == "fb.com":
            raise FetchError(
                "this is a Facebook web page, not a feed; use a feed bridge or graph:<PAGE_ID> (see README)"
            )
        response = await _get_with_retries(client, self.url)
        parsed = await asyncio.to_thread(feedparser.parse, response.content)
        if not parsed.entries:
            # No detected feed format (parsed.version is empty) means HTML/login wall/garbage.
            if parsed.bozo or not parsed.get("version"):
                raise FetchError("response is not a valid RSS/Atom feed")
            return []
        return [_post_from_entry(entry, self.feed) for entry in parsed.entries]


# --------------------------------------------------------------------------- Facebook Graph API


class GraphApiSource:
    """Facebook Graph API ``/{page-id}/posts``.

    Only works for pages you manage (page access token) or if your Meta app has been approved
    for "Page Public Content Access". See README.md for the details.
    """

    def __init__(self, page_id: str, access_token: str) -> None:
        self.page_id = page_id
        self._token = access_token
        self.feed = f"graph:{page_id}"
        self.label = f"facebook-graph:{page_id}"

    async def fetch(self, client: httpx.AsyncClient) -> list[Post]:
        url = f"https://graph.facebook.com/{GRAPH_API_VERSION}/{self.page_id}/posts"
        params = {
            "fields": "id,message,created_time,permalink_url",
            "limit": str(GRAPH_POST_LIMIT),
            "access_token": self._token,
        }
        response = await _get_with_retries(client, url, params=params)
        try:
            payload = response.json()
        except ValueError:
            raise FetchError("Graph API returned invalid JSON") from None
        items = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(items, list):
            raise FetchError("unexpected Graph API response shape")

        posts: list[Post] = []
        for item in items:
            if not isinstance(item, dict) or not item.get("id"):
                continue
            message = collapse_whitespace(str(item.get("message") or ""))
            title, rest = _split_title(message) if message else ("(post without text)", "")
            published: datetime | None = None
            created = item.get("created_time")
            if isinstance(created, str):
                try:
                    published = datetime.strptime(created, "%Y-%m-%dT%H:%M:%S%z").astimezone(timezone.utc)
                except ValueError:
                    published = None
            link = str(item.get("permalink_url") or f"https://www.facebook.com/{item['id']}")
            posts.append(
                Post(
                    uid=f"fb:{item['id']}",
                    feed=self.feed,
                    title=title,
                    link=link,
                    excerpt=_shorten(rest),
                    published=published,
                    search_text=message,
                )
            )
        return posts


# --------------------------------------------------------------------------- orchestration


def build_sources(feed_urls: Iterable[str], graph_token: str | None = None) -> list[Source]:
    """Create one ``Source`` per configured ``FEED_URLS`` entry."""
    sources: list[Source] = []
    for entry in feed_urls:
        if entry.lower().startswith("graph:"):
            page_id = entry.split(":", 1)[1].strip()
            if not page_id or not graph_token:
                logger.warning("Skipping %r: needs a page id and FACEBOOK_ACCESS_TOKEN.", entry)
                continue
            sources.append(GraphApiSource(page_id, graph_token))
        else:
            sources.append(RssSource(entry))
    return sources


async def fetch_all(sources: Sequence[Source], *, timeout: float) -> FetchReport:
    """Fetch every source concurrently; one failing source never affects the others."""
    if not sources:
        return FetchReport(posts=[], sources_ok=0, errors=[])

    async with httpx.AsyncClient(
        timeout=timeout,
        follow_redirects=True,
        headers={"User-Agent": USER_AGENT, "Accept": "application/rss+xml, application/atom+xml, */*"},
    ) as client:
        results = await asyncio.gather(*(s.fetch(client) for s in sources), return_exceptions=True)

    posts: list[Post] = []
    errors: list[str] = []
    ok = 0
    for source, result in zip(sources, results):
        if isinstance(result, FetchError):
            logger.warning("Source %s failed: %s", source.label, result)
            errors.append(f"{source.label}: {result}")
        elif isinstance(result, Exception):
            logger.error("Source %s crashed: %s", source.label, type(result).__name__, exc_info=result)
            errors.append(f"{source.label}: unexpected error ({type(result).__name__})")
        elif isinstance(result, BaseException):
            raise result
        else:
            ok += 1
            posts.extend(result)
            logger.debug("Source %s returned %d posts", source.label, len(result))
    return FetchReport(posts=posts, sources_ok=ok, errors=errors)