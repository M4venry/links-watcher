"""Publish a message into a forum topic as the bot, and record it in the database.

    links-watcher post --tier {1,2,3} --text-file PATH [--dry-run] [--allow-duplicate]
                       [--allow-design-reference] [--allow-archived]
    links-watcher post --topic ID --text-file -        # explicit topic, text from stdin
    links-watcher post --batch PATH [--start N] [--dry-run]   # many messages, one process

Bots never receive their own messages, so a message sent here is also stored exactly as if the
bot had seen it arrive: the listing commands and later repeated-link checks include it.

Before sending, the text's links are compared with the database. A link that is already stored
stops the post (exit 3) unless ``--allow-duplicate`` is given. The bot's own rules apply: posts in
General and in ignored topics don't count as copies, nothing is compared when posting *into* one
of those, and "#"-marked design references are only compared with each other.

A "#"-marked link aimed at a tier topic (a topic named in TIER_TOPICS) also stops the post
(exit 6): design references don't belong there, and the bot would answer such a message with a
warning. ``--allow-design-reference`` sends it anyway.

A link an admin archived with /archive stops the post as well (exit 7), with the date and the
reason of the archiving. ``--allow-archived`` sends it anyway.

The text of every message sent is kept in the database (``links-watcher show`` prints it). A text
that was already posted to the same topic stops the post like a repeated link does (exit 3,
``--allow-duplicate``): a command run twice by mistake does not post twice.

``--batch`` reads many messages (a JSON array, or one JSON object per line) and sends them from
one process. Every item is checked first, and nothing is sent unless all of them pass. Sending is
paced to Telegram's limit for one group, each link is printed the moment its message is out, and
the first failure stops the batch with a line saying where to pick up (``--start N``).

The text goes out as plain text (no parse_mode, so nothing in it ever needs escaping), with one
piece of formatting: a line starting with "Note:" (or "Watch out:", the older wording) is sent in
bold, through a message entity.

Output: stdout carries one line per message sent and nothing else, the t.me link of the new
message. Everything else goes to stderr. Exit codes:

    0  sent and recorded (or a clean --dry-run)
    1  not sent: Telegram refused it, or the configuration is wrong
    2  not sent: bad command line
    3  not sent: a link in the text, or the very same text, was already posted
    4  SENT, but recording it in the database failed
    5  unknown: the connection failed mid-request, the message may or may not be there
    6  not sent: a "#"-marked link (a design reference) in a post for a tier topic
    7  not sent: a link in the text was archived by an admin

Configuration comes from the environment, the same variables the bot uses (BOT_TOKEN,
ALLOWED_CHAT_IDS, DB_PATH, IGNORED_TOPIC_IDS) plus TIER_TOPICS. A ``.env`` file in the current folder fills in
whatever the environment doesn't set.

Deliberately uses only the standard library for HTTP: this runs next to the live bot on a small
machine, and must not need python-telegram-bot's import cost or an event loop.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import sqlite3
import sys
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from . import relmark
from .checker import NO_REASON_TEXT, archive_date, marked_links, message_link, normalize_all
from .normalize import is_design_reference, with_design_mark
from .store import GENERAL_TOPIC_ID, MessageRef, Store

API_URL = "https://api.telegram.org/bot{token}/{method}"
MAX_TEXT_LEN = 4096  # Telegram's limit for one message, in UTF-16 code units
HTTP_TIMEOUT = 30.0
MAX_ATTEMPTS = 5  # sends tried while Telegram keeps answering 429
MAX_RETRY_WAIT = 300  # a longer flood wait is reported instead of slept through
# Telegram lets a bot send about 20 messages a minute into one group: a batch waits this long
# between two sends, and a 429 is still waited out on top of it.
BATCH_PAUSE = 3.0
TIERS = (1, 2, 3)

EXIT_OK, EXIT_ERROR, EXIT_DUPLICATE, EXIT_NOT_RECORDED, EXIT_UNKNOWN, EXIT_MARKED, EXIT_ARCHIVED = 0, 1, 3, 4, 5, 6, 7


class PostError(Exception):
    """Something stopped the post; ``code`` is the process exit code."""

    def __init__(self, message: str, code: int = EXIT_ERROR):
        super().__init__(message)
        self.code = code


class TelegramRefused(PostError):
    """Telegram answered a call with a clear no; ``description`` is the reason it gave."""

    def __init__(self, description: str):
        super().__init__(f"Telegram refused the message: {description}")
        self.description = description


_prog = "post"  # the command that is running, shown in front of every diagnostic


def set_prog(name: str) -> None:
    global _prog
    _prog = name


def say(text: str) -> None:
    """Diagnostics go to stderr, so stdout holds nothing but results (for post: the new link)."""
    print(f"{_prog}: {text}", file=sys.stderr)


# --- configuration -------------------------------------------------------


def read_env_file(path: str | Path) -> dict[str, str]:
    """KEY=VALUE pairs of a .env file ({} if there is none). Values are never logged."""
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except OSError:
        return {}
    values: dict[str, str] = {}
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.removeprefix("export ").split("=", 1)
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        else:
            value = re.split(r"\s+#", value, maxsplit=1)[0]  # trailing comment
        values[key.strip()] = value
    return values


def load_config(environ: Mapping[str, str], env_file: str | Path = ".env") -> dict[str, str]:
    """The environment, with a .env file filling in what it doesn't set."""
    return {**read_env_file(env_file), **environ}


def single_chat_id(raw: str) -> int:
    """ALLOWED_CHAT_IDS must name exactly one chat: that is where the message goes."""
    parts = [part for part in raw.replace(" ", "").split(",") if part]
    try:
        ids = sorted({int(part) for part in parts})
    except ValueError:
        raise PostError("ALLOWED_CHAT_IDS must be a comma-separated list of numeric chat ids") from None
    if len(ids) != 1:
        raise PostError(f"ALLOWED_CHAT_IDS must hold exactly one chat id to post to (it holds {len(ids)})")
    return ids[0]


def parse_ignored_topics(raw: str) -> set[int]:
    """IGNORED_TOPIC_IDS, as the bot reads it: comma-separated topic ids."""
    try:
        return {int(part) for part in raw.replace(" ", "").split(",") if part}
    except ValueError:
        raise PostError("IGNORED_TOPIC_IDS must be a comma-separated list of numeric topic ids") from None


def parse_tier_topics(raw: str) -> dict[int, int]:
    """'1=101,2=102,3=103' -> {1: 101, 2: 102, 3: 103} (tier -> forum topic id)."""
    topics: dict[int, int] = {}
    for part in (p for p in raw.replace(" ", "").split(",") if p):
        tier, sep, topic = part.partition("=")
        if not sep or not tier.isdigit() or not topic.isdigit():
            raise PostError(f"TIER_TOPICS entry {part!r} is not TIER=TOPIC_ID (expected e.g. 1=101,2=102,3=103)")
        if int(tier) not in TIERS:
            raise PostError(f"TIER_TOPICS names tier {tier}, but tiers are {', '.join(map(str, TIERS))}")
        topics[int(tier)] = int(topic)
    return topics


def is_tier_topic(topic: int, config: Mapping[str, str]) -> bool:
    """Is ``topic`` one of the TIER_TOPICS? (It may have been picked with --topic instead of --tier.)"""
    try:
        return topic in parse_tier_topics(config.get("TIER_TOPICS", "")).values()
    except PostError as err:  # only with --topic: --tier has already needed a valid value
        say(f"warning: {err}; cannot tell whether topic {topic} is a tier topic")
        return False


def resolve_topic(tier: int | None, topic: int | None, config: Mapping[str, str]) -> int:
    if topic is not None:  # the explicit override wins, and needs no TIER_TOPICS
        if topic < 1:
            raise PostError("--topic must be a positive topic id")
        return topic
    topics = parse_tier_topics(config.get("TIER_TOPICS", ""))
    if tier not in topics:
        raise PostError(f"TIER_TOPICS has no topic for tier {tier} (set it like 1=101,2=102,3=103, or use --topic)")
    return topics[tier]


# --- the text ------------------------------------------------------------


def utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def read_source(source: str, what: str = "text") -> str:
    """A file's content, or stdin's for '-'. Always UTF-8, whatever the locale is."""
    try:
        raw = sys.stdin.buffer.read() if source == "-" else Path(source).read_bytes()
    except OSError as err:
        raise PostError(f"cannot read the {what} file: {err.strerror or err}") from None
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise PostError(f"the {what} is not valid UTF-8") from None


def clean_text(text: str) -> str:
    """A message text as it will be sent; empty or too long is an error."""
    text = text.replace("\r\n", "\n").strip()  # Telegram trims the ends as well
    if not text:
        raise PostError("the text is empty")
    if (length := utf16_len(text)) > MAX_TEXT_LEN:
        raise PostError(f"the text is {length} characters; Telegram allows {MAX_TEXT_LEN} per message (not split)")
    return text


def read_text(source: str) -> str:
    """The message text from a file, or stdin for '-'."""
    return clean_text(read_source(source))


ALLOW_FLAGS = ("allow_duplicate", "allow_design_reference", "allow_archived")


def read_batch(source: str, target_keys: tuple[str, ...] = ("tier", "topic")) -> list[dict]:
    """The items of a batch: a JSON array of objects, or one JSON object per line (JSON Lines).

    Each item holds ``text``, where it goes (``target_keys``: for a post ``tier`` or ``topic``),
    and optionally the allow flags as booleans. Anything else is an error, so that a misspelt key
    never passes for a default.
    """
    raw = read_source(source, "batch")
    try:
        if raw.lstrip().startswith("["):
            items = json.loads(raw)
        else:
            items = []
            for number, line in enumerate(raw.splitlines(), 1):
                if line.strip():
                    try:
                        items.append(json.loads(line))
                    except ValueError as err:
                        raise ValueError(f"line {number}: {err}") from None
    except ValueError as err:
        raise PostError(f"the batch is not valid JSON ({err}); expected an array of objects or one object per line")
    if not items:
        raise PostError("the batch holds no items")
    known = {*target_keys, "text", *ALLOW_FLAGS}
    for number, item in enumerate(items, 1):
        if not isinstance(item, dict):
            raise PostError(f"batch item {number} is not a JSON object")
        if unknown := sorted(set(item) - known):
            raise PostError(f"batch item {number} has unknown key(s) {', '.join(unknown)} (known: {', '.join(sorted(known))})")
        if not isinstance(item.get("text"), str):
            raise PostError(f'batch item {number} needs a "text" string')
        if not any(item.get(key) is not None for key in target_keys):
            raise PostError(f"batch item {number} needs {' or '.join(repr(key) for key in target_keys)}")
        for key in ("tier", "topic"):
            if key in target_keys and item.get(key) is not None and type(item[key]) is not int:
                raise PostError(f"batch item {number}: {key!r} must be a whole number")
        for flag in ALLOW_FLAGS:
            if not isinstance(item.get(flag, False), bool):
                raise PostError(f"batch item {number}: {flag!r} must be true or false")
    return items


# A line starting with one of these is sent in bold. "Note:" is the wording to use; "Watch out:"
# is the older one, kept so that earlier texts still come out bold when sent again.
BOLD_PREFIXES = ("Note:", "Watch out:")


def bold_entities(text: str) -> list[dict]:
    """A bold entity for every line of ``text`` that starts with a bold prefix (indentation aside).

    Formatting by entity instead of by parse_mode keeps the text plain: no character in it can be
    taken for markup. Offsets and lengths are in UTF-16 code units, as the Bot API counts them,
    and cover the line without its surrounding whitespace.
    """
    entities: list[dict] = []
    offset = 0  # UTF-16 units before the current line
    for line in text.split("\n"):
        body = line.strip()
        if body.startswith(BOLD_PREFIXES):
            indent = utf16_len(line[: len(line) - len(line.lstrip())])
            entities.append({"type": "bold", "offset": offset + indent, "length": utf16_len(body)})
        offset += utf16_len(line) + 1  # the line and its "\n"
    return entities


def entity_text(text: str, entity: Mapping) -> str:
    """The part of ``text`` an entity covers."""
    data = text.encode("utf-16-le")
    return data[entity["offset"] * 2 : (entity["offset"] + entity["length"]) * 2].decode("utf-16-le")


# Telegram decides what counts as a link only once the message is sent, so before sending this
# approximates it: anything with a scheme or "www.", and bare domains such as "example.com/a".
# Over-matching is harmless here - a false candidate only matters if that very key is stored.
_URL_RE = re.compile(
    r"""(?:https?://|www\.)[^\s<>"]+
      | (?<![\w@./:\-])(?:[a-z0-9](?:[a-z0-9\-]*[a-z0-9])?\.)+[a-z]{2,}(?::\d+)?(?:[/?#][^\s<>"]*)?""",
    re.IGNORECASE | re.VERBOSE,
)
_HASHTAG_RE = re.compile(r"(?<![\w#@&/])#\w+")
_BRACKETS = {")": "(", "]": "[", "}": "{"}


def _trim_url(url: str) -> str:
    """Drop the sentence punctuation that follows a link, keeping balanced brackets."""
    while url:
        last = url[-1]
        if last in ".,;:!?'\"»…" or (last in _BRACKETS and url.count(last) > url.count(_BRACKETS[last])):
            url = url[:-1]
        else:
            break
    return url


def url_spans(line: str) -> list[tuple[int, int]]:
    """Where the links of one line start and end (``extract_from_text``'s links, as positions)."""
    spans = []
    for match in _URL_RE.finditer(line):
        if url := _trim_url(match.group()):
            spans.append((match.start(), match.start() + len(url)))
    return spans


def extract_from_text(text: str) -> tuple[list[str], list[str]]:
    """Links and hashtags in plain text, as close to Telegram's own detection as a regex gets."""
    urls: list[str] = []

    def take(match: re.Match) -> str:
        if url := _trim_url(match.group()):
            urls.append(url)
        return " " * len(match.group())  # so a link's #fragment isn't read as a hashtag

    rest = _URL_RE.sub(take, text)
    hashtags = [tag for tag in _HASHTAG_RE.findall(rest) if not tag[1:].isdigit()]
    return urls, hashtags


def extract_from_message(message: Mapping) -> tuple[list[str], list[str]]:
    """Links and hashtags of a Bot API message, from its entities (same rules as ``bot.extract``).

    The lines of relations the bot wrote under a post are not the post's: the links to other posts
    in them, and anything Telegram may take for a link or a hashtag in a name, are left out.
    """
    text = message.get("text") or ""
    data = text.encode("utf-16-le")  # entity offsets are UTF-16 code units
    urls: list[str] = []
    hashtags: list[str] = []
    for entity in sorted(relmark.foreign(text, message.get("entities") or []), key=lambda e: e["offset"]):
        end = (entity["offset"] + entity["length"]) * 2
        chunk = data[entity["offset"] * 2 : end].decode("utf-16-le")
        if entity["type"] == "url":
            # Telegram leaves a lone "#" out of the link; it marks a design reference.
            urls.append(with_design_mark(chunk, data[end:].decode("utf-16-le")))
        elif entity["type"] == "text_link" and entity.get("url"):
            urls.append(entity["url"])
        elif entity["type"] == "hashtag":
            hashtags.append(chunk)
    return urls, hashtags


# --- the database --------------------------------------------------------

_ANY_MESSAGE = sys.maxsize  # "before this id" bound that matches every stored message


def stored_copies(store: Store, chat_id: int, keys: Mapping[str, str]) -> dict[str, list[MessageRef]]:
    """For each link already in the database: the topic posts holding it, oldest first.

    As for the bot, copies in General or in an ignored topic don't count (the target chat has
    topics, or there would be no topic to post to).
    """
    found = {key: store.link_candidates(chat_id, key, _ANY_MESSAGE, topics_only=True) for key in keys}
    return {key: refs for key, refs in found.items() if refs}


def new_hashtags(store: Store, chat_id: int, tags: list[str], other_than: int = 0) -> list[str]:
    """Tags no stored topic post uses yet (uses in General don't count, as for the bot).

    ``other_than``: a message being edited, whose own use of a tag doesn't make it known.
    """
    return [tag for tag in tags if not store.hashtag_candidates(chat_id, tag, other_than, topics_only=True)]


def record(store: Store, chat_id: int, message: Mapping, text: str | None = None) -> int | None:
    """Store a message Telegram returned the way ``checker.handle`` stores an arriving one.

    Returns the topic id it was filed under. Like the bot, a message with no links or hashtags
    isn't stored among the links and hashtags; its text is kept either way. ``text``: the text to keep
    when it is not the one Telegram returned (a post marked as a dead link is sent with one line more).
    """
    message_id = int(message["message_id"])
    # message_thread_id is also set for plain reply chains, so only trust it in topics.
    thread_id = message.get("message_thread_id") if message.get("is_topic_message") else None
    keys, tags = normalize_all(*extract_from_message(message))
    posted_at = int(message.get("date") or time.time())
    if keys or tags:
        store.save_message(chat_id, message_id, thread_id, keys, tags, posted_at)
    if isinstance(message.get("text"), str):  # the words too: the tables above hold only links and tags
        store.save_text(chat_id, message_id, thread_id, text if text is not None else message["text"], posted_at)
    return thread_id


# --- Telegram ------------------------------------------------------------


def call_api(
    token: str,
    method: str,
    payload: dict,
    *,
    unknown: str = "the message may or may not have been posted",
    undone: str = "not sent",
) -> Any:
    """One Bot API call; returns the ``result``. Waits out 429s; never puts the token in an error.

    Only a 429 is retried: Telegram is then known not to have acted. A connection that fails
    mid-request is *not* retried, because the message may already have been posted (``unknown``
    says that in the caller's words, ``undone`` what a call Telegram never acted on left undone).
    A clear refusal raises ``TelegramRefused``.
    """
    body = json.dumps(payload).encode()
    for attempt in range(1, MAX_ATTEMPTS + 1):
        request = Request(
            API_URL.format(token=token, method=method), data=body, headers={"Content-Type": "application/json"}
        )
        try:
            try:
                with urlopen(request, timeout=HTTP_TIMEOUT) as response:
                    status, raw = response.status, response.read()
            except HTTPError as err:  # Telegram answers errors with a JSON body too
                status, raw = err.code, err.read()
        except Exception as err:  # URLError, timeouts, TLS, resets... all of them may quote the URL
            reason = str(getattr(err, "reason", None) or err or type(err).__name__).replace(token, "<token>")
            raise PostError(
                f"connection to Telegram failed ({reason}); {unknown}",
                EXIT_UNKNOWN,
            ) from None
        try:
            answer = json.loads(raw)
        except ValueError:
            answer = None
        if not isinstance(answer, dict):
            answer = {}
        if answer.get("ok") is True and answer.get("result") is not None:
            return answer["result"]
        description = str(answer.get("description") or f"HTTP {status}").replace(token, "<token>")
        if status == 429 or answer.get("error_code") == 429:
            wait = int((answer.get("parameters") or {}).get("retry_after") or 1)
            if wait > MAX_RETRY_WAIT:
                raise PostError(f"Telegram rate limit: retry after {wait}s ({undone})")
            if attempt < MAX_ATTEMPTS:
                say(f"rate limited by Telegram; retrying in {wait + 1}s (attempt {attempt}/{MAX_ATTEMPTS})")
                time.sleep(wait + 1)
                continue
            raise PostError(f"still rate limited by Telegram after {MAX_ATTEMPTS} attempts ({undone})")
        if status >= 500 or not answer:
            raise PostError(f"Telegram answered {description}; {unknown}", EXIT_UNKNOWN)
        raise TelegramRefused(description)
    raise AssertionError("unreachable")


def send_message(
    token: str,
    chat_id: int,
    topic: int,
    text: str,
    entities: list[dict] | None = None,
    *,
    reply_to: int | None = None,
    silent: bool = False,
) -> dict:
    """Plain text (no parse_mode), no link preview, into ``topic``.

    ``entities`` add formatting on top (the bold lines). Telegram still finds the links and
    hashtags itself and returns them next to ours, so what gets recorded doesn't change.
    ``reply_to``: a message to answer; ``silent``: nobody is notified.
    """
    payload: dict = {"chat_id": chat_id, "text": text, "link_preview_options": {"is_disabled": True}}
    if entities:
        payload["entities"] = entities
    if reply_to is not None:
        payload["reply_parameters"] = {"message_id": reply_to}
    if silent:
        payload["disable_notification"] = True
    if topic != GENERAL_TOPIC_ID:  # General has no thread id in the Bot API: leaving it out lands there
        payload["message_thread_id"] = topic
    message = call_api(token, "sendMessage", payload)
    if not isinstance(message, dict) or not isinstance(message.get("message_id"), int):
        raise PostError("Telegram's answer holds no message id; the message may or may not be posted", EXIT_UNKNOWN)
    return message


# --- the command ---------------------------------------------------------


_TOKEN_RE = re.compile(r"\d+:[\w\-]+")


def bot_token(config: Mapping[str, str]) -> str:
    token = config.get("BOT_TOKEN", "").strip()
    if not token:
        raise PostError("BOT_TOKEN is not set")
    if not _TOKEN_RE.fullmatch(token):  # also keeps odd characters out of the request URL
        raise PostError("BOT_TOKEN does not look like a bot token (expected 123456:ABC...)")
    return token


def database_path(config: Mapping[str, str]) -> str:
    db_path = config.get("DB_PATH") or "data/links_watcher.db"
    # Opening a missing file would create an empty database: every duplicate check would pass,
    # and the message would be recorded where the bot never looks.
    if not os.path.isfile(db_path):
        raise PostError(f"no database at {db_path}; run this where the bot's database is (check DB_PATH)")
    return db_path


def open_store(config: Mapping[str, str], chat_id: int) -> Store:
    db_path = database_path(config)
    store = Store(db_path, parse_ignored_topics(config.get("IGNORED_TOPIC_IDS", "")))
    say(f"database {db_path} ({len(store.all_message_ids(chat_id))} posts tracked for this chat)")
    return store


@dataclass
class Checked:
    """A text that went through the checks made before sending (or before an edit)."""

    topic: int
    text: str
    keys: dict[str, str]  # its links, key -> as written
    tags: list[str]
    bold: list[dict]
    unchecked: bool  # for General or an ignored topic: nothing was compared
    in_tier: bool
    marks: dict[str, str]
    archived: dict
    error: PostError | None = None  # what refuses it, if anything does


def check_text(
    store: Store,
    chat_id: int,
    topic: int,
    text: str,
    config: Mapping[str, str],
    allow: Any,
    note: Callable[[str], None] = say,
    *,
    editing: int | None = None,
    ignoring: int | None = None,
) -> Checked:
    """Compare a text with the database and report what is found through ``note``.

    ``allow`` carries the three ``allow_*`` flags. Nothing is raised for a refusal: it is returned
    as ``error``, so a batch can look at every item before deciding.

    ``editing``: the message this text is about to replace. Like the bot on an edited message,
    only what the edit adds is checked; what the message already held is left alone.

    ``ignoring``: a message that does not count as an earlier copy of this text or of its links
    (the original of a post being moved). Everything else is checked as for a new post.
    """
    keys, tags = normalize_all(*extract_from_text(text))
    old_keys = store.message_links(chat_id, editing) if editing is not None else []
    old_tags = store.message_hashtags(chat_id, editing) if editing is not None else []
    added = {key: raw for key, raw in keys.items() if key not in old_keys}
    nothing = "nothing sent" if editing is None else "nothing changed"
    # What the bot wouldn't check on arrival isn't checked here either.
    unchecked = topic == GENERAL_TOPIC_ID or store.is_ignored(topic)
    if unchecked:
        note(f"{'General' if topic == GENERAL_TOPIC_ID else 'an ignored topic'}: links and hashtags are not checked")
    copies = {} if unchecked else stored_copies(store, chat_id, added)
    if ignoring is not None:
        copies = {key: [ref for ref in refs if ref.message_id != ignoring] for key, refs in copies.items()}
        copies = {key: refs for key, refs in copies.items() if refs}
    for key, refs in copies.items():
        kind = "design reference" if is_design_reference(key) else "link"
        note(f"{kind} already posted: {keys[key]}")
        for ref in refs:
            note(f"  earlier post: {message_link(chat_id, None, ref)}")
    # A design reference in a tier topic: the bot answers those with a warning when people post them.
    in_tier = not unchecked and is_tier_topic(topic, config)
    marks = marked_links(added) if in_tier else {}
    for raw in marks.values():
        note(f'link ending in "#" (a design reference) in a post for a tier topic: {raw}')
    # A link an admin archived: the bot answers those with a warning too.
    archived = {} if unchecked else store.archived_links(chat_id, added)
    for key, entry in archived.items():
        reason = " ".join(entry.reason.split()) or NO_REASON_TEXT
        note(f"archived link: {keys[key]} (archived on {archive_date(entry.archived_at)}: {reason})")
    # The very same text, already posted here from the command line: most likely a rerun.
    twins = store.posts_with_text(chat_id, topic, text) if editing is None else []
    twins = [ref for ref in twins if ref.message_id != ignoring]
    for ref in twins:
        note(f"the same text was already posted to this topic: {message_link(chat_id, None, ref)}")

    error = None
    if marks and not allow.allow_design_reference:
        error = PostError(
            f'refused, {len(marks)} link(s) ending in "#" do not belong in a tier topic; {nothing} '
            '(remove the "#", or --allow-design-reference overrides)',
            EXIT_MARKED,
        )
    elif archived and not allow.allow_archived:
        error = PostError(
            f"refused, {len(archived)} link(s) were archived by an admin; {nothing} (--allow-archived overrides)",
            EXIT_ARCHIVED,
        )
    elif copies and not allow.allow_duplicate:
        error = PostError(
            f"refused, {len(copies)} link(s) already posted; {nothing} (--allow-duplicate overrides)",
            EXIT_DUPLICATE,
        )
    elif twins and not allow.allow_duplicate:
        error = PostError(
            f"refused, this exact text was already posted to this topic; {nothing} (--allow-duplicate overrides)",
            EXIT_DUPLICATE,
        )
    bold = bold_entities(text)
    if error is None:
        fresh = [] if unchecked else new_hashtags(store, chat_id, tags, editing or ignoring or 0)
        marked = sum(map(is_design_reference, keys))
        note(f"links: {len(keys)} ({marked} of them #-marked design references, {len(copies)} already posted)")
        note(f"hashtags: {' '.join(tags) or 'none'}")
        note(f"new hashtags: {' '.join(fresh) or 'none'}")
        if editing is not None:
            note(f"hashtags added: {' '.join(tag for tag in tags if tag not in old_tags) or 'none'}")
            note(f"hashtags removed: {' '.join(tag for tag in old_tags if tag not in tags) or 'none'}")
            note(f"links added: {' '.join(added.values()) or 'none'}")
            note(f"links removed: {' '.join(key for key in old_keys if key not in keys) or 'none'}")
        for entity in bold:
            note(f"bold line: {entity_text(text, entity)}")
        if not bold:
            note(f'bold lines: none (no line starts with "{BOLD_PREFIXES[0]}")')
    return Checked(topic, text, keys, tags, bold, unchecked, in_tier, marks, archived, error)


def late_warnings(
    store: Store, chat_id: int, message: Mapping, checked: Checked, note: Callable[[str], None] = say
) -> None:
    """Telegram's own link detection is what got recorded; say so if it saw what the checks didn't."""
    sent_keys = normalize_all(*extract_from_message(message))[0]
    with contextlib.suppress(sqlite3.Error):
        late = {} if checked.unchecked else stored_copies(store, chat_id, sent_keys)
        for key, refs in late.items():
            if key not in checked.keys and len(refs) > 1:
                note(f"warning: the sent message repeats a link not spotted before sending: {key}")
    if checked.bold and not any(entity.get("type") == "bold" for entity in message.get("entities") or []):
        note("warning: Telegram did not keep the bold formatting of the message")
    with contextlib.suppress(sqlite3.Error):
        for key in {} if checked.unchecked else store.archived_links(chat_id, sent_keys):
            if key not in checked.archived and key not in checked.keys:
                note(f"warning: the sent message holds an archived link not spotted before sending: {key}")
    if checked.in_tier:
        for key in marked_links(sent_keys):
            if key not in checked.marks and key not in checked.keys:
                note(f'warning: the sent message holds a link ending in "#" not spotted before sending: {key}')


def deliver(
    store: Store, token: str, chat_id: int, checked: Checked, note: Callable[[str], None] = say
) -> None:
    """Send a checked text, record it, and print the new message's link on stdout."""
    topic = checked.topic
    where = "General" if topic == GENERAL_TOPIC_ID else f"topic {topic}"
    message = send_message(token, chat_id, topic, checked.text, checked.bold)
    # From here on the message is out: whatever happens, its link must reach stdout.
    message_id = int(message["message_id"])
    asked = None if topic == GENERAL_TOPIC_ID else topic
    try:
        thread_id = record(store, chat_id, message)
    except Exception as err:
        print(message_link(chat_id, None, MessageRef(message_id, asked)), flush=True)
        raise PostError(
            f"SENT as message {message_id}, but recording it failed ({type(err).__name__}: {err}); "
            "do not send it again",
            EXIT_NOT_RECORDED,
        ) from None
    if thread_id != asked:
        note(f"warning: asked for {where}, but Telegram filed the message under topic {thread_id}")
    late_warnings(store, chat_id, message, checked, note)
    note(f"sent to {where} and recorded as message {message_id}")
    print(message_link(chat_id, None, MessageRef(message_id, thread_id)), flush=True)
    # A link that had relations before it left the posts shows them again, here and on the other ends.
    from . import relations  # imported late: relations builds on this module

    relations.refresh_around(store, token, chat_id, message_id, note)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="links-watcher post",
        description="Publish a plain-text message into a forum topic as the bot, and record it in the database. "
        "With --batch: many messages from one process.",
        epilog="stdout: the t.me link of each new message, and nothing else. "
        "Exit codes: 0 ok, 1 not sent, 2 bad usage, 3 duplicate link or text (not sent), "
        "4 sent but not recorded, 5 unknown whether sent, 6 #-marked link for a tier topic (not sent), "
        "7 archived link (not sent). A batch stops at the first failure with that item's code.",
    )
    parser.add_argument("--tier", type=int, choices=TIERS, help="post to this tier's topic (looked up in TIER_TOPICS)")
    parser.add_argument("--topic", type=int, metavar="ID", help="post to this forum topic id; overrides --tier")
    parser.add_argument("--text-file", metavar="PATH", help="UTF-8 file holding the text; - reads stdin")
    parser.add_argument(
        "--batch",
        metavar="PATH",
        help="send many messages: a JSON array, or one JSON object per line, of "
        '{"tier": N or "topic": ID, "text": "...", "allow_duplicate": false, "allow_design_reference": false, '
        '"allow_archived": false}; - reads stdin',
    )
    parser.add_argument(
        "--start", type=int, default=1, metavar="N", help="with --batch: begin at item N (to pick up a stopped batch)"
    )
    parser.add_argument("--dry-run", action="store_true", help="check everything, but send and record nothing")
    parser.add_argument(
        "--allow-duplicate",
        action="store_true",
        help="post even if a link in the text, or the same text, was already posted",
    )
    parser.add_argument(
        "--allow-design-reference",
        action="store_true",
        help="post into a tier topic even if a link ends in a bare # (the mark of a design reference)",
    )
    parser.add_argument(
        "--allow-archived", action="store_true", help="post even if a link in the text was archived by an admin"
    )
    return parser


def run(args: argparse.Namespace, config: Mapping[str, str]) -> int:
    token = bot_token(config)
    chat_id = single_chat_id(config.get("ALLOWED_CHAT_IDS", ""))
    topic = resolve_topic(args.tier, args.topic, config)
    database_path(config)  # a missing database is reported before the text is read
    text = read_text(args.text_file)
    store = open_store(config, chat_id)
    try:
        checked = check_text(store, chat_id, topic, text, config, args)
        if checked.error is not None:
            raise checked.error
        if args.dry_run:
            where = "General" if topic == GENERAL_TOPIC_ID else f"topic {topic}"
            say(
                f"dry run: would send {utf16_len(text)} characters to {where}, {len(checked.bold)} line(s) in bold; "
                "nothing sent, nothing recorded"
            )
            return EXIT_OK
        deliver(store, token, chat_id, checked)
        return EXIT_OK
    finally:
        store.close()


def item_allow(item: Mapping, args: argparse.Namespace) -> argparse.Namespace:
    """A batch item's allow flags; one given on the command line holds for every item."""
    return argparse.Namespace(**{flag: bool(item.get(flag)) or getattr(args, flag) for flag in ALLOW_FLAGS})


def span(numbers: list[int]) -> str:
    """'none', 'item 3' or 'items 3-7' for a run of consecutive item numbers."""
    if not numbers:
        return "none"
    return f"item {numbers[0]}" if len(numbers) == 1 else f"items {numbers[0]}-{numbers[-1]}"


def report_stop(done: str, number: int, total: int, finished: list[int], code: int, resume: str | None) -> None:
    """After a batch stopped at item ``number``: what went out, what didn't, and how to go on."""
    say(f"batch stopped at item {number} of {total}")
    say(f"{done}: {span(finished)}" + (" (their links are on stdout)" if finished else ""))
    if code == EXIT_NOT_RECORDED:
        say(f"item {number}: {done.upper()} as well (its link is on stdout), but not recorded")
    elif code == EXIT_UNKNOWN:
        say(f"item {number}: UNKNOWN, it may or may not have gone through; look at the topic before going on")
    else:
        say(f"item {number}: not {done}")
    say(f"not attempted: {span(list(range(number + 1, total + 1)))}")
    if resume:
        say(resume)


def run_batch(args: argparse.Namespace, config: Mapping[str, str]) -> int:
    token = bot_token(config)
    chat_id = single_chat_id(config.get("ALLOWED_CHAT_IDS", ""))
    database_path(config)
    items = read_batch(args.batch)
    total = len(items)
    if not 1 <= args.start <= total:
        raise PostError(f"--start {args.start} is outside the batch (it holds {total} item(s))")
    store = open_store(config, chat_id)
    try:
        # First every item is checked, against the database and against the items before it.
        plans: list[tuple[int, Checked]] = []
        failed: list[tuple[int, PostError]] = []
        links: dict[str, int] = {}  # link key -> the first item holding it
        texts: dict[tuple[int, str], int] = {}
        for number, item in enumerate(items, 1):
            if number < args.start:
                continue

            def note(line: str, number: int = number) -> None:
                say(f"item {number}: {line}")

            allow = item_allow(item, args)
            try:
                topic = resolve_topic(item.get("tier"), item.get("topic"), config)
                checked = check_text(store, chat_id, topic, clean_text(item["text"]), config, allow, note)
                error = checked.error
                if error is None and not allow.allow_duplicate:
                    twin = texts.get((topic, checked.text))
                    shared = [] if checked.unchecked else [key for key in checked.keys if key in links]
                    if shared:
                        error = PostError(
                            f"refused, link already in item {links[shared[0]]} of this batch: "
                            f"{checked.keys[shared[0]]}; nothing sent (allow_duplicate overrides)",
                            EXIT_DUPLICATE,
                        )
                    elif twin:
                        error = PostError(
                            f"refused, same text and topic as item {twin} of this batch; nothing sent "
                            "(allow_duplicate overrides)",
                            EXIT_DUPLICATE,
                        )
            except PostError as err:
                error = err
            if error is not None:
                note(f"error: {error}")
                failed.append((number, error))
                continue
            if not checked.unchecked:
                for key in checked.keys:
                    links.setdefault(key, number)
            texts.setdefault((topic, checked.text), number)
            plans.append((number, checked))
        if failed:
            numbers = ", ".join(str(number) for number, _ in failed)
            raise PostError(
                f"{len(failed)} of {total} item(s) failed the checks (item {numbers}); nothing sent", failed[0][1].code
            )
        if args.dry_run:
            say(
                f"dry run: would send {len(plans)} message(s), about {int((len(plans) - 1) * BATCH_PAUSE)}s; "
                "nothing sent, nothing recorded"
            )
            return EXIT_OK

        sent: list[int] = []
        for number, checked in plans:
            if sent:
                time.sleep(BATCH_PAUSE)
            try:
                deliver(store, token, chat_id, checked, lambda line, number=number: say(f"item {number}: {line}"))
            except PostError as err:
                say(f"item {number}: error: {err}")
                if err.code == EXIT_NOT_RECORDED:
                    resume = None if number == total else f"to send the rest: rerun with --start {number + 1}"
                elif err.code == EXIT_UNKNOWN:
                    resume = f"to go on: rerun with --start {number} if it is not there, --start {number + 1} if it is"
                else:
                    resume = f"to send the rest: fix item {number}, then rerun with --start {number}"
                report_stop("sent", number, total, sent, err.code, resume)
                return err.code
            sent.append(number)
        say(f"batch done: {len(sent)} message(s) sent and recorded")
        return EXIT_OK
    finally:
        store.close()


def main(argv: list[str] | None = None) -> int:
    set_prog("post")
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.batch is not None:
        if args.tier is not None or args.topic is not None or args.text_file is not None:
            parser.error("--batch takes each item's tier or topic and text from the batch, not from the command line")
    elif args.text_file is None:
        parser.error("one of --text-file or --batch is required")
    elif args.tier is None and args.topic is None:
        parser.error("one of --tier or --topic is required")
    elif args.start != 1:
        parser.error("--start only goes with --batch")
    try:
        return (run_batch if args.batch is not None else run)(args, load_config(os.environ))
    except PostError as err:
        say(f"error: {err}")
        return err.code
    except sqlite3.Error as err:  # only raised before sending; after it, deliver() handles database errors itself
        say(f"error: database problem ({err}); nothing sent")
        return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
