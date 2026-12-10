"""Publish a message into a forum topic as the bot, and record it in the database.

    links-watcher post --tier {1,2,3} --text-file PATH [--dry-run] [--allow-duplicate]
                       [--allow-design-reference] [--allow-archived]
    links-watcher post --topic ID --text-file -        # explicit topic, text from stdin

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

The text goes out as plain text (no parse_mode, so nothing in it ever needs escaping), with one
piece of formatting: a line starting with "Watch out:" is sent in bold, through a message entity.

Output: stdout carries one line and only on success, the t.me link of the new message. Everything
else goes to stderr. Exit codes:

    0  sent and recorded (or a clean --dry-run)
    1  not sent: Telegram refused it, or the configuration is wrong
    2  not sent: bad command line
    3  not sent: a link in the text was already posted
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
from collections.abc import Mapping
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from .checker import NO_REASON_TEXT, archive_date, marked_links, message_link, normalize_all
from .normalize import is_design_reference, with_design_mark
from .store import GENERAL_TOPIC_ID, MessageRef, Store

API_URL = "https://api.telegram.org/bot{token}/{method}"
MAX_TEXT_LEN = 4096  # Telegram's limit for one message, in UTF-16 code units
HTTP_TIMEOUT = 30.0
MAX_ATTEMPTS = 5  # sends tried while Telegram keeps answering 429
MAX_RETRY_WAIT = 300  # a longer flood wait is reported instead of slept through
TIERS = (1, 2, 3)

EXIT_OK, EXIT_ERROR, EXIT_DUPLICATE, EXIT_NOT_RECORDED, EXIT_UNKNOWN, EXIT_MARKED, EXIT_ARCHIVED = 0, 1, 3, 4, 5, 6, 7


class PostError(Exception):
    """Something stopped the post; ``code`` is the process exit code."""

    def __init__(self, message: str, code: int = EXIT_ERROR):
        super().__init__(message)
        self.code = code


def say(text: str) -> None:
    """Diagnostics go to stderr, so stdout holds nothing but the new message's link."""
    print(f"post: {text}", file=sys.stderr)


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
    """'1=17,2=9,3=24' -> {1: 17, 2: 9, 3: 24} (tier -> forum topic id)."""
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


def read_text(source: str) -> str:
    """The message text from a file, or stdin for '-'. Always UTF-8, whatever the locale is."""
    try:
        raw = sys.stdin.buffer.read() if source == "-" else Path(source).read_bytes()
    except OSError as err:
        raise PostError(f"cannot read the text file: {err.strerror or err}") from None
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise PostError("the text is not valid UTF-8") from None
    text = text.replace("\r\n", "\n").strip()  # Telegram trims the ends as well
    if not text:
        raise PostError("the text is empty")
    if (length := utf16_len(text)) > MAX_TEXT_LEN:
        raise PostError(f"the text is {length} characters; Telegram allows {MAX_TEXT_LEN} per message (not split)")
    return text


BOLD_PREFIX = "Watch out:"  # a line starting with this is sent in bold


def bold_entities(text: str) -> list[dict]:
    """A bold entity for every line of ``text`` that starts with "Watch out:" (indentation aside).

    Formatting by entity instead of by parse_mode keeps the text plain: no character in it can be
    taken for markup. Offsets and lengths are in UTF-16 code units, as the Bot API counts them,
    and cover the line without its surrounding whitespace.
    """
    entities: list[dict] = []
    offset = 0  # UTF-16 units before the current line
    for line in text.split("\n"):
        body = line.strip()
        if body.startswith(BOLD_PREFIX):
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
    """Links and hashtags of a Bot API message, from its entities (same rules as ``bot.extract``)."""
    data = (message.get("text") or "").encode("utf-16-le")  # entity offsets are UTF-16 code units
    urls: list[str] = []
    hashtags: list[str] = []
    for entity in sorted(message.get("entities") or [], key=lambda e: e["offset"]):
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


def new_hashtags(store: Store, chat_id: int, tags: list[str]) -> list[str]:
    """Tags no stored topic post uses yet (uses in General don't count, as for the bot)."""
    return [tag for tag in tags if not store.hashtag_candidates(chat_id, tag, 0, topics_only=True)]


def record(store: Store, chat_id: int, message: Mapping) -> int | None:
    """Store a message Telegram returned the way ``checker.handle`` stores an arriving one.

    Returns the topic id it was filed under. Like the bot, a message with no links or hashtags
    isn't stored.
    """
    message_id = int(message["message_id"])
    # message_thread_id is also set for plain reply chains, so only trust it in topics.
    thread_id = message.get("message_thread_id") if message.get("is_topic_message") else None
    keys, tags = normalize_all(*extract_from_message(message))
    if keys or tags:
        store.save_message(chat_id, message_id, thread_id, keys, tags, int(message.get("date") or time.time()))
    return thread_id


# --- Telegram ------------------------------------------------------------


def call_api(token: str, method: str, payload: dict) -> dict:
    """One Bot API call; returns the ``result``. Waits out 429s; never puts the token in an error.

    Only a 429 is retried: Telegram is then known not to have acted. A connection that fails
    mid-request is *not* retried, because the message may already have been posted.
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
                f"connection to Telegram failed ({reason}); the message may or may not have been posted",
                EXIT_UNKNOWN,
            ) from None
        try:
            answer = json.loads(raw)
        except ValueError:
            answer = None
        if not isinstance(answer, dict):
            answer = {}
        if answer.get("ok") and isinstance(answer.get("result"), dict):
            return answer["result"]
        description = str(answer.get("description") or f"HTTP {status}").replace(token, "<token>")
        if status == 429 or answer.get("error_code") == 429:
            wait = int((answer.get("parameters") or {}).get("retry_after") or 1)
            if wait > MAX_RETRY_WAIT:
                raise PostError(f"Telegram rate limit: retry after {wait}s (not sent)")
            if attempt < MAX_ATTEMPTS:
                say(f"rate limited by Telegram; retrying in {wait + 1}s (attempt {attempt}/{MAX_ATTEMPTS})")
                time.sleep(wait + 1)
                continue
            raise PostError(f"still rate limited by Telegram after {MAX_ATTEMPTS} attempts (not sent)")
        if status >= 500 or not answer:
            raise PostError(
                f"Telegram answered {description}; the message may or may not have been posted", EXIT_UNKNOWN
            )
        raise PostError(f"Telegram refused the message: {description}")
    raise AssertionError("unreachable")


def send_message(token: str, chat_id: int, topic: int, text: str, entities: list[dict] | None = None) -> dict:
    """Plain text (no parse_mode), no link preview, into ``topic``.

    ``entities`` add formatting on top (the bold lines). Telegram still finds the links and
    hashtags itself and returns them next to ours, so what gets recorded doesn't change.
    """
    payload: dict = {"chat_id": chat_id, "text": text, "link_preview_options": {"is_disabled": True}}
    if entities:
        payload["entities"] = entities
    if topic != GENERAL_TOPIC_ID:  # General has no thread id in the Bot API: leaving it out lands there
        payload["message_thread_id"] = topic
    message = call_api(token, "sendMessage", payload)
    if not isinstance(message.get("message_id"), int):
        raise PostError("Telegram's answer holds no message id; the message may or may not be posted", EXIT_UNKNOWN)
    return message


# --- the command ---------------------------------------------------------


_TOKEN_RE = re.compile(r"\d+:[\w\-]+")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="links-watcher post",
        description="Publish a plain-text message into a forum topic as the bot, and record it in the database.",
        epilog="stdout: the t.me link of the new message, on success only. "
        "Exit codes: 0 ok, 1 not sent, 2 bad usage, 3 duplicate link (not sent), "
        "4 sent but not recorded, 5 unknown whether sent, 6 #-marked link for a tier topic (not sent), "
        "7 archived link (not sent).",
    )
    parser.add_argument("--tier", type=int, choices=TIERS, help="post to this tier's topic (looked up in TIER_TOPICS)")
    parser.add_argument("--topic", type=int, metavar="ID", help="post to this forum topic id; overrides --tier")
    parser.add_argument("--text-file", required=True, metavar="PATH", help="UTF-8 file holding the text; - reads stdin")
    parser.add_argument("--dry-run", action="store_true", help="check everything, but send and record nothing")
    parser.add_argument(
        "--allow-duplicate", action="store_true", help="post even if a link in the text was already posted"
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
    token = config.get("BOT_TOKEN", "").strip()
    if not token:
        raise PostError("BOT_TOKEN is not set")
    if not _TOKEN_RE.fullmatch(token):  # also keeps odd characters out of the request URL
        raise PostError("BOT_TOKEN does not look like a bot token (expected 123456:ABC...)")
    chat_id = single_chat_id(config.get("ALLOWED_CHAT_IDS", ""))
    topic = resolve_topic(args.tier, args.topic, config)
    db_path = config.get("DB_PATH") or "data/links_watcher.db"
    # Opening a missing file would create an empty database: every duplicate check would pass,
    # and the message would be recorded where the bot never looks.
    if not os.path.isfile(db_path):
        raise PostError(f"no database at {db_path}; run this where the bot's database is (check DB_PATH)")
    text = read_text(args.text_file)

    ignored_topics = parse_ignored_topics(config.get("IGNORED_TOPIC_IDS", ""))
    store = Store(db_path, ignored_topics)
    try:
        say(f"database {db_path} ({len(store.all_message_ids(chat_id))} posts tracked for this chat)")
        keys, tags = normalize_all(*extract_from_text(text))
        # What the bot wouldn't check on arrival isn't checked here either.
        unchecked = topic == GENERAL_TOPIC_ID or store.is_ignored(topic)
        if unchecked:
            say(f"{'General' if topic == GENERAL_TOPIC_ID else 'an ignored topic'}: links and hashtags are not checked")
        copies = {} if unchecked else stored_copies(store, chat_id, keys)
        for key, refs in copies.items():
            kind = "design reference" if is_design_reference(key) else "link"
            say(f"{kind} already posted: {keys[key]}")
            for ref in refs:
                say(f"  earlier post: {message_link(chat_id, None, ref)}")
        # A design reference in a tier topic: the bot answers those with a warning when people post them.
        in_tier = not unchecked and is_tier_topic(topic, config)
        marks = marked_links(keys) if in_tier else {}
        for raw in marks.values():
            say(f'link ending in "#" (a design reference) in a post for a tier topic: {raw}')
        if marks and not args.allow_design_reference:
            raise PostError(
                f'refused, {len(marks)} link(s) ending in "#" do not belong in a tier topic; nothing sent '
                '(remove the "#", or --allow-design-reference overrides)',
                EXIT_MARKED,
            )
        # A link an admin archived: the bot answers those with a warning too.
        archived = {} if unchecked else store.archived_links(chat_id, keys)
        for key, entry in archived.items():
            reason = " ".join(entry.reason.split()) or NO_REASON_TEXT
            say(f"archived link: {keys[key]} (archived on {archive_date(entry.archived_at)}: {reason})")
        if archived and not args.allow_archived:
            raise PostError(
                f"refused, {len(archived)} link(s) were archived by an admin; nothing sent "
                "(--allow-archived overrides)",
                EXIT_ARCHIVED,
            )
        if copies and not args.allow_duplicate:
            raise PostError(
                f"refused, {len(copies)} link(s) already posted; nothing sent (--allow-duplicate overrides)",
                EXIT_DUPLICATE,
            )
        fresh = [] if unchecked else new_hashtags(store, chat_id, tags)
        marked = sum(map(is_design_reference, keys))
        say(f"links: {len(keys)} ({marked} of them #-marked design references, {len(copies)} already posted)")
        say(f"hashtags: {' '.join(tags) or 'none'}")
        say(f"new hashtags: {' '.join(fresh) or 'none'}")
        bold = bold_entities(text)
        for entity in bold:
            say(f"bold line: {entity_text(text, entity)}")
        if not bold:
            say(f'bold lines: none (no line starts with "{BOLD_PREFIX}")')

        where = "General" if topic == GENERAL_TOPIC_ID else f"topic {topic}"
        if args.dry_run:
            say(
                f"dry run: would send {utf16_len(text)} characters to {where}, {len(bold)} line(s) in bold; "
                "nothing sent, nothing recorded"
            )
            return EXIT_OK

        message = send_message(token, chat_id, topic, text, bold)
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
            say(f"warning: asked for {where}, but Telegram filed the message under topic {thread_id}")
        # Telegram's own link detection is what got recorded; say so if it saw a repeat we didn't.
        with contextlib.suppress(sqlite3.Error):
            late = {} if unchecked else stored_copies(store, chat_id, normalize_all(*extract_from_message(message))[0])
            for key, refs in late.items():
                if key not in keys and len(refs) > 1:
                    say(f"warning: the sent message repeats a link not spotted before sending: {key}")
        if bold and not any(entity.get("type") == "bold" for entity in message.get("entities") or []):
            say("warning: Telegram did not keep the bold formatting of the message")
        with contextlib.suppress(sqlite3.Error):
            sent_keys = normalize_all(*extract_from_message(message))[0]
            for key in {} if unchecked else store.archived_links(chat_id, sent_keys):
                if key not in archived:
                    say(f"warning: the sent message holds an archived link not spotted before sending: {key}")
        if in_tier:
            for key in marked_links(normalize_all(*extract_from_message(message))[0]):
                if key not in marks:
                    say(f'warning: the sent message holds a link ending in "#" not spotted before sending: {key}')
        say(f"sent to {where} and recorded as message {message_id}")
        print(message_link(chat_id, None, MessageRef(message_id, thread_id)), flush=True)
        return EXIT_OK
    finally:
        store.close()


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.tier is None and args.topic is None:
        parser.error("one of --tier or --topic is required")
    try:
        return run(args, load_config(os.environ))
    except PostError as err:
        say(f"error: {err}")
        return err.code
    except sqlite3.Error as err:  # only raised before sending; after it, run() handles database errors itself
        say(f"error: database problem ({err}); nothing sent")
        return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
