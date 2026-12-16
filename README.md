# University CS Announcements → Telegram Bot

A small, production-oriented Python bot that watches feeds from university Computer Science
pages (department site, Moodle, a Facebook-page bridge, …) and sends new announcements to a
Telegram chat, group, or channel. It also answers a few interactive commands.

- Python 3.10+ and `python-telegram-bot` v21+ (polling loop runs on the built-in `JobQueue`)
- SQLite deduplication: a post is never sent twice, even across restarts
- Optional keyword filter, tuned for French / Arabic / English (case- and accent-insensitive)
- Messages are always kept below Telegram's 4,096-character limit
- Swappable data-source layer (`fetcher.py`)

## Project layout

| File | Purpose |
|---|---|
| `config.py` | Loads and validates settings from the environment / `.env` |
| `storage.py` | SQLite (`bot_state.db`): seen posts, delivery status, last-poll metadata |
| `fetcher.py` | Data-source layer: RSS/Atom + Facebook Graph API sources, keyword matching |
| `bot.py` | Telegram bot, background polling, commands, message formatting |
| `requirements.txt` | Dependencies |
| `.env.example` | Template for your configuration |

## Quick start

1. **Create a bot** with [@BotFather](https://t.me/BotFather) and copy the token.
2. **Find your chat id**:
   - Personal chat: send `/start` to your bot, then open
     `https://api.telegram.org/bot<TOKEN>/getUpdates` and read `message.chat.id`.
   - Group: add the bot, send a message, read `chat.id` (negative number).
   - Channel: add the bot as an **administrator** with permission to post, then use
     `@channelusername` (public) or the numeric `-100…` id.
   - Important: a user must press **Start** on the bot at least once before the bot can message them.
3. **Install**:
   ```bash
   python -m venv .venv
   source .venv/bin/activate        # Windows: .venv\Scripts\activate
   pip install -r requirements.txt
   ```
4. **Configure**:
   ```bash
   cp .env.example .env
   # edit .env: token, chat id, feed URLs, keywords
   ```
5. **Run**:
   ```bash
   python bot.py
   ```

On the first poll of a feed, existing posts are stored silently as a **baseline** so you are not
flooded with old announcements. Set `SEND_BACKLOG_ON_FIRST_RUN=true` to send them instead.

## Configuration

| Variable | Required | Default | Description |
|---|---|---|---|
| `TELEGRAM_BOT_TOKEN` | yes | – | Bot token from @BotFather |
| `TELEGRAM_CHAT_ID` | yes | – | Numeric id or `@channelname` that receives alerts |
| `FEED_URLS` | yes | – | Comma-separated feed URLs (or `graph:<PAGE_ID>`) |
| `KEYWORDS` | no | empty | Comma-separated; empty means every post is sent |
| `POLL_INTERVAL_SECONDS` | no | `900` | Seconds between polls (minimum 60) |
| `TIMEZONE` | no | `UTC` | IANA timezone for displayed timestamps (e.g. `Africa/Algiers`) |
| `ADMIN_USER_IDS` | no | empty | If set, only these user ids can use commands |
| `SEND_BACKLOG_ON_FIRST_RUN` | no | `false` | Send existing posts when a feed is first seen |
| `MAX_NOTIFICATIONS_PER_POLL` | no | `25` | Flood guard; the remainder is sent on later polls |
| `DB_PATH` | no | `bot_state.db` | SQLite file location |
| `REQUEST_TIMEOUT_SECONDS` | no | `20` | HTTP timeout per feed |
| `LOG_LEVEL` | no | `INFO` | Python log level |
| `FACEBOOK_ACCESS_TOKEN` | no | – | Only for `graph:<PAGE_ID>` sources |

## Bot commands

| Command | What it does |
|---|---|
| `/start`, `/help` | Explains the bot and lists the commands |
| `/status` | Poll interval, number of feeds, tracked posts (sent / pending), last and next poll |
| `/latest [n]` | The most recent tracked posts (default 5, maximum 10) |
| `/check` | Triggers an immediate poll; alerts go to `TELEGRAM_CHAT_ID`, the summary to you |

If the alert target is a channel, talk to the bot in a private chat to use the commands.
Set `ADMIN_USER_IDS` if the bot's username is public and you want to restrict it.

## How Facebook page access really works

This is the most important thing to understand before choosing a data source.

**Facebook no longer offers public RSS/Atom feeds for pages**, and the page URL
(`https://facebook.com/SomePage`) is an HTML app, not a feed. The bot deliberately refuses
`facebook.com` URLs in `FEED_URLS` and tells you why. Your realistic options, from most to least
robust:

### 1. Official, non-Facebook sources (most reliable)

Many departments publish the same announcements elsewhere. Prefer these when they exist:

- The department/faculty website: WordPress sites expose `https://site/feed/`; Joomla and Drupal
  have RSS options too.
- Moodle or the university portal/ENT: course and "Announcements" forums provide RSS.
- A Telegram channel of the department (bridges such as RSSHub can expose it as RSS).

Ask the department's page admins whether such a feed exists. It is also the only option that
is clearly within every platform's terms.

### 2. Facebook Graph API (official, but restricted)

`GET /{page-id}/posts` returns a page's posts, and this bot supports it via
`FEED_URLS=graph:<PAGE_ID>` plus `FACEBOOK_ACCESS_TOKEN`. The catch is authorisation:

- **Pages you (or the department) manage**: a Page access token with the
  `pages_read_engagement` permission works. Ask the page admin to add you to the page with an
  appropriate role, or to create a Meta app and token for you.
- **Third-party pages you do not manage**: Meta requires the *Page Public Content Access*
  feature, which needs app review (and usually business verification). This is generally not
  realistic for a student or hobby project.
- Tokens expire (user tokens quickly; long-lived page tokens much later), and Meta's permission
  names and API versions change. Always check Meta's current Graph API documentation, and bump
  `GRAPH_API_VERSION` in `fetcher.py` when needed.

### 3. Feed bridges (practical, but unofficial)

Tools that convert a Facebook page to RSS:

- **RSSHub** (self-hostable) has a Facebook page route, and **RSS-Bridge** has a
  Facebook bridge. Put the resulting feed URL in `FEED_URLS`.
- Hosted services (for example RSS.app or FetchRSS) offer the same with free-tier limits.

Caveats: these rely on scraping, which Facebook's terms restrict. They break when Facebook
changes its markup, may hit login walls or IP blocks, and public instances are often rate-limited.
If you use one, self-host it, keep the poll interval at 15 minutes or more, and treat it as
best-effort. The bot handles failures gracefully: a broken feed is logged and reported by
`/check`, and the other feeds keep working.

### Swapping or extending the data source

`fetcher.py` isolates everything source-specific. A source is any class with a `feed` (stable id
stored in the database), a `label` (secret-free name for logs) and an async `fetch` method:

```python
class MySource:
    feed = "my-portal"
    label = "my-portal"

    async def fetch(self, client: httpx.AsyncClient) -> list[Post]:
        response = await client.get("https://portal.example/api/announcements")
        response.raise_for_status()
        return [
            Post(
                uid=str(item["id"]),
                feed=self.feed,
                title=item["title"],
                link=item["url"],
                excerpt=item["summary"][:500],
                published=None,
                search_text=f'{item["title"]} {item["summary"]}',
            )
            for item in response.json()
        ]
```

Register it in `build_sources()` and nothing else (storage, filtering, formatting, commands)
needs to change.

## Keyword filtering

- Matching is a **case-insensitive substring** match on the post title and full text.
- Text is normalised before comparison: French accents and Arabic diacritics are removed,
  alef variants are folded (`أ إ آ` → `ا`), and the Arabic tatweel is ignored. So `Examen`
  matches `EXAMEN`, `examén`, and `امتحان` matches `الامتحانات`.
- Substring matching means very short keywords (like `tp`) match inside longer words. Prefer
  specific terms.
- Posts that do not match are still stored (marked `keyword_match = 0`) so they are not
  re-evaluated on every poll. If you change `KEYWORDS` later, only *new* posts use the new filter.
- No `KEYWORDS` → every post is sent.

## Reliability notes

- **Deduplication**: each post's feed id (or link) is stored in a unique column; restarts never
  resend. Alerts are stored as `pending`, then marked `sent` only after Telegram accepts them,
  so a failed send is retried on the next poll.
- **Flood protection**: at most `MAX_NOTIFICATIONS_PER_POLL` alerts per poll, with a short delay
  between messages and automatic handling of Telegram `RetryAfter`.
- **Secrets**: the bot token and Facebook token are redacted from logs, and `httpx` request logging
  (which would print the token in URLs) is silenced.
- **No overlapping polls**: scheduled and manual (`/check`) polls share a lock.

## Running as a service (systemd)

```ini
# /etc/systemd/system/uni-bot.service
[Unit]
Description=University CS announcements bot
After=network-online.target

[Service]
WorkingDirectory=/opt/uni-bot
ExecStart=/opt/uni-bot/.venv/bin/python bot.py
Restart=on-failure
RestartSec=10
User=unibot

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload && sudo systemctl enable --now uni-bot
journalctl -u uni-bot -f
```

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| `Configuration error: …` on start | Missing or invalid `.env` values; the message says which |
| "Cannot access TELEGRAM_CHAT_ID" warning | You never pressed Start, or the bot is not in the group / not channel admin |
| `/check` reports `HTTP 403/404` for a feed | Wrong URL, or the bridge blocks your server |
| `response is not a valid RSS/Atom feed` | The URL returns HTML (login wall, error page) instead of a feed |
| Nothing arrives after first start | Expected: existing posts are a silent baseline; new ones will be sent |
| `JobQueue unavailable` | Install with `pip install "python-telegram-bot[job-queue]"` |