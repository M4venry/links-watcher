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
| `/scan_everything` | Re-read all chat exports, then check every stored post in the topics still exists and forget deleted ones (General is skipped). Sent again while it runs, it cancels that scan and starts over. |
| `/hashtags` | List all hashtags used, alphabetically, with post counts (`design (12)`). |
| `/hashtag_links` | List each hashtag with the actual web links posted under it. |
| `/hashtag_channel_links` | Same, with links to the Telegram posts instead. |
| `/archive [reason]` | **Admins only**, sent as a reply to a post: record the post's links as archived, then delete the post. |
| `/unarchive <link>` | **Admins only**: make an archived link free to post again. Several links may follow. |
| `/archived` | List the archived links, with the date and the reason. |

**Hashtags in the bot's own messages are plain words.** Telegram indexes every `#word` as a
hashtag, in the bot's replies too, so a listing that printed `#design` would turn up whenever
somebody searches the group for that tag. The three hashtag listings therefore name each tag
without its `#`:

```
Hashtags: 3

design (12)
fonts (4)
tools (7)
```

The same goes for a hashtag written in an `/archive` reason when the bot quotes that reason. The
posts themselves keep their `#tags` (so does what `links-watcher post`, `edit` and `move` send),
and the `#` inside a link is never touched.

The listing commands (`/repeated_links`, `/general_repeated_links`, `/hashtag_links`,
`/hashtag_channel_links`) and `/scan_everything` verify each post still exists first (Telegram
rate limits make this slow), so they reply `Scanning...` and edit in the result. Long results are
split over several messages. While a scan runs, that message is refreshed every 10s with how many
posts were checked and the elapsed time (`Scanning... 120/340 posts checked · 2m 30s`), so a slow
scan never looks stuck; when it ends the same message becomes the result, or
`Scan failed, please try again.` if it raised. Start and end are logged too
(`Scan of chat ... started/done in ...`).

**`/scan_everything` skips General.** Telegram limits how often a bot may check that a post
exists (about 20 checks a minute, with long forced waits above that), so the checks are what
makes a full scan slow. It therefore verifies only the posts in topics. General's posts are
left as they are: their links are compared with nothing but each other, and
`/general_repeated_links` verifies them whenever it is used. The result says how many posts
were skipped (`Skipped: 57 posts in General ...`). The export re-read still covers General, and
a group without topics has no General, so everything in it is checked. The one-off scan of a
fresh database at startup and `links-watcher check --all` still check every post.

**Sending `/scan_everything` again while one is running restarts it.** The running scan is
cancelled: it stops checking posts, its progress message becomes `Scan cancelled.` and it posts
no result. Then a new scan starts from the beginning, with a new `Scanning...` message. However
often the command is sent, one scan is left running, the latest. Nothing is left half done: a
scan is stopped between two posts, and a deleted post it was in the middle of forgetting is
finished first. Anyone who may use the command may restart it.

A full scan runs in the background, so the bot keeps answering messages during it. The listing
commands do not: the bot handles them one at a time, so while one of them is scanning, anything
sent (messages, another listing command, `/scan_everything`) waits until it has finished and is
handled then. A `/scan_everything` sent during a listing scan therefore starts after it, and
cancels nothing.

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
taking a topic off the list brings them back. Commands are not affected: one sent in an ignored
topic is answered there like anywhere else (only `/archive` on a post *of* that topic is turned
down). A topic's id is the number before the message id
in a link to any of its messages (`https://t.me/c/<chat>/<topic id>/<message id>`); General is `1`.
`IGNORED_TOPIC_IDS` is the only place topics are named for this: to leave another topic out of
duplicate-link finding, add its id to the list (on Fly: `fly secrets set IGNORED_TOPIC_IDS=...`,
with the whole list).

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
- **Archiving the same post again.** If the post is still there because the bot could not
  delete it, a second `/archive` on it records nothing new: the first date and reason stay. The
  bot only tries the deletion again, and if Telegram still refuses it says the link is already
  archived, with that date and reason, and asks for the post to be deleted by hand.
- **When there is nothing to archive, nothing changes, and the bot says why.** `/archive` that
  is not a reply gets a line saying how to use it; a reply to a message with no link in it is
  told that the post holds no link; a reply to one of the bot's own replies is told that it is
  not a post. In a topic, a message that replies to nothing technically "replies" to the
  message that created the topic; the bot knows that and never touches it.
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
- One piece of formatting: every line that starts with `Note:` is sent in **bold**, the
  whole line (`Watch out:`, the older wording, still works the same way). This is done with a
  message entity, not Markdown, so the text stays plain and no character in it (`*`, `_`, `<`,
  ...) needs escaping. Links and hashtags on such a line are detected and stored as usual.
  `--dry-run` lists the lines that would be bold.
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
- The **text is kept** too (table `posts`), link-less messages included, so
  [`links-watcher show`](#managing-posts-links-watcher-edit-show-delete-) can print it later. A
  text that was already posted to the same topic is refused like a repeated link (exit code 3,
  `--allow-duplicate`), so a command run twice by mistake does not post twice.
- `--dry-run` does all the checks against the database but sends and stores nothing.

**Output.** stdout holds one line per message sent and nothing else: its link,
`https://t.me/c/<chat>/<topic>/<message>`. Everything else goes to stderr, prefixed `post:`.

| Exit code | Meaning |
|---|---|
| 0 | Sent and stored (or a clean `--dry-run`). |
| 1 | Not sent: Telegram refused it, or the configuration is wrong. |
| 2 | Not sent: bad command line. |
| 3 | Not sent: a link in the text, or the very same text, was already posted. |
| 4 | **Sent**, but storing it failed. The link is still printed; don't send it again. |
| 5 | Unknown: the connection failed mid-request, so the message may or may not be there. Check the topic before retrying. |
| 6 | Not sent: a `#`-marked link (a design reference) in a post for a tier topic. |
| 7 | Not sent: a link in the text was archived by an admin. |

A rate limit (HTTP 429) is waited out and retried; nothing else is retried, so one run never
posts twice.

### Many messages at once (`--batch`)

```bash
links-watcher post --batch PATH [--start N] [--dry-run]     # PATH "-" reads stdin
```

One process, one connection, any number of messages. The batch is a JSON array, or one JSON
object per line:

```json
{"tier": 1, "text": "First post https://example.com/a #news"}
{"topic": 204, "text": "Second post\nNote: read this first", "allow_duplicate": true}
```

Each item needs `text` and `tier` or `topic`, and may set `allow_duplicate`,
`allow_design_reference` and `allow_archived` (the same flags on the command line hold for
every item). Any other key is an error.

1. **Every item is checked first**, exactly like a single post, and also against the items
   before it in the batch (the same link twice, the same text twice to one topic). If any item
   fails, each failure is listed, **nothing is sent**, and the exit code is the first failing
   item's.
2. Then the items are sent in order, 3 seconds apart (Telegram allows a bot about 20 messages a
   minute in one group; a 429 is still waited out). Each message's link is printed on stdout
   the moment it is out, so stdout always holds exactly what was sent.
3. **The first failure stops the batch.** stderr then says which items were sent, what happened
   to the failing one (not sent, sent but not stored, or unknown), which were never tried, and
   the `--start N` to rerun with. `--start N` skips the items before N.

A rerun does not post twice: what already went out is in the database, so running the same
batch again without `--start` fails the checks (repeated link, or same text) and sends nothing.
Only items that set `allow_duplicate` are not protected this way; use `--start` for those.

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
- A batch goes the same way, in one connection:
  `fly ssh console -a links-watcher -C "links-watcher post --batch -" < batch.jsonl`
- `fly ssh console` turns every failure into its own exit code 1. The real code is in its last
  stderr line (`Error: ssh shell: Process exited with status 3`), after the `post: error: ...`
  line. stdout stays clean: on success it is the link line and nothing else.
- The image must contain this command, i.e. be deployed from a version that has it.

## Managing posts (`links-watcher edit`, `show`, `delete`, ...)

The same program edits, deletes, archives and looks up posts. These commands run beside the live
bot, on its database, and are run the same way as `post` (locally, or through `fly ssh console
-C "links-watcher ..."`). Each one explains itself with `-h`.

```bash
links-watcher edit MESSAGE --text-file PATH [--dry-run] [--allow-duplicate] [--allow-design-reference] [--allow-archived]
links-watcher edit --batch PATH [--dry-run]
links-watcher show MESSAGE [MESSAGE ...]
links-watcher delete MESSAGE [MESSAGE ...]
links-watcher move MESSAGE [MESSAGE ...] --tier {1,2,3} [--dry-run] [--allow-duplicate] [--allow-design-reference] [--allow-archived]
links-watcher move MESSAGE [MESSAGE ...] --topic ID
links-watcher archive MESSAGE [MESSAGE ...] [--reason TEXT]
links-watcher unarchive LINK [LINK ...]
links-watcher check MESSAGE [MESSAGE ...]
links-watcher check --all
links-watcher find --link URL
links-watcher find --tag TAG
links-watcher find --tags
links-watcher dead MESSAGE [MESSAGE ...] --since YYYY-MM-DD [--dry-run]
links-watcher dead --list
links-watcher alive MESSAGE [MESSAGE ...] [--dry-run]
links-watcher relate LINK LINK --kind {alternative,complement,related} [--change] [--dry-run]
links-watcher relate --batch PATH [--change] [--dry-run]
links-watcher unrelate LINK LINK [--dry-run]
links-watcher relations [LINK ...]
links-watcher relations-write MESSAGE [MESSAGE ...] [--force] [--dry-run]
links-watcher relations-write --all [--force] [--dry-run]
links-watcher relations-check [--db PATH] [--chat ID]
```

`MESSAGE` is a message id or a link to the message (`https://t.me/c/<chat>/<topic>/<id>`, as
`post` prints it). A link into another chat is refused.

- **`edit`** replaces the text of a message the bot sent. The text is treated like a new post's
  (plain text, `Note:` lines in bold), and the checks of `post` apply to **what the edit
  adds**: a link the message already held is never a reason to refuse. Telegram does not tell a
  bot about its own edits, so the command stores the message's links and hashtags again itself,
  keeps the new text, and updates the replies on later posts that pointed at a link the edit took
  away. Telegram's *message is not modified* counts as done and is still stored, so an edit can
  always be run again. `--dry-run` shows the hashtags and links added and removed. `--batch`
  takes items of `{"message": ID or link, "text": "..."}` plus the allow flags: all are checked
  first, then edited in order, stopping at the first failure; the same batch can simply be rerun.
- **`show`** prints the kept text of a message, and nothing else, so it can be edited and fed
  back to `edit`. With several messages each text follows a `--- <link>` line. Only messages
  posted or edited through this program have one, and only since it started keeping texts.
- **`delete`** deletes posts and reports each on stdout as `deleted`, `gone` (it was already
  deleted) or `refused`. Deleted and gone posts are forgotten the way the bot forgets a post it
  finds deleted: out of the database, the replies that hung on them removed, replies on later
  copies re-pointed. **Telegram refuses to delete posts older than 48 hours** (*Message can't
  be deleted*), even with the Delete messages right. Those stay in the database, their links
  are listed on stderr for someone to delete by hand, and the exit code is 8. Afterwards run
  `check` on them.
- **`move`** takes posts to another topic (`--tier N`, or `--topic ID`, as for `post`). Telegram
  cannot move a message between topics, so a move is a copy and a removal, in this order:
  1. The post's kept text is sent to the target topic as a new message, formatted as `post`
     formats it, and recorded.
  2. Only once that copy is sent and recorded, the original is deleted.
  3. If Telegram refuses the deletion (a bot cannot delete a message older than 48 hours, but
     it can edit its own at any age), the original is edited into a one-line note, `Moved to
     tier 2: <link to the new message>`, with no hashtags and none of the post's links.

  Either way the original is forgotten in the database as `delete` forgets a post, so it is no
  duplicate and counts under no hashtag. stdout holds one line per post: `moved`, the old link,
  the new link, and `deleted` or `note`.

  - **Refused, with nothing changed:** a post with no kept text (one written by hand, or sent
    before texts were kept), and a post that is already in the target topic. With several posts,
    nothing is moved if one of them is refused.
  - **The checks of `post` apply** to the target topic: a link another post holds (exit code
    3), a `#`-marked link for a tier topic (6), an archived link (7), with the same `--allow-...`
    flags. The post being moved is not a duplicate of itself.
  - **Running it again is safe.** Each step is written down (table `moves`) before the next one
    starts, and the record is kept. The same command, run again after a dropped connection or
    any other failure, never sends a second copy: it finishes the removal, and for a move that is
    complete it prints the same result line again. When the copy is out but the original is
    still there, stdout says `copied`, both links, and `original-remains`.
  - **One case needs a person.** If the connection fails while the copy itself is being sent,
    nobody can know whether it arrived (exit code 5). Run again, the command sends nothing and
    asks: look at the topic, then run it with `--copy-at <link of the copy>` if the copy is
    there, or with `--resend` if it is not.
  - If Telegram refuses both the deletion and the note, the copy stays, the original is left
    as it is and still known, and the exit code is 8: delete it by hand and run the command again.
  - A reply the bot gave to a later post that repeated one of the moved post's links is removed:
    the moved post is now the newer of the two.
- **`archive`** does what [`/archive`](#archiving-links-archive) does: the post's links are
  recorded as archived (with `--reason`), the post leaves the live data, then it is deleted.
  stdout says `archived`, or `archived-not-deleted` when Telegram refuses the deletion: the
  links **stay archived**, and the post has to be deleted by hand (exit code 8). The post must
  hold a stored link and must not be in an ignored topic. The post's text goes into the archive
  record if this program posted it; for other posts only the links are known.
- **`unarchive`** does what `/unarchive` does, for any spelling of the link, and prints
  `unarchived`, `not-archived` or `not-a-link` for each.
- **`dead`** marks posts whose page is gone, `--since` the day it was found so (`YYYY-MM-DD`; a
  day that does not exist, or one in the future, is refused with nothing changed). A post the bot
  sent is **edited**: its title (without the score) and its first address are struck through, and
  a line goes under the last address; further addresses stay as they are:

  ```
  ~~Title~~ — 4/5
  ~~https://example.com/page~~
  **Dead link** since 27 December 2026.

  (description, Note and hashtags exactly as before)
  ```

  A post without a score is struck whole on its first line; a post whose title is its address is
  struck once, and the line goes under it; when the real address stands on the line below such a
  title (`Example.io` over `https://example.io/`), both are struck. Like `Note:` lines, this is formatting by message
  entity, not Markdown. A message the bot did **not** send (one a person wrote: the database
  holds only its links, no text) cannot be edited, so the bot answers it with a silent reply,
  `Dead link since 27 December 2026.`, in the same topic and remembers the reply's id. The reply
  holds no link and no hashtag, so it is no duplicate and turns up under no tag.
  - **The kept text stays the unmarked text.** The mark is a record of its own (table
    `dead_links`: the message, the day, the reply's id), so `show`, `find`, hashtags, stored
    links, the duplicate check and the archive work as before, and anything reading the kept text
    sees no difference. `show` says on stderr that a post is marked, and `find` adds `dead:<day>`
    as a last field to a marked post's line.
  - **The mark survives what else the commands do.** `edit` sends the new text with the mark on
    it; `move` sends the copy with the mark and marks the copy; `delete`, `archive` and `check`
    (when it finds the post gone) forget the mark, and delete the reply under a hand-written
    message where Telegram allows it (a reply older than 48 hours stays).
  - **A post that would pass Telegram's 4096 characters with the added line is refused**, by
    `dead`, `edit` and `move`, with nothing changed.
  - Marking again with the **same day** changes nothing and says so; with another day it updates
    the line. `--dry-run` runs every check and shows the text that would be sent (and how it is
    formatted) on stderr, changing nothing. Several messages are checked first, then marked one
    by one, as for `edit --batch`: if one stops, the same command can be run again.
  - **Running it again is safe.** The post is edited first and recorded after; if Telegram
    changed it but recording failed, the exit code is 4 and the same command puts it right.
    For a hand-written message the pending reply is written down before it is sent. If the
    connection fails while it is being sent, nobody knows whether it went out (exit code 5): the
    rerun stops and asks you to look under the message, then run it with `--reply-at <the
    reply>` if it is there, or `--resend` if it is not.
- **`dead --list`** only reads, and needs no token: one line per marked post, tab-separated,
  the oldest day first: message id, topic id (or `general`), day, first address, and the reply's
  id if there is one. The address is the one the post shows under its title, not a title that merely
  looks like one.
- **`alive`** takes the mark off. A post the bot sent goes back to exactly what it was (the text
  and `Note:` bold it had when posted). For a hand-written message the reply is deleted; if
  Telegram refuses (older than about 48 hours), the reply is edited to `This link works again.`,
  the mark is forgotten, and the exit code is 8 so that somebody can delete it by hand. stdout
  says `alive` with `restored`, `reply-deleted`, `reply-gone` or `reply-edited`, or `not-marked`
  (nothing to do); `refused` (and the mark kept) if the reply could neither be deleted nor edited.
- **`check`** confirms that posts still exist, with the bot's own method (clearing a reaction,
  invisible to people), and forgets the ones that are gone, so nobody needs `/scan_everything`
  after deleting by hand. stdout says `exists` or `gone` for each. `--all` goes through every
  stored post, 3 seconds apart like the bot's full scan, so it is slow. If Telegram gives no
  clear answer the post is kept.
- **`relate`**, **`unrelate`**, **`relations`**, **`relations-write`** and **`relations-check`**
  make links point to each other: see [Links that point to each other](#links-that-point-to-each-other-links-watcher-relate).
- **`find`** only reads, and needs no token. `--link` finds the posts holding a link, compared
  by the [usual rules](#how-links-are-compared); `--tag` the posts using a hashtag; `--tags`
  lists every hashtag used in the topics with its post count. Each post is one line: its link,
  `topic=<id>` (or `general`), `tags=...`, and a state: `live`, `live+archived-link` (a live
  post holding a link that is archived now), or `archived:<date>` for the archived post of a
  link. Ignored topics are left out, as everywhere.

**Output.** As for `post`: stdout holds only results, one line per post, fields separated by a
tab (`deleted<TAB>https://t.me/c/...`), printed as each one is done. Everything else goes to
stderr, prefixed with the command's name. The token never appears in either.

| Exit code | Meaning |
|---|---|
| 0 | Done. For `find` and `check`: whatever was found. |
| 1 | Not done: Telegram refused, a post is not known, or the configuration is wrong. |
| 2 | Bad command line. |
| 3, 6, 7 | `edit` or `move` not made: a link that is already posted (3), `#`-marked in a tier topic (6), or archived (7). For `edit` only the links the new text adds count. |
| 4 | Done at Telegram, but storing it failed. For `edit`, `move`, `dead` and `alive`: run the same command again. |
| 5 | Unknown: the connection failed mid-request. stdout shows what was done before it. |
| 8 | Telegram refused to delete at least one post: delete it by hand, then `check` it (after `move`: run the same `move` again). After `alive`: the reply under a hand-written message is too old to delete; it now says the link works again, delete it by hand. |
| 9 | `relate`, `unrelate`, `relations-write`: the relations are recorded, but Telegram refused to write the lines of at least one post (stdout says `refused` for it). Run `links-watcher relations-write --all`. |

**Beside the running bot.** The bot and these commands share one SQLite file. It is in WAL
mode, every change is one short transaction, and a writer waits (up to 30 seconds) for the
other's transaction instead of failing, so they can run at the same time. The tables of kept
texts (`posts`), of moves (`moves`), of dead-link marks (`dead_links`) and of relations (`relations`,
`relation_lines`) are added to an existing database the first time a new
version opens it; nothing else in it changes.

## Links that point to each other (`links-watcher relate`)

One link of the dictionary can point to another, in one of three ways:

| Kind | Meaning | Example |
|---|---|---|
| `alternative` | They compete, you would pick one. | Paddle / Polar |
| `complement` | They work well together. | yabai / SketchyBar |
| `related` | Close by, neither of the two. | FFmpeg / HandBrake |

```bash
links-watcher relate paddle.com polar.sh --kind alternative
links-watcher relate paddle.com polar.sh --kind related --change     # the pair had another kind
links-watcher relate --batch pairs.jsonl --dry-run
links-watcher unrelate paddle.com polar.sh
links-watcher relations                  # every relation
links-watcher relations tauri.app        # those of one link
links-watcher relations-write --all      # write the lines of every post anew from the database
links-watcher relations-check            # read-only: show that such lines leave every post readable
```

`LINK` is a link in any spelling, compared [as everywhere else](#how-links-are-compared), or a
post (its message id or its `https://t.me/c/...` link), which stands for the address under the
post's title.

**The rules.**

- A relation is set once and holds in both directions: `relate A B` and `relate B A` are the
  same, and one row in the database holds both.
- Two links have at most one relation. Setting a second kind on a pair is refused, naming the
  kind that stands; `--change` (in a batch: `"change": true`) replaces it.
- Both ends must be kept links: links that a post in the topics holds (not General, not an
  ignored topic). An unknown one, an archived one, or a link with itself is refused, saying which.
- Nothing is worked out. A-B and B-C never make A-C, and shared hashtags make nothing.
- A relation belongs to the **address**, in the form the duplicate check uses, never to a message.
  Moving a post to another tier keeps it. So does replacing the address with `edit`: when an edit
  takes one link out of a post and puts one new link in, the relations go to the new address (the
  command says so). An edit that changes several links at once leaves the relations with the old
  address and warns.
- A link that is archived or deleted keeps its relations, but they stop showing on the other
  ends. They show again when the link is posted again. A post marked as a
  [dead link](#managing-posts-links-watcher-edit-show-delete-) stays shown, its name struck through.

**In the post.** A post whose link has relations carries one line for each kind that has any,
under everything else, after one empty line. Each name is a link to that post in the group:

```
Paddle — 4/5
https://paddle.com

Merchant of record for software.

Note: takes a cut of every sale
#payments

⚖️ Alternative: Polar
🧩 Works with: Stripe Tax · Zed
📎 Related: Lemon Squeezy
```

- A link with no relations has no such line, and its post stays as it is to the letter. Taking
  the last relation away puts the post back to exactly what it was.
- The names are the other posts' titles, in alphabetical order (for a post nobody posted from
  the command line: its address). They are links by message entity, like the bold `Note:` line,
  so the text stays plain.
- **The kept text stays the text without the lines**, as with the dead-link mark: `show`, `find`,
  the hashtags, the stored links, the duplicate check and the archive see no difference, and
  `edit`, `move`, `dead` and `alive` send a post with its lines under it.
- **The bot never takes these lines for links somebody posted.** A line is recognised by its
  label and its links to messages, and everything inside it (the links to other posts, a name that
  looks like a domain, a `#` in a name) is left out wherever a message is read: by the commands
  when Telegram returns the edited post, by the live bot, and by the import of a chat export. A
  line somebody types, such as `Related: example.com`, holds no link to a message and counts as
  before.
- **A post near Telegram's limit of 4096 characters is never shortened for these lines.** The
  lines get the room the post leaves. If a line does not fit, its last names are left out and it
  ends in `and 2 more`; if not even one name fits, the line is left out. The command warns, the
  relation is recorded all the same, and the other end shows it in full.

**Adding, changing and removing.** The order is always the same: every pair is checked; the
relations are written to the database, all of them in one transaction; then each post that keeps
one of the links is edited, once. stdout holds one line per pair and then one per post,
tab-separated:

```
related	alternative	paddle.com	polar.sh
written	https://t.me/c/1234567890/101/11
written	https://t.me/c/1234567890/101/12
```

| First field | Meaning |
|---|---|
| `related`, `changed`, `unchanged` | The pair: recorded, changed to another kind (a last field says `was:<kind>`), or already there. |
| `unrelated`, `not-related` | `unrelate`: taken away, or there was nothing to take away. |
| `written`, `cleared` | The post was edited: it carries its lines now, or its last line was taken off. |
| `unchanged` | The post already read right; Telegram was not called. |
| `not-editable` | A post the bot did not send (one written by hand). The bot cannot edit it, so the relation is kept and shows on the other end only. Exit code 0: this is how it stays. |
| `refused` | Telegram refused the edit. The relation is recorded; exit code 9. |

- **The database is what counts.** A post that could not be written is named, with exit code 9
  (Telegram refused) or 5 (the connection failed, the run stops there). Running the same command
  again, or `relations-write --all`, writes what is missing and nothing else: the database
  remembers the lines each post was last given (table `relation_lines`), so a post that reads
  right is not edited twice.
- `--dry-run` runs every check and shows the lines each post would carry, changing nothing.

**Many pairs at once (`--batch`).** A JSON array, or one JSON object per line; `-` reads stdin:

```json
{"a": "paddle.com", "b": "polar.sh", "kind": "alternative"}
{"a": "tauri.app", "b": "vite.dev", "kind": "complement"}
{"a": 1234, "b": "https://t.me/c/1234567890/102/1300", "kind": "related", "change": true}
```

1. **Every pair is checked before anything is written.** One bad pair refuses the whole file:
   each failing item is listed with its number and its reason, and nothing changes. The same pair
   twice in one file is such a failure.
2. All relations are written in one transaction.
3. Each touched post is edited once, however many pairs touch it, 3 seconds apart (Telegram
   allows a bot about 20 messages a minute in one group; a 429 is waited out on top).
4. After a break, run the same file again. Pairs already recorded say `unchanged`, posts already
   written are skipped without a call, and the rest is done.

**Listing.** `relations` only reads and needs no token. One line per relation: the kind, the two
links, the post of each (or `-`), and `shown` or `hidden` (an end that no post keeps right now).

**Writing the lines anew (`relations-write`).** For an edit that failed on the way, and after
changing the look. It compares what each post should carry with what it was last given and edits
the posts that differ; `--force` edits a post that carries lines even if the database says it
reads right.
`--all` takes every post that keeps a related link or carries lines.

**What the other commands do.** `move` sends the copy with its lines and corrects the lines that
point at the moved post, whose number changed. `edit` keeps the lines, and writes the other ends
anew if the title changed. `delete`, `archive` and `check` take a post that is gone off the other
ends. `post` brings back the relations of a link that returns. `dead` and `alive` strike the name
on the other ends, or clear it. None of them fails because of this: a post whose lines could not
be rewritten is a warning with the command that puts it right. The live bot does the same when it
archives a post with `/archive`, finds a post deleted, or sees a related link posted again. A post
deleted by hand is noticed only when the bot next checks it (`/scan_everything`, a listing,
`links-watcher check`).

**The look** is in one place, `links_watcher/relmark.py`: the words, the marks and what stands
between two names (`LOOKS`, and `LOOK`, the one in use). Two looks are there, drawn side by side
on the same two posts in [`docs/relations-look.png`](docs/relations-look.png)
(`uv run python scripts/relations_picture.py --png` draws it again from the code). After changing
the look, `links-watcher relations-write --all` writes every post anew. Keep an old look in
`LOOKS`, or its labels in `PAST_LABELS`, so that posts still carrying it are read correctly.

**The check (`relations-check`).** Before anything goes live, this shows on the real posts that
the lines do no harm. For every kept post it puts lines of all three kinds under the text, naming
other kept posts (among them titles that Telegram could take for a link or a hashtag), and reads
the result back the way the program reads a message:

- the text without the lines is the text that was there, to the letter, so the title, score,
  addresses, description, `Note:` lines and hashtags are unchanged; the tier is the topic, which
  is not touched;
- the links and hashtags read from the post are the same as without the lines, so no address
  inside a line counts as a duplicate or as a new link;
- the post is not shortened; where it is too near the limit for every name, the line says
  `left-out=N`.

stdout has one line per post: `ok`, `FAIL` or `skipped` (a text with no link, or in General or
an ignored topic), then the link, `tier=N` and `lines=N` or the reason. The exit code is 1 if a
post failed. **It only reads**: the database is opened read-only, so SQLite itself refuses every
write and no table is added; no token is needed; nothing is sent. It runs on the live database,
or on a copy of it:

```bash
fly ssh console -a links-watcher -C "links-watcher relations-check"     # on the machine, once this version runs there
links-watcher relations-check --db /path/to/a/copy.db                    # anywhere, on a copy
```

A copy must be a whole one: the live file is in WAL mode, so take it with
`sqlite3 /data/links_watcher.db ".backup /tmp/copy.db"` rather than by copying the one file.
Without `ALLOWED_CHAT_IDS` in the environment the check reads every chat that has kept texts;
`TIER_TOPICS` and `IGNORED_TOPIC_IDS` are used if they are set.

## Old messages (`archive/`)

The Bot API can't fetch history, but the bot learns older messages from chat exports:

1. Telegram **Desktop** → open the group → ⋮ → *Export chat history* → untick all media,
   format **JSON**.
2. Put the export folder (the one containing `result.json`) into `archive/`, e.g.
   `archive/ChatExport_2026-11-02/result.json`. Several exports can sit side by side.
3. Restart the bot: on startup it imports every `archive/**/result.json` it hasn't seen
   (tracked by content hash; live-seen messages are never overwritten). On a fresh database
   it then background-scans for posts deleted since the export. `/scan_everything` repeats
   both steps on demand (its scan leaves General out).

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
