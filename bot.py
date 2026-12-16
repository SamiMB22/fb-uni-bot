"""Telegram bot: commands + background polling loop for announcement feeds."""

from __future__ import annotations

import asyncio
import html
import logging
from datetime import datetime, timezone

from telegram import Update
from telegram.constants import ParseMode
from telegram.ext import Application, CommandHandler, ContextTypes

from config import Settings, TELEGRAM_MESSAGE_LIMIT, load_settings
from fetcher import Post, fetch_posts
from storage import Storage

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-8s %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

MAX_ALERTS_PER_POLL: int = 20  # Telegram anti-spam guard for /check


# --------------------------------------------------------------------------
# Formatting
# --------------------------------------------------------------------------

def _fmt_time(iso_ts: str | None) -> str:
    if not iso_ts:
        return "unknown"
    try:
        dt = datetime.fromisoformat(iso_ts)
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    except ValueError:
        return iso_ts


def format_alert(post: Post) -> str:
    """Build an HTML alert message guaranteed to fit Telegram's limit."""
    safe_title = html.escape(post.title or "Untitled")
    safe_excerpt = html.escape(post.excerpt) if post.excerpt else ""

    header = f"📢 <b>{safe_title}</b>\n"
    footer = f'\n<a href="{html.escape(post.link, quote=True)}">🔗 Open post</a>'
    if post.published:
        footer += f"\n🕒 {post.published:%Y-%m-%d %H:%M UTC}"

    budget = TELEGRAM_MESSAGE_LIMIT - len(header) - len(footer) - 1
    excerpt_block = f"\n{safe_excerpt}" if safe_excerpt else ""
    if len(header) + len(excerpt_block) + len(footer) > TELEGRAM_MESSAGE_LIMIT:
        excerpt_block = "\n" + safe_excerpt[: max(budget - 1, 0)].rstrip() + "…"

    message = header + excerpt_block + footer
    return (
        message[: TELEGRAM_MESSAGE_LIMIT - 2] + "…"
        if len(message) > TELEGRAM_MESSAGE_LIMIT
        else message
    )


# --------------------------------------------------------------------------
# Polling
# --------------------------------------------------------------------------

async def poll_once(
    settings: Settings, storage: Storage, bot
) -> tuple[int, int, int]:
    """Poll every feed once. Returns (feeds_ok, new_posts, alerts_sent)."""
    feeds_ok = new_posts = alerts_sent = 0

    for feed_url in settings.feed_urls:
        try:
            posts = await asyncio.to_thread(fetch_posts, feed_url)
        except Exception as exc:  # noqa: BLE001 - keep polling other feeds
            logger.error("Failed to fetch %s: %s", feed_url, exc)
            continue
        feeds_ok += 1

        # Process newest last so alerts arrive in chronological order.
        epoch = datetime.min.replace(tzinfo=timezone.utc)
        for post in sorted(
            posts, key=lambda p: p.published or epoch
        ):
            haystack = f"{post.title}\n{post.excerpt}"
            matched = settings.matches_keywords(haystack)
            inserted = await asyncio.to_thread(
                storage.add_post, post, feed_url, matched
            )
            if not inserted:
                continue  # already tracked -> never duplicated
            new_posts += 1

            if not matched:
                continue
            if alerts_sent >= MAX_ALERTS_PER_POLL:
                logger.warning(
                    "Alert cap reached (%d); remaining posts still stored.",
                    MAX_ALERTS_PER_POLL,
                )
                continue
            try:
                await bot.send_message(
                    chat_id=settings.telegram_chat_id,
                    text=format_alert(post),
                    parse_mode=ParseMode.HTML,
                    disable_web_page_preview=False,
                )
                alerts_sent += 1
            except Exception as exc:  # noqa: BLE001 - dedup keeps state safe
                logger.error("Failed to send alert for %s: %s", post.link, exc)

    await asyncio.to_thread(storage.set_last_poll)
    return feeds_ok, new_posts, alerts_sent


async def polling_loop(
    settings: Settings, storage: Storage, app: Application
) -> None:
    """Background loop: immediate first poll, then every POLL_INTERVAL_SECONDS."""
    while True:
        try:
            await poll_once(settings, storage, app.bot)
        except Exception as exc:  # noqa: BLE001 - the loop must never die
            logger.exception("Unexpected error in polling loop: %s", exc)
        await asyncio.sleep(settings.poll_interval_seconds)


# --------------------------------------------------------------------------
# Commands
# --------------------------------------------------------------------------

HELP_TEXT = (
    "🎓 <b>University Announcements Bot</b>\n\n"
    "Monitors configured RSS/Atom feeds (CS department pages, Facebook-page "
    "bridges, portal feeds) and alerts this chat about new posts.\n\n"
    "<b>Commands</b>\n"
    "/start – show this message\n"
    "/help – show this message\n"
    "/status – poll interval, feeds, tracked posts, last poll time\n"
    "/latest – most recently tracked posts\n"
    "/check – poll all feeds immediately\n"
)


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(HELP_TEXT, parse_mode=ParseMode.HTML)


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(HELP_TEXT, parse_mode=ParseMode.HTML)


async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    settings: Settings = context.application.bot_data["settings"]
    storage: Storage = context.application.bot_data["storage"]
    keywords = (
        ", ".join(settings.keywords) if settings.keywords else "none (sending all posts)"
    )
    text = (
        "⚙️ <b>Bot status</b>\n"
        f"• Poll interval: <b>{settings.poll_interval_seconds}s</b>\n"
        f"• Configured feeds: <b>{len(settings.feed_urls)}</b>\n"
        f"• Keywords: {html.escape(keywords)}\n"
        f"• Total tracked posts: <b>{storage.total_posts()}</b>\n"
        f"• Last poll: {_fmt_time(storage.get_last_poll())}\n"
        f"• Time now: {datetime.now(timezone.utc):%Y-%m-%d %H:%M UTC}"
    )
    await update.message.reply_text(text, parse_mode=ParseMode.HTML)


async def cmd_latest(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    storage: Storage = context.application.bot_data["storage"]
    rows = storage.latest(limit=5)
    if not rows:
        await update.message.reply_text("No posts tracked yet.")
        return

    lines = ["🕘 <b>Latest tracked posts</b>\n"]
    for row in rows:
        title = html.escape(
            row["title"][:80] + ("…" if len(row["title"]) > 80 else "")
        )
        flag = "🎯" if row["matched"] else "📄"
        lines.append(
            f"{flag} <b>{title}</b>\n"
            f"   🕒 {_fmt_time(row['published'])}\n"
            f'   <a href="{html.escape(row["link"], quote=True)}">link</a>'
        )
    await update.message.reply_text(
        "\n".join(lines), parse_mode=ParseMode.HTML, disable_web_page_preview=True
    )


async def cmd_check(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    settings: Settings = context.application.bot_data["settings"]
    await update.message.reply_text("🔍 Polling all feeds now…")
    feeds_ok, new_posts, alerts_sent = await poll_once(
        settings, context.application.bot_data["storage"], context.bot
    )
    failed = len(settings.feed_urls) - feeds_ok
    text = (
        "✅ Manual check done.\n"
        f"• Feeds OK: {feeds_ok}"
        + (f" (failed: {failed})" if failed else "")
        + f"\n• New posts tracked: {new_posts}\n• Alerts sent: {alerts_sent}"
    )
    await update.message.reply_text(text)


# --------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------

async def on_startup(app: Application) -> None:
    """Launch the background polling task after PTB has connected."""
    settings: Settings = app.bot_data["settings"]
    storage: Storage = app.bot_data["storage"]
    logger.info(
        "Starting polling loop (every %ss).", settings.poll_interval_seconds
    )
    app.create_task(polling_loop(settings, storage, app))


def main() -> None:
    settings = load_settings()
    storage = Storage("bot_state.db")

    app = (
        Application.builder()
        .token(settings.telegram_bot_token)
        .post_init(on_startup)
        .build()
    )
    app.bot_data["settings"] = settings
    app.bot_data["storage"] = storage

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("latest", cmd_latest))
    app.add_handler(CommandHandler("check", cmd_check))

    logger.info("Bot starting; %d feed(s) configured.", len(settings.feed_urls))
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()