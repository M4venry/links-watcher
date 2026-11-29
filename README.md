# link-watcher

A Telegram bot for a private group (topics supported). It replies to messages that:

- **repeat a link** that was posted before, in any topic:
  ```
  Repeated link found!
  https://t.me/c/1234567890/3/10
  ```
  If several links in the message were posted before, each earlier message is listed on its own line.
- **use a hashtag that has never been used** in the group: `A new hashtag is created!`
  The **General** topic is left out: hashtags posted there are never flagged, and they don't count as
  uses. A tag that only appears in General (for example in a pinned list of tags to use) is still new
  when it is first used in a topic. Repeated links are still flagged in General.

## Commands

The bot fills in Telegram's `/` command menu on startup, so there's nothing to set up in BotFather.
The list commands take a while (they check every post still exists), so the bot first replies
`Scanning...` and then edits that message into the result.

- **`/help`**: lists the commands below, each with a short description.

- **`/scan_links`** (also accepts `/scan-links`): lists every link that is currently posted more than once
  in the group's topics (General is left out), with a link to each copy:
  ```
  Repeated links: 1

  https://example.com/post (2×)
  https://t.me/c/1234567890/3/10
  https://t.me/c/1234567890/7/20
  ```
  Before listing a copy, the bot checks that it still exists (see *Deleted messages* below). Long results
  are split over several messages. Telegram command names can't contain `-`, so only `/scan_links` shows
  up as a clickable command.
- **`/scan_general_links`**: the same, but only looks in the General topic (`Repeated links in General: 1`).
- **`/hashtags`**: lists every hashtag used in the group's topics (not General), alphabetically, with
  how many posts use it:
  ```
  Hashtags: 2

  #art (1)
  #books (2)
  ```
- **`/hashtag_links`**: the same list, with a link to each post under its hashtag:
  ```
  Hashtags: 2

  #art (1)
  https://t.me/c/1234567890/7/11

  #books (2)
  https://t.me/c/1234567890/5/10
  https://t.me/c/1234567890/7/11
  ```
  Like `/scan_links`, both check each post still exists first and split long results over several
  messages. In a group without topics they list every hashtag.

## How links are compared

Two links count as the same when they have the same **site + path**. These parts are ignored:

| Ignored                         | Example: all of these match `example.com/blog/post`       |
|---------------------------------|-----------------------------------------------------------|
| scheme                          | `http://…`, `https://…`, no scheme                        |
| `www.` / `m.` / `mobile.`       | `www.example.com/blog/post`                               |
| trailing `/`                    | `example.com/blog/post/`                                  |
| `#fragment`                     | `example.com/blog/post#comments`, `…/post/#`              |
| `?query string`                 | `example.com/blog/post?utm_source=tg`                     |
| host case, default port, `//`   | `EXAMPLE.com:443//blog/post`                              |

A different path is a different link: `example.com/a` ≠ `example.com/b`.

**Exceptions**: on a few sites the query string *is* the page id. There, only that one parameter is kept:
`youtube.com/watch?v=`, `youtube.com/playlist?list=`, `news.ycombinator.com/item?id=`, and a few Facebook
URLs. `youtu.be/ID`, `/shorts/ID`, `/embed/ID` and `/live/ID` all count as `youtube.com/watch?v=ID`, and
`twitter.com` counts as `x.com`. You can edit these rules in `link_watcher/normalize.py` (`KEEP_QUERY`,
`HOST_ALIASES`).

Hashtags are case-insensitive (`#Books` == `#books`).

## Things to know

- **The Bot API cannot search old messages.** The bot keeps its own SQLite database of every link and
  hashtag it sees. It learns older messages from the chat exports in `archive/` (see step 4).
- **Edited messages:** an edit replaces what the bot saved for that message. The bot also updates its own
  warning to match: it posts one if the edit adds a repeated link or new hashtag, rewrites the text if the
  list changes, or deletes the warning if the cause was edited out. An edit is only warned about for
  what it adds, so editing an old message (for example one imported from an export) doesn't flag what it
  already had. A hashtag used by any other message, earlier or later, is not new.
- **Deleting a warning dismisses it.** If you delete one of the bot's warnings, the bot doesn't post it
  again when you edit the message, unless the edit adds something new: another repeated link, or
  another new hashtag. Then a fresh warning is posted.
- **Deleted messages:** Telegram never tells bots about deletions, so the bot checks lazily. It confirms a
  message still exists by clearing its own (non-existent) reaction on that message. Nobody sees this, but
  it fails if the message is gone. A deleted message is then forgotten:
  - the bot's warnings that replied to it are deleted;
  - every repeated-link warning that pointed at it is updated to the next-oldest copy, or deleted if no
    earlier copy is left (e.g. you forwarded a link to another topic and deleted the original);
  - a hashtag whose every use was deleted counts as new again.

  The bot runs these checks when a new message needs them, during `/scan_links`, and in a background
  re-check every `RECHECK_MINUTES` (default 10, `0` turns it off) over warnings on messages from the last
  `RECHECK_DAYS` (default 7). Older warnings are still fixed when a new message or `/scan_links` runs
  into the deletion. If a check fails for any other reason, the bot assumes the message still exists.
- Bots can't delete their own messages after 48h. A warning that is no longer true but too old to delete
  is edited to say `No longer a repeated link.` (or `No longer a new hashtag.`).
- Edits that happen **while the bot is offline** are not seen. Deletions are still caught by the checks
  above.

## 1. Create the bot

1. In @BotFather: `/newbot` and copy the token.
2. Add the bot to your group and **make it an admin**. It doesn't need any admin rights turned on. As an
   admin it receives every message, and it can post in closed topics.
   *(Or: BotFather → `/setprivacy` → Disable, then remove and re-add the bot to the group.)*

## 2. Run locally (optional)

```bash
uv venv && uv pip install -e '.[dev]'
.venv/bin/pytest
cp .env.example .env   # fill in BOT_TOKEN, leave ALLOWED_CHAT_IDS empty the first time
set -a; source .env; set +a; .venv/bin/link-watcher
```
Post something in the group. The log prints `Seeing messages from chat id -100…`. Put that number in
`ALLOWED_CHAT_IDS` so the bot ignores every other group.

## 3. Deploy to fly.io

```bash
fly launch --no-deploy --copy-config      # pick a unique app name / region
fly volumes create link_watcher_data --size 1 --region <same region as primary_region>
fly secrets set BOT_TOKEN=123:abc ALLOWED_CHAT_IDS=-1001234567890
fly deploy --ha=false                     # exactly ONE machine: two pollers conflict
fly logs
```
The bot uses long polling. It has no HTTP service, so Fly won't auto-stop it.

## 4. Old messages (`archive/`)

1. Telegram **Desktop** → open the group → ⋮ → *Export chat history* → untick all media,
   format **JSON**.
2. Put the export folder (the one with `result.json`) into `archive/`, e.g.
   `archive/ChatExport_2026-11-02/result.json`. You can keep several exports side by side.
3. Deploy (or restart the bot locally). On startup the bot imports every `archive/**/result.json` it hasn't
   imported before. It tracks files by content hash. Messages the bot already saw live are never
   overwritten by the older export copy.

`archive/` is git-ignored but **is included in the Docker image** (see `.dockerignore`), so `fly deploy`
ships it to your private Fly registry. You can also import manually: `link-watcher-import archive/`
(add `--force` to re-import).

Exports don't include topic ids. The importer works them out by following reply chains back to each
topic's first message. When it can't (General topic, quote-replies), the link just leaves out the topic
part, and it still opens the right message. Such messages count as General, so their hashtags are left
out of `/hashtags` and of new-hashtag checks.
