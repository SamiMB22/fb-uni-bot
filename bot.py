"""Telegram bot: background polling loop + interactive commands.

Run with:  python bot.py
"""

from __future__ import annotations

import asyncio
import functools
import html
import logging
import sqlite3
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone, tzinfo
from typing import Awaitable, Callable
from urllib.parse import urlparse

from telegram import Bot, BotCommand, LinkPreviewOptions, Message, Update
from telegram.constants import ParseMode
from telegram.error import RetryAfter, TelegramError
from telegram.ext import Application, CommandHandler, ContextTypes

from config import Config, ConfigError, load_config
from fetcher import Post, Source, build_sources, fetch_all, matches_keywords, prepare_keywords
from storage import PENDING, SENT, SKIPPED, Storage

logger = logging.getLogger("uni_bot")

SERVICES_KEY = "services"
POLL_JOB_NAME = "poll_feeds"
TELEGRAM_LIMIT = 4096
SAFE_LIMIT = 3900  # headroom below Telegram's hard 4,096-character limit
SEND_DELAY_SECONDS = 0.6  # stay well below Telegram's per-chat rate limits
LATEST_DEFAULT = 5
LATEST_MAX = 10
META_LAST_POLL = "last_poll_at"
META_LAST_SUMMARY = "last_poll_summary"

Handler = Callable[[Update, ContextTypes.DEFAULT_TYPE], Awaitable[None]]


# --------------------------------------------------------------------------- shared state


@dataclass
class Services:
    config: Config
    storage: Storage
    sources: list[Source]
    keywords: tuple[str, ...]  # normalised
    poll_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


@dataclass
class PollSummary:
    trigger: str
    feeds_total: int
    feeds_ok: int = 0
    new_posts: int = 0
    baseline: int = 0
    filtered_out: int = 0
    notified: int = 0
    send_failures: int = 0
    still_pending: int = 0
    errors: list[str] = field(default_factory=list)

    def one_line(self) -> str:
        return (
            f"{self.feeds_ok}/{self.feeds_total} feeds ok, {self.new_posts} new, "
            f"{self.notified} sent, {self.still_pending} pending"
        )

    def render(self) -> str:
        lines = [
            "✅ Poll finished.",
            f"Feeds reachable: {self.feeds_ok}/{self.feeds_total}",
            f"New posts found: {self.new_posts}",
        ]
        if self.baseline:
            lines.append(f"Stored as baseline (not sent on first run): {self.baseline}")
        if self.filtered_out:
            lines.append(f"Ignored by keyword filter: {self.filtered_out}")
        lines.append(f"Alerts sent: {self.notified}")
        if self.send_failures:
            lines.append(f"Send failures: {self.send_failures}")
        if self.still_pending:
            lines.append(f"Waiting for delivery: {self.still_pending}")
        for err in self.errors[:5]:
            lines.append(f"⚠️ {err}")
        if len(self.errors) > 5:
            lines.append(f"⚠️ …and {len(self.errors) - 5} more errors (see logs)")
        return "\n".join(lines)


def _services(context: ContextTypes.DEFAULT_TYPE) -> Services:
    return context.application.bot_data[SERVICES_KEY]  # type: ignore[no-any-return]


# --------------------------------------------------------------------------- formatting


def _truncate(text: str, limit: int) -> str:
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "\u2026"


def _source_label(feed: str) -> str:
    if feed.startswith("graph:"):
        return f"Facebook page {feed.split(':', 1)[1]}"
    return urlparse(feed).netloc


def _format_dt(value: datetime, tz: tzinfo) -> str:
    return value.astimezone(tz).strftime("%Y-%m-%d %H:%M %Z")


def _build_alert(title: str, excerpt: str, source: str, when_label: str, when: str, link: str) -> str:
    blocks = [f"📢 <b>{html.escape(title)}</b>"]
    if excerpt:
        blocks.append(html.escape(excerpt))
    footer: list[str] = []
    if source:
        footer.append(f"📍 {html.escape(source)}")
    footer.append(f"🕒 {when_label}: {html.escape(when)}")
    if link:
        footer.append(f"🔗 {html.escape(link)}")
    blocks.append("\n".join(footer))
    return "\n\n".join(blocks)


def format_post(post: Post, tz: tzinfo) -> str:
    """Render an alert as Telegram HTML, guaranteed to stay under the 4,096-character limit."""
    if post.published:
        label, when = "Posted", _format_dt(post.published, tz)
    else:
        label, when = "Detected", _format_dt(datetime.now(timezone.utc), tz)
    source = _source_label(post.feed)

    # Progressively shrink title/excerpt until the escaped message fits.
    for title_limit, excerpt_limit in ((300, 600), (300, 300), (200, 100), (100, 0), (50, 0)):
        message = _build_alert(
            _truncate(post.title, title_limit),
            _truncate(post.excerpt, excerpt_limit),
            source,
            label,
            when,
            post.link,
        )
        if len(message) <= SAFE_LIMIT:
            return message

    # Pathological case (e.g. an enormous URL): fall back to a minimal message.
    return f"📢 <b>{html.escape(_truncate(post.title, 100))}</b>\n\n🔗 {html.escape(post.link[:3000])}"


def format_latest(posts: list[Post], tz: tzinfo) -> str:
    """Compact multi-post listing for /latest, truncated to fit one message."""
    blocks: list[str] = []
    total = 0
    for index, post in enumerate(posts, start=1):
        when = _format_dt(post.published, tz) if post.published else "date unknown"
        block = (
            f"{index}. <b>{html.escape(_truncate(post.title, 150))}</b>\n"
            f"   🕒 {html.escape(when)}\n"
            f"   🔗 {html.escape(post.link[:500])}"
        )
        if total + len(block) + 2 > SAFE_LIMIT:
            break
        blocks.append(block)
        total += len(block) + 2
    return "\n\n".join(blocks)


# --------------------------------------------------------------------------- sending


async def send_alert(bot: Bot, chat_id: int | str, text: str) -> None:
    """Send one message, honouring Telegram flood-control (RetryAfter) once."""
    for attempt in range(2):
        try:
            await bot.send_message(chat_id=chat_id, text=text, parse_mode=ParseMode.HTML)
            return
        except RetryAfter as exc:
            if attempt == 1:
                raise
            delay = exc.retry_after
            seconds = delay.total_seconds() if isinstance(delay, timedelta) else float(delay)
            logger.warning("Flood control hit; sleeping %.0fs", seconds + 1)
            await asyncio.sleep(seconds + 1)


# --------------------------------------------------------------------------- polling


async def _flush_pending(bot: Bot, services: Services, summary: PollSummary) -> None:
    cfg, storage = services.config, services.storage
    consecutive_failures = 0
    for post in storage.pending(cfg.max_notifications_per_poll):
        try:
            await send_alert(bot, cfg.chat_id, format_post(post, cfg.timezone))
        except TelegramError as exc:
            consecutive_failures += 1
            summary.send_failures += 1
            logger.error("Could not send %r: %s", post.title[:60], exc)
            if consecutive_failures >= 3:
                logger.error("Three consecutive send failures; will retry on the next poll.")
                break
            continue
        consecutive_failures = 0
        storage.set_status(post.uid, SENT)
        summary.notified += 1
        await asyncio.sleep(SEND_DELAY_SECONDS)


async def _run_poll_locked(bot: Bot, services: Services, trigger: str) -> PollSummary:
    cfg, storage = services.config, services.storage
    summary = PollSummary(trigger=trigger, feeds_total=len(services.sources))
    logger.info("Poll started (%s)", trigger)

    report = await fetch_all(services.sources, timeout=cfg.request_timeout)
    summary.feeds_ok = report.sources_ok
    summary.errors.extend(report.errors)

    try:
        # A feed with no stored posts is new: its current items are a baseline, not news.
        known_feeds = {feed for feed in {p.feed for p in report.posts} if storage.count_for_feed(feed) > 0}
        now = datetime.now(timezone.utc)
        ordered = sorted(report.posts, key=lambda p: p.published or now)

        for post in ordered:
            if storage.has_post(post.uid):
                continue
            matched = matches_keywords(post.search_text, services.keywords)
            baseline = post.feed not in known_feeds and not cfg.send_backlog_on_first_run
            status = PENDING if matched and not baseline else SKIPPED
            if storage.add_post(post, keyword_match=matched, status=status):
                summary.new_posts += 1
                if baseline:
                    summary.baseline += 1
                elif not matched:
                    summary.filtered_out += 1

        await _flush_pending(bot, services, summary)
        summary.still_pending = storage.stats()["pending"]

        storage.set_meta(META_LAST_POLL, datetime.now(timezone.utc).isoformat(timespec="seconds"))
        storage.set_meta(META_LAST_SUMMARY, summary.one_line())
    except sqlite3.Error as exc:
        logger.exception("Database error during poll")
        summary.errors.append(f"database error: {exc}")

    logger.info("Poll finished: %s", summary.one_line())
    return summary


async def run_poll(bot: Bot, services: Services, *, trigger: str) -> PollSummary:
    """Run one full poll. Concurrent callers are serialised by a lock."""
    async with services.poll_lock:
        return await _run_poll_locked(bot, services, trigger)


async def poll_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Scheduled job; must never raise, or the job queue logs noise and may skip runs."""
    try:
        await run_poll(context.bot, _services(context), trigger="scheduled")
    except Exception:  # noqa: BLE001
        logger.exception("Unhandled error in scheduled poll")


# --------------------------------------------------------------------------- commands


def authorized(handler: Handler) -> Handler:
    """Restrict commands to ADMIN_USER_IDS when that setting is non-empty."""

    @functools.wraps(handler)
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        admins = _services(context).config.admin_user_ids
        user = update.effective_user
        if admins and (user is None or user.id not in admins):
            logger.warning("Rejected command from unauthorised user %s", user.id if user else "unknown")
            if update.effective_message:
                await update.effective_message.reply_text("⛔ You are not allowed to use this bot.")
            return
        await handler(update, context)

    return wrapper


HELP_TEXT = (
    "🎓 University CS announcements bot\n\n"
    "I watch the configured feeds (e.g. Computer Science department pages) and send "
    "new announcements to the alert chat.\n\n"
    "Commands:\n"
    "/start, /help - show this message\n"
    "/status - poll interval, feed count, tracked posts, last poll\n"
    "/latest [n] - show the most recent tracked posts (default 5, max 10)\n"
    "/check - poll all feeds right now"
)


@authorized
async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_message:
        await update.effective_message.reply_text(HELP_TEXT)


@authorized
async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    if message is None:
        return
    services = _services(context)
    cfg = services.config

    try:
        stats = services.storage.stats()
        last_poll_raw = services.storage.get_meta(META_LAST_POLL)
        last_summary = services.storage.get_meta(META_LAST_SUMMARY)
    except sqlite3.Error:
        logger.exception("Database error in /status")
        await message.reply_text("⚠️ Database error; check the logs.")
        return

    last_poll = "never"
    if last_poll_raw:
        try:
            last_poll = _format_dt(datetime.fromisoformat(last_poll_raw), cfg.timezone)
        except ValueError:
            last_poll = last_poll_raw

    next_poll = "unknown"
    if context.job_queue:
        jobs = context.job_queue.get_jobs_by_name(POLL_JOB_NAME)
        if jobs and jobs[0].next_t:
            next_poll = _format_dt(jobs[0].next_t, cfg.timezone)

    keywords = f"{len(cfg.keywords)} configured" if cfg.keywords else "none (all posts are sent)"
    lines = [
        "📊 Status",
        f"Poll interval: {cfg.poll_interval} s ({cfg.poll_interval / 60:.1f} min)",
        f"Feeds configured: {len(services.sources)}",
        f"Keyword filter: {keywords}",
        f"Tracked posts: {stats['total']} (sent: {stats['sent']}, pending: {stats['pending']})",
        f"Last poll: {last_poll}",
        f"Next poll: {next_poll}",
    ]
    if last_summary:
        lines.append(f"Last result: {last_summary}")
    await message.reply_text("\n".join(lines))


@authorized
async def cmd_latest(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    if message is None:
        return
    services = _services(context)

    limit = LATEST_DEFAULT
    if context.args:
        try:
            limit = max(1, min(LATEST_MAX, int(context.args[0])))
        except ValueError:
            await message.reply_text(f"Usage: /latest [n]  (1-{LATEST_MAX})")
            return

    try:
        posts = services.storage.latest(limit)
    except sqlite3.Error:
        logger.exception("Database error in /latest")
        await message.reply_text("⚠️ Database error; check the logs.")
        return

    if not posts:
        await message.reply_text("No posts tracked yet. Try /check to poll now.")
        return
    await message.reply_text(
        format_latest(posts, services.config.timezone),
        parse_mode=ParseMode.HTML,
        link_preview_options=LinkPreviewOptions(is_disabled=True),
    )


@authorized
async def cmd_check(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    if message is None:
        return
    services = _services(context)

    if services.poll_lock.locked():
        await message.reply_text("⏳ A poll is already running; please wait a moment.")
        return

    progress: Message = await message.reply_text("🔍 Checking feeds…")
    try:
        summary = await run_poll(context.bot, services, trigger="manual")
        await progress.edit_text(summary.render())
    except Exception:  # noqa: BLE001
        logger.exception("Manual poll failed")
        await progress.edit_text("❌ The poll failed unexpectedly; see the logs.")


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    logger.error("Unhandled exception while processing an update", exc_info=context.error)


# --------------------------------------------------------------------------- lifecycle


async def post_init(application: Application) -> None:
    services: Services = application.bot_data[SERVICES_KEY]
    try:
        await application.bot.set_my_commands(
            [
                BotCommand("start", "Show help"),
                BotCommand("help", "Show help"),
                BotCommand("status", "Poll interval, feeds, tracked posts"),
                BotCommand("latest", "Most recent tracked posts"),
                BotCommand("check", "Poll the feeds now"),
            ]
        )
    except TelegramError as exc:
        logger.warning("Could not register the command menu: %s", exc)

    try:
        chat = await application.bot.get_chat(services.config.chat_id)
        logger.info("Alerts will be delivered to chat %s", chat.id)
    except TelegramError as exc:
        logger.warning(
            "Cannot access TELEGRAM_CHAT_ID (%s). Make sure the bot was started by the user, "
            "or added to the group / made admin of the channel.",
            exc,
        )


async def post_shutdown(application: Application) -> None:
    application.bot_data[SERVICES_KEY].storage.close()
    logger.info("Shut down cleanly")


class _RedactFilter(logging.Filter):
    """Defence in depth: never let secrets reach the logs."""

    def __init__(self, secrets: list[str]) -> None:
        super().__init__()
        self._secrets = [s for s in secrets if s]

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:  # noqa: BLE001
            return True
        if any(secret in message for secret in self._secrets):
            for secret in self._secrets:
                message = message.replace(secret, "***")
            record.msg, record.args = message, ()
        return True


def setup_logging(config: Config) -> None:
    level = getattr(logging, config.log_level, logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        stream=sys.stdout,
    )
    redactor = _RedactFilter([config.bot_token, config.facebook_access_token or ""])
    for handler in logging.getLogger().handlers:
        handler.addFilter(redactor)
    # httpx logs full request URLs at INFO, which would include the bot token.
    for noisy in ("httpx", "httpcore", "apscheduler"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def main() -> int:
    try:
        config = load_config()
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2

    setup_logging(config)

    sources = build_sources(config.feed_urls, graph_token=config.facebook_access_token)
    if not sources:
        logger.error("No usable feed sources configured; check FEED_URLS.")
        return 2

    try:
        storage = Storage(config.db_path)
    except (sqlite3.Error, OSError):
        logger.exception("Could not open the database at %s", config.db_path)
        return 2

    services = Services(
        config=config,
        storage=storage,
        sources=sources,
        keywords=prepare_keywords(config.keywords),
    )

    application = (
        Application.builder()
        .token(config.bot_token)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )
    application.bot_data[SERVICES_KEY] = services

    for name in ("start", "help"):
        application.add_handler(CommandHandler(name, cmd_help))
    application.add_handler(CommandHandler("status", cmd_status))
    application.add_handler(CommandHandler("latest", cmd_latest))
    application.add_handler(CommandHandler("check", cmd_check))
    application.add_error_handler(on_error)

    if application.job_queue is None:
        logger.error('JobQueue unavailable. Install with: pip install "python-telegram-bot[job-queue]"')
        storage.close()
        return 2
    application.job_queue.run_repeating(
        poll_job,
        interval=config.poll_interval,
        first=5,
        name=POLL_JOB_NAME,
    )

    logger.info(
        "Starting: %d feed(s), %d keyword(s), polling every %d s",
        len(sources),
        len(config.keywords),
        config.poll_interval,
    )
    application.run_polling(allowed_updates=Update.ALL_TYPES)
    return 0


if __name__ == "__main__":
    sys.exit(main())