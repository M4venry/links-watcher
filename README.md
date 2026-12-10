# links-watcher

A [Telegram](https://core.telegram.org/bots) bot for groups (topics supported) that flags
**repeated links** and **brand-new hashtags** as they are posted.

- Someone posts a link that was already posted before, in any topic? The bot replies with
  *Repeated link found!* and links to every earlier copy.
- Someone uses a hashtag nobody has used yet? The bot replies *A new hashtag is created!*
- Someone posts a link ending in a bare `#` in a tier topic? The bot replies *Link ending in "#"
  found!* (see [Design references](#design-references-links-ending-in-)).
- Someone posts a link an admin has archived? The bot replies *Archived link found!* with the
  date and the reason (see [Archiving links](#archiving-links-archive)).

The Bot API can't search old messages, so the bot keeps its own SQLite database of every
link and hashtag it sees — and can backfill history from Telegram chat exports.

## Commands

The bot fills in Telegram's `/` command menu on startup, so no BotFather setup is needed.

| Command | What it does |
|---|---|
| `/help` | List the commands. |
| `/repeated_links` | List every link currently posted more than once in the topics, with a link to each copy. |
| `/general_repeated_links` | Same, but only among the posts of the General topic. |
| `/scan_everything` | Re-read all chat exports, then check every stored post still exists and forget deleted ones. |
| `/hashtags` | List all hashtags used, alphabetically, with post counts. |
| `/hashtag_links` | List each hashtag with the actual web links posted under it. |
| `/hashtag_channel_links` | Same, with links to the Telegram posts instead. |
| `/archive [reason]` | **Admins only**, sent as a reply to a post: record the post's links as archived, then delete the post. |
| `/unarchive <link>` | **Admins only**: make an archived link free to post again. Several links may follow. |
| `/archived` | List the archived links, with the date and the reason. |

The listing commands (`/repeated_links`, `/general_repeated_links`, `/hashtag_links`,
`/hashtag_channel_links`) and `/scan_everything` verify each post still exists first (Telegram
rate limits make this slow), so they reply `Scanning...` and edit in the result. Long results are
split over several messages. While a scan runs, that message is refreshed every 10s with how many
posts were checked and the elapsed time (`Scanning... 120/340 posts checked · 2m 30s`), so a slow
scan never looks stuck; when it ends the same message becomes the result, or
`Scan failed, please try again.` if it raised. Start and end are logged too
(`Scan of chat ... started/done in ...`).

## What is left out

**The General topic** is for discussion, not posts, so nothing in it is checked. A link or
hashtag posted there is never flagged, and never counts as an earlier copy or an earlier use:
a link first dropped in General and later posted in a topic is not a repeat, and a tag listed
in General is still new the first time a topic uses it. `/general_repeated_links` is the one
place General's posts are compared, with each other only. (A group without topics has no
General; everything in it is checked.)

**Ignored topics.** Topics listed in `IGNORED_TOPIC_IDS` are invisible to the bot: no replies
there, their posts never count as an earlier copy or use, and every command leaves them out
(so does the duplicate check of `links-watcher post`). This also covers what was stored before
the topic was put on the list. The posts are still kept in the database, only skipped, so
taking a topic off the list brings them back. A topic's id is the number before the message id
in a link to any of its messages (`https://t.me/c/<chat>/<topic id>/<message id>`); General is `1`.

## Archiving links (`/archive`)

An admin retires a post, and every link in it, by **replying to the post** with `/archive`,
optionally followed by a reason: `/archive out of date, see the wiki`.

1. Each link of the post is recorded as archived: the link, the reason, the date, the topic, and
   the whole text of the post, so nothing is lost.
2. Only once that record is safely stored, the post is deleted, and then the `/archive` message
   too. Nothing is left behind in the topic. The post also leaves the bot's live data: it no
   longer counts as an earlier copy, and replies that hung on it or pointed at it are removed or
   re-pointed, exactly as when a post is deleted by hand.

From then on, whoever posts an archived link, in any topic the bot checks, gets the reply
*Archived link found!* with the link, the date it was archived and the reason. It behaves like
the other replies: one per message, next to a repeated-link or new-hashtag reply if those apply,
edited or removed when the message is edited, and not brought back by an unrelated edit.
[`links-watcher post`](#posting-as-the-bot-links-watcher-post) refuses such a link as well.

- **Who.** Only the group's admins may use `/archive` and `/unarchive`, anonymous admins
  included. Everyone else gets a refusal, and so does a message sent in the name of a channel.
  `/archived` is open to everyone.
- **What the bot needs.** The **Delete messages** admin right. Without it, or when Telegram
  refuses the deletion (bots may not be able to delete a post older than 48 hours), the archive
  record is kept, and the bot says so and asks for the post to be deleted by hand. In that case
  the post and the `/archive` message both stay until someone removes them.
- **Usage errors change nothing.** `/archive` that is not a reply, or a reply to a message with
  no link in it, or to one of the bot's own replies, only gets a line saying how to use it. In
  a topic, a message that replies to nothing technically "replies" to the message that created
  the topic; the bot knows that and never touches it.
- **Undo.** `/unarchive example.com/page` makes the link free again, and removes or edits the
  *Archived link found!* replies already given for it. It does not bring the deleted post back
  (its text stays in the archive record). The link is matched by the usual
  [comparison rules](#how-links-are-compared), so any spelling of it will do. An unarchived link
  can be archived again later.
- **Where it applies.** Like every other check: not in the General topic and not in ignored
  topics. A post *in* General can be archived; a post in an ignored topic cannot, since the bot
  must not touch those. `#`-marked [design references](#design-references-links-ending-in-) are
  a namespace of their own here too: archiving `example.com#` leaves `example.com` alone, and
  the other way round.
- **Only that post.** Other posts that hold the same link stay where they are and are not
  flagged after the fact; archive those too if they should go. In an album, only the message
  replied to is archived and deleted.
- **Archive records are permanent.** Deleting posts by hand, the background re-check,
  `/scan_everything` and re-importing a chat export never remove them, and a re-import never
  brings an archived post back among the live ones, even if the export still contains it. The
  records live in the same SQLite database (table `archived`).

## Design references (links ending in `#`)

Append a bare `#` to a link to post a site as a design reference: `https://example.com/#` or
`https://example.com#`. Marked links live in a world of their own:

- a marked link is never a repeat of the plain one (`example.com#` vs `example.com`), and the
  other way round;
- marked links repeat each other, by the usual comparison rules, with the usual reply, and
  the listing commands show them as separate entries (with the `#`).

Only a lone `#` at the very end is the mark. A real fragment (`example.com/#pricing`,
`example.com/#/route`) is ignored as before, and so is a hashtag after a space
(`example.com #design`). The `#` may be followed by sentence punctuation (`example.com#.`).

Editing a message to add or remove the `#` moves the link between the two worlds at once: its
own reply is added, changed or removed, and so are the replies on later posts that pointed at it.

**Not in the tier topics.** Design references don't belong in the tier topics (the topics named
in `TIER_TOPICS`). A message there with a `#`-marked link gets a reply, *Link ending in "#"
found!*, that names the link and says what to do: remove the `#` if it is a stray one (it often
comes along when copying from a browser), or post the link where design references go. It
behaves like the other replies: one per message, alongside a repeated-link or new-hashtag reply
if those apply too; edited when the marked links change; removed when an edit takes the `#` away
or the message is deleted; and not brought back by an unrelated edit once an admin has deleted
it. The link is still stored and compared as a design reference. Without `TIER_TOPICS` there is
no such reply, and a malformed value only switches it off (with a line in the log), it does not
stop the bot. Messages already there when this was introduced are not flagged.

*Marked links posted before this feature existed.* Telegram keeps the `#` inside the link
when the link has a path (`example.com/#`) and leaves it outside when it doesn't
(`example.com#`). Old posts of the first kind are fixed automatically, once, when the new
version first starts. Old posts of the second kind were stored without the `#`, so they stay
plain links until the message is edited (any edit will do), or until a chat export containing
them is read for the first time. `/scan_everything` does not fix them: it only re-reads exports
it has already seen, and then never touches what the bot knows.

## How links are compared

Two links count as the same when they have the same **site + path**. Ignored: scheme,
`www.`/`m.`/`mobile.` prefixes, trailing `/`, `#fragment`, `?query string`, host case, and
default ports. So `http://www.Example.com/blog/post/` matches `example.com/blog/post`,
but `example.com/a` ≠ `example.com/b`.
A lone `#` at the very end of a link is not a fragment but a mark: see
[Design references](#design-references-links-ending-in-).

**Exceptions:** on sites where the query string *is* the page id (`youtube.com/watch?v=`,
`news.ycombinator.com/item?id=`, a few Facebook URLs, …) only that parameter is kept, and
`youtu.be/ID`, `/shorts/ID`, `/embed/ID`, `/live/ID` all count as `youtube.com/watch?v=ID`;
`twitter.com` counts as `x.com`. The rules live in `links_watcher/normalize.py`
(`KEEP_QUERY`, `HOST_ALIASES`). Hashtags are case-insensitive.

## Running it

Requires Python ≥ 3.11. Uses [uv](https://docs.astral.sh/uv/) here, but any
pip/venv workflow works too.

1. Create a bot with [@BotFather](https://t.me/BotFather) (`/newbot`) and copy the token.
2. Add the bot to your group and **make it an admin** — as an admin it receives every message
   and can post in closed topics. The only admin right it uses is **Delete messages**, for
   [`/archive`](#archiving-links-archive); everything else works with all rights turned off.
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
   | `IGNORED_TOPIC_IDS` | Comma-separated topic ids the bot must not see, e.g. `201,202` (see [What is left out](#what-is-left-out)). Empty = none. |
   | `TIER_TOPICS` | The forum topic id of each tier, e.g. `1=101,2=102,3=103`. Used by [`links-watcher post --tier`](#posting-as-the-bot-links-watcher-post), and by the bot to flag `#`-marked links posted in those topics. Optional. |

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

## Posting as the bot (`links-watcher post`)

Another program can publish a message into a topic with the bot's own token:

```bash
links-watcher post --tier {1,2,3} --text-file PATH [--dry-run] [--allow-duplicate] [--allow-design-reference] [--allow-archived]
links-watcher post --topic ID --text-file -      # explicit topic id; "-" reads the text from stdin
```

- The chat is the one in `ALLOWED_CHAT_IDS` (it must hold exactly one id). `--tier N` is looked
  up in `TIER_TOPICS`; `--topic ID` overrides it and needs no `TIER_TOPICS`.
- The text is sent as-is: plain text (no Markdown/HTML), link previews off, UTF-8. More than
  4096 characters is an error; it is never split.
- One piece of formatting: every line that starts with `Watch out:` is sent in **bold**, the
  whole line. This is done with a message entity, not Markdown, so the text stays plain and no
  character in it (`*`, `_`, `<`, ...) needs escaping. Links and hashtags on such a line are
  detected and stored as usual. `--dry-run` lists the lines that would be bold.
- **Before sending**, the links in the text are compared with the database, by the same rules as
  everywhere else. If one is already stored, nothing is sent, the earlier posts are listed and the
  exit code is 3. `--allow-duplicate` posts anyway. Hashtags no topic has used yet are listed too.
  Copies in General or in an ignored topic don't count, `#`-marked design references are only
  compared with each other, and a post *into* General or an ignored topic isn't checked at all.
- A link ending in a bare `#` in a post for a tier topic (chosen with `--tier`, or with `--topic`
  and the id of one) is refused as well, with exit code 6: the bot would answer such a message
  from a person with a warning. Remove the `#`, or pass `--allow-design-reference` to send it as
  it is (the bot never sees its own messages, so no warning follows).
- A link an admin [archived](#archiving-links-archive) is refused too, with exit code 7 and the
  date and reason of the archiving on stderr. `--allow-archived` sends it anyway (the link stays
  archived). Like the duplicate check, this is skipped for a post into General or an ignored topic.
- **After sending**, the message is stored exactly as if the bot had seen it arrive (bots never
  receive their own messages), so the listing commands and later repeated-link warnings include it.
- `--dry-run` does all the checks against the database but sends and stores nothing.

**Output.** stdout holds one line, and only when a message was sent: its link,
`https://t.me/c/<chat>/<topic>/<message>`. Everything else goes to stderr, prefixed `post:`.

| Exit code | Meaning |
|---|---|
| 0 | Sent and stored (or a clean `--dry-run`). |
| 1 | Not sent: Telegram refused it, or the configuration is wrong. |
| 2 | Not sent: bad command line. |
| 3 | Not sent: a link in the text was already posted. |
| 4 | **Sent**, but storing it failed. The link is still printed; don't send it again. |
| 5 | Unknown: the connection failed mid-request, so the message may or may not be there. Check the topic before retrying. |
| 6 | Not sent: a `#`-marked link (a design reference) in a post for a tier topic. |
| 7 | Not sent: a link in the text was archived by an admin. |

A rate limit (HTTP 429) is waited out and retried; nothing else is retried, so one run never
posts twice.

**Locally** (reads the environment, plus a `.env` in the current folder for whatever isn't set):

```bash
uv run links-watcher post --tier 1 --text-file message.txt --dry-run
```

This uses the *local* database (`DB_PATH`). A message really posted from here is stored there
and not in the deployed bot's database, so the live bot won't know about it. Post for real on
the machine the bot runs on.

**On Fly** the command runs next to the bot, against the live database. Pipe the text in:

```bash
fly ssh console -a links-watcher -C "links-watcher post --tier 1 --text-file - --dry-run" < message.txt
fly ssh console -a links-watcher -C "links-watcher post --tier 1 --text-file -" < message.txt
```

- `TIER_TOPICS` has to exist there: `fly secrets set TIER_TOPICS=1=101,2=102,3=103` (with your
  real topic ids; this restarts the bot). Without it, use `--topic ID`.
- `fly ssh console` turns every failure into its own exit code 1. The real code is in its last
  stderr line (`Error: ssh shell: Process exited with status 3`), after the `post: error: ...`
  line. stdout stays clean: on success it is the link line and nothing else.
- The image must contain this command, i.e. be deployed from a version that has it.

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
