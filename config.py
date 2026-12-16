"""Configuration loading for the university announcements bot.

All settings come from environment variables (optionally via a ``.env`` file).
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dotenv import load_dotenv

logger = logging.getLogger(__name__)

DEFAULT_POLL_INTERVAL_SECONDS = 900
MIN_POLL_INTERVAL_SECONDS = 60
DEFAULT_DB_PATH = "bot_state.db"
DEFAULT_TIMEZONE = "UTC"
DEFAULT_REQUEST_TIMEOUT = 20.0
DEFAULT_MAX_NOTIFICATIONS_PER_POLL = 25

# Comma, newline, and the Arabic comma are all accepted as separators.
_SPLIT_RE = re.compile(r"[,\n\u060c]")
_TOKEN_RE = re.compile(r"^\d+:[A-Za-z0-9_-]{30,}$")


class ConfigError(RuntimeError):
    """Raised when the environment configuration is missing or invalid."""


@dataclass(frozen=True)
class Config:
    """Immutable, validated application settings."""

    bot_token: str
    chat_id: int | str
    feed_urls: tuple[str, ...]
    keywords: tuple[str, ...]
    poll_interval: int
    db_path: Path
    timezone: ZoneInfo
    request_timeout: float
    send_backlog_on_first_run: bool
    max_notifications_per_poll: int
    admin_user_ids: frozenset[int]
    facebook_access_token: str | None
    log_level: str


def _split_list(raw: str | None) -> list[str]:
    """Split a separated list, trimming blanks and removing duplicates (order kept)."""
    if not raw:
        return []
    seen: set[str] = set()
    items: list[str] = []
    for part in _SPLIT_RE.split(raw):
        item = part.strip()
        if item and item not in seen:
            seen.add(item)
            items.append(item)
    return items


def _parse_bool(raw: str | None, default: bool) -> bool:
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on", "y"}


def _parse_int(name: str, raw: str | None, default: int, minimum: int) -> int:
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError as exc:
        raise ConfigError(f"{name} must be an integer, got {raw!r}.") from exc
    if value < minimum:
        logger.warning("%s=%d is below the minimum of %d; using %d.", name, value, minimum, minimum)
        return minimum
    return value


def _parse_chat_id(raw: str) -> int | str:
    """Numeric ids (users, groups, channels) become ints; ``@channelname`` stays a string."""
    value = raw.strip()
    if re.fullmatch(r"-?\d+", value):
        return int(value)
    if value.startswith("@") and len(value) > 1:
        return value
    raise ConfigError(
        "TELEGRAM_CHAT_ID must be a numeric id (e.g. 123456789 or -1001234567890) "
        "or a public channel username like @my_channel."
    )


def _parse_admin_ids(raw: str | None) -> frozenset[int]:
    ids: set[int] = set()
    for item in _split_list(raw):
        try:
            ids.add(int(item))
        except ValueError as exc:
            raise ConfigError(f"ADMIN_USER_IDS contains a non-numeric id: {item!r}.") from exc
    return frozenset(ids)


def _parse_timezone(raw: str | None) -> ZoneInfo:
    name = (raw or DEFAULT_TIMEZONE).strip() or DEFAULT_TIMEZONE
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        logger.warning("Unknown TIMEZONE %r (is the 'tzdata' package installed?); using UTC.", name)
        return ZoneInfo("UTC")


def _validate_feed_urls(urls: list[str]) -> tuple[str, ...]:
    invalid = [u for u in urls if not re.match(r"^(https?://|graph:)\S+$", u, re.IGNORECASE)]
    if invalid:
        raise ConfigError(
            "FEED_URLS entries must start with http://, https:// or graph:<PAGE_ID>. "
            f"Invalid: {', '.join(invalid)}"
        )
    return tuple(urls)


def load_config(env_file: str | Path | None = None) -> Config:
    """Load and validate configuration from the environment / ``.env`` file."""
    load_dotenv(dotenv_path=env_file, override=False)

    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        raise ConfigError("TELEGRAM_BOT_TOKEN is required (get one from @BotFather).")
    if not _TOKEN_RE.match(token):
        logger.warning("TELEGRAM_BOT_TOKEN does not look like a standard bot token.")

    raw_chat = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not raw_chat:
        raise ConfigError("TELEGRAM_CHAT_ID is required (user, group, or channel id).")
    chat_id = _parse_chat_id(raw_chat)

    feed_urls = _validate_feed_urls(_split_list(os.getenv("FEED_URLS")))
    if not feed_urls:
        raise ConfigError("FEED_URLS is required: provide at least one feed URL (see README.md).")

    graph_token = os.getenv("FACEBOOK_ACCESS_TOKEN", "").strip() or None
    if any(u.lower().startswith("graph:") for u in feed_urls) and not graph_token:
        raise ConfigError("FEED_URLS contains graph:<PAGE_ID> entries but FACEBOOK_ACCESS_TOKEN is not set.")

    try:
        timeout = float(os.getenv("REQUEST_TIMEOUT_SECONDS", str(DEFAULT_REQUEST_TIMEOUT)))
    except ValueError as exc:
        raise ConfigError("REQUEST_TIMEOUT_SECONDS must be a number.") from exc
    if timeout <= 0:
        raise ConfigError("REQUEST_TIMEOUT_SECONDS must be greater than 0.")

    return Config(
        bot_token=token,
        chat_id=chat_id,
        feed_urls=feed_urls,
        keywords=tuple(_split_list(os.getenv("KEYWORDS"))),
        poll_interval=_parse_int(
            "POLL_INTERVAL_SECONDS",
            os.getenv("POLL_INTERVAL_SECONDS"),
            DEFAULT_POLL_INTERVAL_SECONDS,
            MIN_POLL_INTERVAL_SECONDS,
        ),
        db_path=Path(os.getenv("DB_PATH", DEFAULT_DB_PATH).strip() or DEFAULT_DB_PATH),
        timezone=_parse_timezone(os.getenv("TIMEZONE")),
        request_timeout=timeout,
        send_backlog_on_first_run=_parse_bool(os.getenv("SEND_BACKLOG_ON_FIRST_RUN"), False),
        max_notifications_per_poll=_parse_int(
            "MAX_NOTIFICATIONS_PER_POLL",
            os.getenv("MAX_NOTIFICATIONS_PER_POLL"),
            DEFAULT_MAX_NOTIFICATIONS_PER_POLL,
            1,
        ),
        admin_user_ids=_parse_admin_ids(os.getenv("ADMIN_USER_IDS")),
        facebook_access_token=graph_token,
        log_level=(os.getenv("LOG_LEVEL", "INFO").strip() or "INFO").upper(),
    )