"""Configuration loading and validation for the announcements bot."""

from __future__ import annotations

import os
from dataclasses import dataclass

from dotenv import load_dotenv

DEFAULT_POLL_INTERVAL_SECONDS: int = 900
MIN_POLL_INTERVAL_SECONDS: int = 60
# Telegram hard limit for a single message.
TELEGRAM_MESSAGE_LIMIT: int = 4096


def _split_csv(value: str) -> list[str]:
    """Split a comma-separated env value, dropping empty entries."""
    return [item.strip() for item in value.split(",") if item.strip()]


@dataclass(frozen=True)
class Settings:
    """Immutable application settings validated at startup."""

    telegram_bot_token: str
    telegram_chat_id: str
    feed_urls: tuple[str, ...]
    keywords: tuple[str, ...] = ()
    poll_interval_seconds: int = DEFAULT_POLL_INTERVAL_SECONDS

    def matches_keywords(self, text: str) -> bool:
        """Case-insensitive keyword match.

        Returns True for every post when no keywords are configured,
        so an empty KEYWORDS env var means "send everything".
        """
        if not self.keywords:
            return True
        haystack = text.casefold()
        return any(keyword.casefold() in haystack for keyword in self.keywords)


def load_settings(env_file: str = ".env") -> Settings:
    """Load settings from environment variables (with ``.env`` support).

    Raises:
        ValueError: if a required variable is missing or malformed.
    """
    load_dotenv(env_file)

    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    feed_urls = tuple(_split_csv(os.getenv("FEED_URLS", "")))
    keywords = tuple(_split_csv(os.getenv("KEYWORDS", "")))

    raw_interval = os.getenv(
        "POLL_INTERVAL_SECONDS", str(DEFAULT_POLL_INTERVAL_SECONDS)
    ).strip()
    try:
        poll_interval = int(raw_interval)
    except ValueError as exc:
        raise ValueError(
            f"POLL_INTERVAL_SECONDS must be an integer, got {raw_interval!r}"
        ) from exc

    if not token:
        raise ValueError("TELEGRAM_BOT_TOKEN is required but missing or empty.")
    if not chat_id:
        raise ValueError("TELEGRAM_CHAT_ID is required but missing or empty.")
    if not feed_urls:
        raise ValueError("FEED_URLS must contain at least one feed URL.")
    if poll_interval < MIN_POLL_INTERVAL_SECONDS:
        raise ValueError(
            f"POLL_INTERVAL_SECONDS must be >= {MIN_POLL_INTERVAL_SECONDS}, "
            f"got {poll_interval}."
        )

    return Settings(
        telegram_bot_token=token,
        telegram_chat_id=chat_id,
        feed_urls=feed_urls,
        keywords=keywords,
        poll_interval_seconds=poll_interval,
    )