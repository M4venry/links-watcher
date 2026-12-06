# links-watcher

A [Telegram](https://core.telegram.org/bots) bot for groups (topics supported) that flags
**repeated links** and **brand-new hashtags** as they are posted.

- Someone posts a link that was already posted before, in any topic? The bot replies with
  *Repeated link found!* and links to every earlier copy.
- Someone uses a hashtag nobody has used yet? The bot replies *A new hashtag is created!*

The Bot API can't search old messages, so the bot keeps its own SQLite database of every
link and hashtag it sees — and can backfill history from Telegram chat exports.

## Commands

The bot fills in Telegram's `/` command menu on startup, so no BotFather setup is needed.

| Command | What it does |
|---|---|
| `/help` | List the commands. |
| `/scan_links` | List every link currently posted more than once, with a link to each copy. |
| `/scan_general_links` | Same, but only in the General topic. |
| `/scan_everything` | Re-read all chat exports, then check every stored post still exists and forget deleted ones. |
| `/hashtags` | List all hashtags used, alphabetically, with post counts. |
| `/hashtag_links` | List each hashtag with the actual web links posted under it. |
| `/hashtag_channel_links` | Same, with links to the Telegram posts instead. |

The listing commands (`/repeated_links`, `/general_repeated_links`, `/hashtag_links`,
`/hashtag_channel_links`) and `/scan_everything` verify each post still exists first (Telegram
rate limits make this slow), so they reply `Scanning...` and edit in the result. Long results are
split over several messages. While a scan runs, that message is refreshed every 10s with how many
posts were checked and the elapsed time (`Scanning... 120/340 posts checked · 2m 30s`), so a slow
scan never looks stuck; when it ends the same message becomes the result, or
`Scan failed, please try again.` if it raised. Start and end are logged too
(`Scan of chat ... started/done in ...`).

The **General** topic is excluded from hashtag checks: tags posted there are never flagged
and don't count as uses, so a tag listed there still counts as new the first time it's used
in a topic. Repeated links *are* flagged in General.

## How links are compared

Two links count as the same when they have the same **site + path**. Ignored: scheme,
`www.`/`m.`/`mobile.` prefixes, trailing `/`, `#fragment`, `?query string`, host case, and
default ports. So `http://www.Example.com/blog/post/` matches `example.com/blog/post`,
but `example.com/a` ≠ `example.com/b`.

**Exceptions:** on sites where the query string *is* the page id (`youtube.com/watch?v=`,
`news.ycombinator.com/item?id=`, a few Facebook URLs, …) only that parameter is kept, and
`youtu.be/ID`, `/shorts/ID`, `/embed/ID`, `/live/ID` all count as `youtube.com/watch?v=ID`;
`twitter.com` counts as `x.com`. The rules live in `links_watcher/normalize.py`
(`KEEP_QUERY`, `HOST_ALIASES`). Hashtags are case-insensitive.

## Running it

Requires Python ≥ 3.11. Uses [uv](https://docs.astral.sh/uv/) here, but any
pip/venv workflow works too.

1. Create a bot with [@BotFather](https://t.me/BotFather) (`/newbot`) and copy the token.
2. Add the bot to your group and **make it an admin** — it needs no admin rights turned on,
   but as an admin it receives every message and can post in closed topics.
3. Configure:

   ```bash
   cp .env.example .env   # then fill in BOT_TOKEN
   ```

   | Variable | Meaning |
   |---|---|
   | `BOT_TOKEN` | Token from BotFather. |
   | `ALLOWED_CHAT_IDS` | Comma-separated chat ids the bot reacts to. Leave empty on the first run, read the id from the logs, then fill it in — otherwise the bot works in *any* group it's added to. |
   | `DB_PATH` | Where the SQLite database lives (default `data/links_watcher.db`). |
   | `RECHECK_MINUTES`, `RECHECK_DAYS` | Background re-check for deleted messages behind warnings (0 = off). |

4. Run:

   ```bash
   uv run links-watcher
   ```

   Or with plain pip:

   ```bash
   pip install .
   set -a; source .env; set +a; links-watcher
   ```

There is also `links-watcher-import archive/` to import chat exports manually
(`--force` re-reads already-imported ones).

## Old messages (`archive/`)

The Bot API can't fetch history, but the bot learns older messages from chat exports:

1. Telegram **Desktop** → open the group → ⋮ → *Export chat history* → untick all media,
   format **JSON**.
2. Put the export folder (the one containing `result.json`) into `archive/`, e.g.
   `archive/ChatExport_2026-11-02/result.json`. Several exports can sit side by side.
3. Restart the bot: on startup it imports every `archive/**/result.json` it hasn't seen
   (tracked by content hash; live-seen messages are never overwritten). On a fresh database
   it then background-scans for posts deleted since the export. `/scan_everything` repeats
   both steps on demand.

`archive/` is git-ignored but included in the Docker image, so deploys ship it privately.

## Docker / deploy

```bash
docker build -t links-watcher .
docker run --rm --env-file .env -v links_watcher_data:/data links-watcher
```

`fly.toml` deploys the cheapest fly.io setup that works: one shared-cpu-1x / 256 MB
machine, one 1 GB volume for the SQLite database, no public IP (the bot uses long
polling). Run **exactly one** machine — two pollers would process updates twice.

## Development

```bash
uv sync --extra dev
uv run pytest
```

## License

[MIT](LICENSE)
