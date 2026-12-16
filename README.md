# 🎓 University CS Announcements Telegram Bot

A production-ready Python bot that watches RSS/Atom feeds (CS department pages,
Facebook-page bridges, official university portals), filters them by optional
keywords, deduplicates them in SQLite across restarts, and sends clean HTML
alerts to a Telegram chat or channel.

## Features

- **Modular architecture** — `config`, `storage`, `fetcher`, `bot` as separate modules
- **SQLite dedup** — post IDs, titles, links, timestamps, and keyword-match flags
  persist in `bot_state.db`; posts are never resent after a restart
- **Keyword filtering** — optional, case-insensitive, works with French, Arabic, or
  English terms; if `KEYWORDS` is empty, **all** posts are sent
- **Commands** — `/start`, `/help`, `/status`, `/latest`, `/check`
- **Background polling** — runs alongside the interactive command handlers
- **Safe formatting** — HTML-escaped, always under Telegram's 4,096-char limit

## Quick start

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env   # fill in your values
python bot.py