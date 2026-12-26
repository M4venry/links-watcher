"""Manage the group's posts from the command line, next to ``links-watcher post``.

    links-watcher edit MESSAGE --text-file PATH [--dry-run] [--allow-duplicate]
                               [--allow-design-reference] [--allow-archived]
    links-watcher edit --batch PATH [--dry-run]
    links-watcher show MESSAGE [MESSAGE ...]
    links-watcher delete MESSAGE [MESSAGE ...]
    links-watcher move MESSAGE [MESSAGE ...] --tier N | --topic ID [--dry-run]    (see ``move``)
    links-watcher archive MESSAGE [MESSAGE ...] [--reason TEXT]
    links-watcher unarchive LINK [LINK ...]
    links-watcher check MESSAGE [MESSAGE ...] | --all
    links-watcher find --link URL | --tag TAG | --tags
    links-watcher dead MESSAGE [MESSAGE ...] --since YYYY-MM-DD [--dry-run] | --list    (see ``dead``)
    links-watcher alive MESSAGE [MESSAGE ...] [--dry-run]
    links-watcher relate LINK LINK --kind KIND [--change] [--dry-run] | --batch PATH    (see ``relate``)
    links-watcher unrelate LINK LINK [--dry-run]
    links-watcher relations [LINK ...]
    links-watcher relations-write MESSAGE [MESSAGE ...] | --all [--force] [--dry-run]
    links-watcher relations-check [--db PATH] [--chat ID]                              (see ``relcheck``)

MESSAGE is a message id, or a link to the message (``https://t.me/c/<chat>/<topic>/<id>``). A
link to another chat is refused.

These run beside the live bot, on the same database. Telegram never tells a bot about its own
edits or about deletions, so each command also brings the database in line with what it did,
through the bot's own code (``checker``): a deleted post is forgotten, and the warnings that hung
on it or pointed at it are removed or re-pointed.

Output follows ``post``: stdout holds results only, one line per post, tab-separated
(``deleted<TAB>link``); everything else goes to stderr. Exit codes:

    0  done (for find and check: whatever was found)
    1  not done: Telegram refused, a post is not known, or the configuration is wrong
    2  bad command line
    3  edit or move not made: a link the text adds (move: holds) is already in another post
    4  DONE at Telegram, but recording it in the database failed (run the same command again)
    5  unknown: the connection failed mid-request; stdout shows what was done before it
    6  edit or move not made: a "#"-marked link for a tier topic
    7  edit or move not made: a link archived by an admin
    8  Telegram refused to delete at least one post (move: or to turn it into a note): delete it by hand
       (alive: the reply under a message is too old to delete; it now says the link works again)
    9  relations recorded, but Telegram refused to write a post's lines: links-watcher relations-write

Like ``post``, this uses only the standard library for HTTP and never loads python-telegram-bot.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import re
import sqlite3
import sys
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from . import deadmark, post, relations
from .checker import (
    NO_REASON_TEXT,
    Checker,
    Incoming,
    archive_date,
    archive_post,
    message_link,
    normalize_all,
    says_message_missing,
    unarchive_links,
)
from .normalize import normalize_hashtag, normalize_url
from .post import (
    EXIT_ERROR,
    EXIT_NOT_RECORDED,
    EXIT_OK,
    EXIT_UNKNOWN,
    Checked,
    PostError,
    TelegramRefused,
    say,
)
from .store import GENERAL_TOPIC_ID, MessageRef

EXIT_BY_HAND = 8
# The existence check clears a reaction, and Telegram rate-limits reactions hard: the bot's own
# full scan leaves this long between two of them.
CHECK_PAUSE = 3.0
CALL_PAUSE = 1.0  # between two edits or two deletions
_ANY_MESSAGE = sys.maxsize


# --- Telegram ------------------------------------------------------------


def call_api(token: str, method: str, payload: dict, *, unknown: str = "it may or may not have been done"):
    """``post.call_api``, with errors worded for calls that send nothing."""
    return post.call_api(token, method, payload, unknown=unknown, undone="not done")


class HttpResponder:
    """The bot's ``Responder``, over plain HTTP: what ``checker`` needs to tidy up warnings.

    As in the bot, a warning that can't be edited or deleted is not an error: the answer is
    False and the caller copes. ``refusals`` keeps why a deletion failed, by message id.
    """

    def __init__(self, token: str):
        self.token = token
        self.refusals: dict[int, str] = {}

    async def message_exists(self, chat_id: int, message_id: int) -> bool:
        # The bot's method: the Bot API has no "get message", but clearing the bot's own
        # (non-existent) reaction is invisible to people and fails if the message is gone.
        try:
            call_api(
                self.token,
                "setMessageReaction",
                {"chat_id": chat_id, "message_id": message_id, "reaction": []},
                unknown="could not tell whether the post exists",
            )
            return True
        except TelegramRefused as err:
            if says_message_missing(err.description):
                return False
            if "reaction_empty" not in err.description.lower():  # that one means: found, nothing to clear
                say(f"existence check for message {message_id} inconclusive ({err.description}); assuming it exists")
            return True

    async def reply(self, text: str) -> int:
        raise RuntimeError("the command line never posts warnings")

    async def edit(self, chat_id: int, message_id: int, text: str) -> bool:
        payload = {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": text,
            "link_preview_options": {"is_disabled": True},
        }
        try:
            call_api(self.token, "editMessageText", payload)
            return True
        except TelegramRefused as err:
            return "not modified" in err.description.lower()
        except PostError as err:
            say(f"could not edit the bot's reply {message_id} ({err})")
            return False

    async def delete(self, chat_id: int, message_id: int) -> bool:
        try:
            call_api(self.token, "deleteMessage", {"chat_id": chat_id, "message_id": message_id})
            return True
        except TelegramRefused as err:
            self.refusals[message_id] = err.description
        except PostError as err:
            self.refusals[message_id] = str(err)
        return False


def why_refused(description: str) -> str:
    """Telegram's reason for not deleting, with what is known about the usual one."""
    if "can't be deleted" in description.lower():
        return f"{description} (Telegram does not let a bot delete a post older than 48 hours)"
    return description


# --- the session ---------------------------------------------------------

_REF_RE = re.compile(
    r"(?:https?://)?(?:www\.)?(?:t|telegram)\.me/(?:c/(?P<internal>\d+)|(?P<name>[A-Za-z]\w*))/"
    r"(?:(?P<topic>\d+)/)?(?P<id>\d+)/?(?:[?#].*)?",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Ref:
    """A message named on the command line; ``topic`` is the one its link showed, if any."""

    message_id: int
    topic: int | None = None


class Session:
    """The chat, the database and (unless ``online`` is off) the token of one command run."""

    def __init__(self, config: Mapping[str, str], *, online: bool = True):
        self.config = config
        self.token = post.bot_token(config) if online else ""
        self.chat_id = post.single_chat_id(config.get("ALLOWED_CHAT_IDS", ""))
        self.store = post.open_store(config, self.chat_id)
        self.responder = HttpResponder(self.token)
        self._chat: tuple[str | None, bool] | None = None

    def close(self) -> None:
        self.store.close()

    def chat(self) -> tuple[str | None, bool]:
        """(public username, has topics) of the chat, asked from Telegram once."""
        if self._chat is None:
            try:
                info = call_api(self.token, "getChat", {"chat_id": self.chat_id}, unknown="nothing was changed")
            except TelegramRefused as err:
                raise PostError(f"Telegram refused to show the chat: {err.description}; nothing was changed") from None
            self._chat = (info.get("username") or None, bool(info.get("is_forum")))
        return self._chat

    def checker(self) -> Checker:
        username, forum = self.chat()
        return Checker(self.store, self.responder, self.chat_id, username, forum=forum)

    def ref(self, word: str) -> Ref:
        """A message id or a t.me link, as a Ref. A link must point into this chat."""
        word = word.strip()
        if word.isdigit() and int(word) > 0:
            return Ref(int(word))
        match = _REF_RE.fullmatch(word)
        if match is None or int(match["id"]) < 1:
            raise PostError(f"{word!r} is neither a message id nor a link to a message")
        if match["internal"]:
            if message_link(self.chat_id, None, MessageRef(1)) != f"https://t.me/c/{match['internal']}/1":
                raise PostError(f"{word} points into another chat")
        elif not self.token:
            raise PostError(f"{word}: give the message id, or its https://t.me/c/... link")
        elif (self.chat()[0] or "").lower() != match["name"].lower():
            raise PostError(f"{word} points into another chat")
        return Ref(int(match["id"]), int(match["topic"]) if match["topic"] else None)

    def refs(self, words: list[str]) -> list[Ref]:
        """Every message named, each once, in the order given."""
        found: dict[int, Ref] = {}
        for word in words:
            ref = self.ref(word)
            found.setdefault(ref.message_id, ref)
        return list(found.values())

    def topic(self, ref: Ref) -> int | None:
        """The topic a message is in: what the database says, else what its link showed."""
        if self.store.has_message(self.chat_id, ref.message_id):
            return self.store.message_topic(self.chat_id, ref.message_id)
        kept = self.store.post(self.chat_id, ref.message_id)
        return kept.thread_id if kept else ref.topic

    def link(self, ref: Ref) -> str:
        topic = self.topic(ref)
        return message_link(self.chat_id, None, MessageRef(ref.message_id, None if topic == GENERAL_TOPIC_ID else topic))


def out(*fields: str) -> None:
    """One result line on stdout, at once: a later failure must not swallow it."""
    print("\t".join(fields), flush=True)


# --- edit ----------------------------------------------------------------


def record_edit(
    session: Session, ref: Ref, topic: int | None, text: str, message: Mapping | None, *, keep_text: bool = False
) -> None:
    """Store an edited message the way the bot stores an edit it is told about.

    ``message`` is what Telegram returned, or None when it answered "not modified": the text is
    then already there, and its links are read from the text itself. ``keep_text``: keep ``text``
    even though Telegram returned another (a post marked as dead has one line more there).
    """
    store, chat_id = session.store, session.chat_id
    if message is not None:
        urls, hashtags = post.extract_from_message(message)
        topic = message.get("message_thread_id") if message.get("is_topic_message") else None
        if not keep_text:
            text = message.get("text") or text
    else:
        urls, hashtags = post.extract_from_text(text)
    keys, tags = normalize_all(urls, hashtags)
    kept = store.post(chat_id, ref.message_id)
    posted_at = (
        store.message_created_at(chat_id, ref.message_id)
        or (kept.posted_at if kept else None)
        or int((message or {}).get("date") or time.time())
    )
    if keys or tags or store.has_message(chat_id, ref.message_id):
        store.save_message(chat_id, ref.message_id, topic, keys, tags, posted_at)
    store.save_text(chat_id, ref.message_id, topic, text, posted_at, int(time.time()))


def apply_edit(
    session: Session,
    ref: Ref,
    checked: Checked,
    note: Callable[[str], None],
    sent: deadmark.Rendered | None = None,
    lines: relations.Block | None = None,
) -> None:
    """Replace a message's text at Telegram, then record it and print its link."""
    store, chat_id = session.store, session.chat_id
    link = session.link(ref)  # worked out first: once the edit is made, it must reach stdout whatever happens
    around = relations.neighbours(store, chat_id, ref.message_id)  # the posts whose lines name this one
    # ``sent``: what goes out when it differs from the kept text (a dead-link mark, lines of relations).
    payload: dict = {
        "chat_id": chat_id,
        "message_id": ref.message_id,
        "text": sent.text if sent else checked.text,
        "link_preview_options": {"is_disabled": True},
    }
    if entities := sent.entities if sent else checked.bold:
        payload["entities"] = entities
    try:
        message = call_api(
            session.token, "editMessageText", payload, unknown="the post may or may not have been edited"
        )
    except TelegramRefused as err:
        if "not modified" not in err.description.lower():
            raise PostError(f"Telegram refused the edit: {err.description}; nothing changed") from None
        note("Telegram says the post already reads like this; recording it")
        message = None
    if not isinstance(message, dict):
        message = None
    before = store.message_links(chat_id, ref.message_id)
    topic = None if checked.topic == GENERAL_TOPIC_ID else checked.topic
    try:
        record_edit(session, ref, topic, checked.text, message, keep_text=sent is not None)
    except Exception as err:
        out(link)
        raise PostError(
            f"EDITED message {ref.message_id}, but recording it failed ({type(err).__name__}: {err}); "
            "run the same edit again to record it",
            EXIT_NOT_RECORDED,
        ) from None
    # A link the edit took away may leave the warnings of later posts pointing here.
    try:
        dropped = sorted(set(before) - set(store.message_links(chat_id, ref.message_id)))
        if sources := store.link_warning_sources(chat_id, dropped, ref.message_id):
            checker = session.checker()
            for source in sources:
                asyncio.run(checker.resync_link_warning(source))
    except (PostError, sqlite3.Error) as err:
        note(f"warning: edited and recorded, but replies pointing at a removed link were not updated ({err})")
    if message is not None:
        post.late_warnings(store, chat_id, message, checked, note)
    note(f"edited and recorded message {ref.message_id}")
    out(session.link(ref))
    # Relations are kept by address: a replaced address takes them along, and the other ends are
    # written anew (this post's name there is its title, which the edit may have changed).
    try:
        after = store.message_links(chat_id, ref.message_id)
        carry_relations(store, chat_id, [key for key in before if key not in after], [key for key in after if key not in before], note)
        if lines is not None:
            relations.remember(store, chat_id, ref.message_id, lines)
    except sqlite3.Error as err:
        note(f"warning: edited and recorded, but its relations were not looked at ({err})")
    relations.refresh_around(store, session.token, chat_id, ref.message_id, note, before=around)


def carry_relations(store, chat_id: int, dropped: list[str], added: list[str], note: Callable[[str], None]) -> None:
    """An edit took links away: the relations of a replaced address go to the new one.

    Only when the edit is plainly a replacement (one link gone, one new). Otherwise a relation of
    a link the post no longer holds stays on record, unseen, until that link is posted again.
    """
    graph = relations.Graph.load(store, chat_id)
    related = [key for key in dropped if graph.others(key)]
    if not related:
        return
    if len(dropped) == 1 and len(added) == 1 and not relations.holders(store, chat_id, dropped[0]):
        moved, left = store.rekey_relations(chat_id, dropped[0], added[0])
        note(f"the address was replaced: {moved} relation(s) of {dropped[0]} now belong to {added[0]}")
        if left:
            note(f"warning: {left} relation(s) stay with {dropped[0]}: {added[0]} already has one with the same link")
        return
    for key in related:
        if not relations.holders(store, chat_id, key):
            note(
                f"warning: {key} has {len(graph.others(key))} relation(s) and is in no post now; they are kept "
                "and show again when the link is posted (to move them: links-watcher relate ... and unrelate)"
            )


def cmd_edit(args: argparse.Namespace, config: Mapping[str, str]) -> int:
    single = args.batch is None
    session = Session(config)
    try:
        if single:
            items = [{"message": args.message, "text": post.read_source(args.text_file)}]
        else:
            items = post.read_batch(args.batch, ("message",))
            for number, item in enumerate(items, 1):
                if type(item["message"]) not in (str, int):
                    raise PostError(f'batch item {number}: "message" must be a message id or link')
        store, chat_id = session.store, session.chat_id
        plans: list[tuple[int, Ref, Checked, deadmark.Rendered | None, relations.Block]] = []
        failed: list[tuple[int, PostError]] = []
        seen: dict[int, int] = {}
        graph = relations.Graph.load(store, chat_id)
        for number, item in enumerate(items, 1):

            def note(line: str, number: int = number) -> None:
                say(line if single else f"item {number}: {line}")

            try:
                ref = session.ref(str(item["message"]))
                if ref.message_id in seen:
                    raise PostError(f"message {ref.message_id} is also edited by item {seen[ref.message_id]}")
                if store.is_archived_post(chat_id, ref.message_id) and not store.has_message(chat_id, ref.message_id):
                    raise PostError(f"message {ref.message_id} was archived; it is to be deleted, not edited")
                known = store.has_message(chat_id, ref.message_id) or store.post(chat_id, ref.message_id)
                if not known and ref.topic is None:
                    note("not in the database and no topic in its link: taken to be in General")
                text = post.clean_text(item["text"])
                topic = session.topic(ref) or GENERAL_TOPIC_ID
                allow = post.item_allow(item, args)
                checked = post.check_text(store, chat_id, topic, text, config, allow, note, editing=ref.message_id)
                if checked.error is not None:
                    raise checked.error
                # Refused here if the dead-link mark makes it too long; the lines of relations never do.
                sent, lines = relations.outgoing(store, chat_id, ref.message_id, text, graph)
                if deadmark.outgoing(store, chat_id, ref.message_id, text) != deadmark.plain(text):
                    note("the post is marked as a dead link: the mark goes on the new text")
                if lines.text:
                    note(f"the post has relations: its {lines.text.count(chr(10)) + 1} line(s) go under the new text")
                if lines.cut:
                    note(f"warning: {lines.cut} related name(s) are left out: the text is too near Telegram's limit")
                if sent == deadmark.plain(text):
                    sent = None
            except PostError as err:
                if single:
                    raise
                note(f"error: {err}")
                failed.append((number, err))
                continue
            seen[ref.message_id] = number
            plans.append((number, ref, checked, sent, lines))
        if failed:
            numbers = ", ".join(str(number) for number, _ in failed)
            raise PostError(
                f"{len(failed)} of {len(items)} item(s) failed the checks (item {numbers}); nothing changed",
                failed[0][1].code,
            )
        if args.dry_run:
            for _number, ref, _checked, sent, _lines in plans:
                if sent is not None:
                    say(f"dry run: {session.link(ref)} would be sent as:")
                    for line in deadmark.describe(sent):
                        say(line)
            say(f"dry run: would edit {len(plans)} message(s); nothing changed, nothing recorded")
            return EXIT_OK

        done: list[int] = []
        for number, ref, checked, sent, lines in plans:
            if done:
                time.sleep(CALL_PAUSE)

            def note(line: str, number: int = number) -> None:
                say(line if single else f"item {number}: {line}")

            try:
                apply_edit(session, ref, checked, note, sent, lines)
            except PostError as err:
                if single:
                    raise
                note(f"error: {err}")
                resume = "to go on: fix the problem and run the same batch again (an edit already made is kept as it is)"
                post.report_stop("edited", number, len(items), done, err.code, resume)
                return err.code
            done.append(number)
        return EXIT_OK
    finally:
        session.close()


# --- show ----------------------------------------------------------------


def cmd_show(args: argparse.Namespace, config: Mapping[str, str]) -> int:
    session = Session(config, online=False)
    try:
        refs = session.refs(args.messages)
        unknown = 0
        for ref in refs:
            kept = session.store.post(session.chat_id, ref.message_id)
            mark = session.store.dead(session.chat_id, ref.message_id)
            if mark is not None and not mark.sending:  # on stderr: stdout stays the kept text, as ever
                say(f"{session.link(ref)} is marked as a dead link since {deadmark.iso_text(mark.since)} ({mark.since})")
            if session.store.relation_lines(session.chat_id, ref.message_id):
                say(f"{session.link(ref)} carries lines of relations under this text (links-watcher relations {ref.message_id})")
            if kept is None:
                unknown += 1
                say(
                    f"error: no text kept for {session.link(ref)} (only messages posted or edited "
                    "from this command line have one)"
                )
                continue
            if len(refs) > 1:
                print(f"--- {session.link(ref)}")
            print(kept.text, flush=True)
        return EXIT_ERROR if unknown else EXIT_OK
    finally:
        session.close()


# --- delete, archive, unarchive, check -----------------------------------


def by_hand_summary(links: list[str]) -> None:
    if links:
        say(f"{len(links)} post(s) Telegram would not delete; delete them by hand:")
        for link in links:
            say(f"  {link}")
        say("then run: links-watcher check " + " ".join(links))


def cmd_delete(args: argparse.Namespace, config: Mapping[str, str]) -> int:
    session = Session(config)
    try:
        refs = session.refs(args.messages)
        checker = session.checker()
        by_hand: list[str] = []
        for position, ref in enumerate(refs):
            if position:
                time.sleep(CALL_PAUSE)
            link = session.link(ref)  # before forgetting: the topic comes from the database
            around = relations.neighbours(session.store, session.chat_id, ref.message_id)
            try:
                call_api(
                    session.token,
                    "deleteMessage",
                    {"chat_id": session.chat_id, "message_id": ref.message_id},
                    unknown=f"{link} may or may not have been deleted",
                )
                state = "deleted"
            except TelegramRefused as err:
                if says_message_missing(err.description):
                    state = "gone"
                    say(f"{link} was already gone")
                else:
                    state = "refused"
                    by_hand.append(link)
                    say(f"Telegram refused to delete {link}: {why_refused(err.description)}")
            out(state, link)
            if state != "refused":  # forgotten the way the bot forgets a post it finds deleted
                asyncio.run(checker.forget(ref.message_id))
                # Its relations stay on record; the other ends stop showing it.
                relations.refresh(session.store, session.token, session.chat_id, around)
        by_hand_summary(by_hand)
        return EXIT_BY_HAND if by_hand else EXIT_OK
    finally:
        session.close()


def cmd_archive(args: argparse.Namespace, config: Mapping[str, str]) -> int:
    session = Session(config)
    try:
        store, chat_id = session.store, session.chat_id
        refs = session.refs(args.messages)
        username, forum = session.chat()
        reason = " ".join(args.reason.split())
        errors = 0
        by_hand: list[str] = []
        for position, ref in enumerate(refs):
            if position:
                time.sleep(CALL_PAUSE)
            link = session.link(ref)
            links = store.message_raw_links(chat_id, ref.message_id)
            topic = store.message_topic(chat_id, ref.message_id)
            if not links:
                errors += 1
                if store.is_archived_post(chat_id, ref.message_id):
                    say(f"error: {link} is already archived (if the message is still there: links-watcher delete)")
                else:
                    say(f"error: {link} holds no stored link, so there is nothing to archive")
                continue
            if store.is_ignored(topic):
                errors += 1
                say(f"error: {link} is in an ignored topic; nothing is archived there")
                continue
            kept = store.post(chat_id, ref.message_id)
            if kept is None:
                say(f"note: the text of {link} is not kept (it was not posted from here); its links are recorded")
            incoming = Incoming(
                chat_id=chat_id,
                chat_username=username,
                message_id=ref.message_id,
                thread_id=topic,
                created_at=store.message_created_at(chat_id, ref.message_id) or int(time.time()),
                urls=list(links.values()),
                forum=forum,
            )
            around = relations.neighbours(store, chat_id, ref.message_id)
            result = asyncio.run(
                archive_post(store, session.responder, incoming, kept.text if kept else "", reason, int(time.time()))
            )
            if result is not None:  # its relations stay on record; the other ends stop showing it
                relations.refresh(store, session.token, chat_id, around)
            if result is None:  # its stored links no longer make a key
                errors += 1
                say(f"error: {link} holds no usable link, so there is nothing to archive")
                continue
            keys, deleted = result
            say(f"archived {len(keys)} link(s) of {link}: {reason or NO_REASON_TEXT}")
            if deleted:
                out("archived", link)
            else:
                by_hand.append(link)
                why = why_refused(session.responder.refusals.get(ref.message_id, "no reason given"))
                say(f"its links stay archived, but the post could not be deleted: {why}")
                out("archived-not-deleted", link)
        by_hand_summary(by_hand)
        return EXIT_ERROR if errors else EXIT_BY_HAND if by_hand else EXIT_OK
    finally:
        session.close()


def cmd_unarchive(args: argparse.Namespace, config: Mapping[str, str]) -> int:
    session = Session(config)
    try:
        keys = {word: normalize_url(word) for word in args.links}
        username, _forum = session.chat()
        wanted = [key for key in keys.values() if key]
        freed = asyncio.run(
            unarchive_links(session.store, session.responder, session.chat_id, username, wanted, int(time.time()))
        )
        for word, key in keys.items():
            out("not-a-link" if key is None else "unarchived" if key in freed else "not-archived", word)
        return EXIT_ERROR if None in keys.values() else EXIT_OK
    finally:
        session.close()


def cmd_check(args: argparse.Namespace, config: Mapping[str, str]) -> int:
    session = Session(config)
    try:
        store, chat_id = session.store, session.chat_id
        if args.all:
            ids = sorted({*store.all_message_ids(chat_id), *store.post_ids(chat_id)})
            refs = [Ref(message_id) for message_id in ids]
        else:
            refs = session.refs(args.messages)
        checker = session.checker()
        graph = relations.Graph.load(store, chat_id)
        gone = 0
        for position, ref in enumerate(refs):
            if position:
                time.sleep(CHECK_PAUSE)
            link = session.link(ref)  # before forgetting: the topic comes from the database
            around = relations.neighbours(store, chat_id, ref.message_id, graph)
            alive = asyncio.run(checker.alive(ref.message_id))  # a missing post is forgotten in there
            gone += not alive
            if not alive:
                relations.refresh(store, session.token, chat_id, around, graph=graph)
            out("exists" if alive else "gone", link)
            if (position + 1) % 20 == 0:
                say(f"{position + 1}/{len(refs)} posts checked")
        say(f"{len(refs)} post(s) checked; {gone} gone and forgotten")
        return EXIT_OK
    finally:
        session.close()


# --- find ----------------------------------------------------------------


def cmd_find(args: argparse.Namespace, config: Mapping[str, str]) -> int:
    session = Session(config, online=False)
    try:
        store, chat_id = session.store, session.chat_id
        if args.tags:
            for tag, refs in store.all_hashtags(chat_id, topics_only=True):
                out(tag, str(len(refs)))
            return EXIT_OK

        def row(ref: MessageRef, state: str, tags: list[str]) -> None:
            topic = "general" if ref.thread_id in (None, GENERAL_TOPIC_ID) else str(ref.thread_id)
            thread = None if ref.thread_id == GENERAL_TOPIC_ID else ref.thread_id
            link = message_link(chat_id, None, MessageRef(ref.message_id, thread))
            mark = store.dead(chat_id, ref.message_id)
            # The mark is one more field at the end: the first four stay as they were.
            out(link, f"topic={topic}", f"tags={','.join(tags) or '-'}", state, *([f"dead:{mark.since}"] if mark and not mark.sending else []))

        def live(ref: MessageRef) -> None:
            held = store.archived_links(chat_id, store.message_links(chat_id, ref.message_id))
            row(ref, "live+archived-link" if held else "live", store.message_hashtags(chat_id, ref.message_id))

        if args.link is not None:
            key = normalize_url(args.link)
            if key is None:
                raise PostError(f"{args.link!r} is not a link")
            say(f"compared as: {key}")
            refs = store.link_candidates(chat_id, key, _ANY_MESSAGE)
            for ref in refs:
                live(ref)
            record = store.archived_links(chat_id, [key]).get(key)
            if record is not None:
                reason = " ".join(record.reason.split()) or NO_REASON_TEXT
                say(f"archived on {archive_date(record.archived_at)}: {reason}")
                row(MessageRef(record.message_id, record.thread_id), f"archived:{archive_date(record.archived_at)}", [])
            if not refs and record is None:
                say("no stored post holds this link, and it is not archived")
        else:
            tag = normalize_hashtag(args.tag)
            if tag is None:
                raise PostError(f"{args.tag!r} is not a hashtag")
            refs = sorted(store.hashtag_candidates(chat_id, tag, 0), key=lambda ref: ref.message_id)
            for ref in refs:
                live(ref)
            if not refs:
                say(f"no stored post uses {tag}")
        return EXIT_OK
    finally:
        session.close()


# --- the command line ----------------------------------------------------

EXIT_CODES = (
    "Exit codes: 0 done, 1 not done, 2 bad usage, 3/6/7 refused by the duplicate, design-reference or "
    "archived-link check, 4 done at Telegram but not recorded, 5 unknown (connection failed), "
    "8 Telegram refused to delete a post: delete it by hand, "
    "9 relations recorded but a post's lines not written: relations-write."
)
LINK_HELP = (
    "a link in any spelling (compared as the duplicate check compares links), or a post: "
    "its message id or its https://t.me/c/... link"
)
MESSAGE_HELP = "a message id, or a link to the message (https://t.me/c/<chat>/<topic>/<id>)"


def build_parser(command: str) -> argparse.ArgumentParser:
    descriptions = {
        "edit": "Replace the text of a message the bot sent, and record its links and hashtags again.",
        "show": "Print the kept text of messages posted or edited from this command line.",
        "delete": "Delete posts and forget them, as the bot forgets a post it finds deleted.",
        "archive": "Archive posts like /archive: record their links as archived, then delete the posts.",
        "unarchive": "Make archived links free to post again, like /unarchive.",
        "check": "Confirm that posts still exist, and forget the ones deleted by hand.",
        "move": "Move posts to another topic: send the kept text there as a new message, then delete the original "
        "(or, if Telegram refuses, turn it into a one-line note pointing at the new message). Safe to run again.",
        "find": "Look a link or a hashtag up in the database (read-only).",
        "dead": "Mark posts whose page is gone: strike the title and the first address through and add a "
        "'Dead link since ...' line (a message the bot did not send gets a silent reply instead). "
        "--list shows the marked posts. Safe to run again.",
        "alive": "Take the dead-link mark off: a post goes back to exactly what it was, a reply is deleted "
        "(or, if Telegram refuses, edited to say the link works again: exit 8).",
        "relate": "Make two links of the dictionary point to each other: as alternative (they compete, you "
        "would pick one), complement (they work well together) or related (close by, neither of the two). "
        "It holds in both directions, and both posts get a line naming the other. --batch: many pairs "
        "from a file, all checked before anything is written. Safe to run again.",
        "unrelate": "Take the relation between two links away, and its line off both posts.",
        "relations": "List the relations (read-only): kind, the two links, the post of each, shown or hidden.",
        "relations-write": "Write the lines of relations of posts anew from the database, for an edit that "
        "failed on the way or after the look was changed. A post that already reads right is left alone.",
        "relations-check": "Read-only check, safe on the live database: put lines of relations under the text of "
        "every kept post and show that title, score, addresses, description, Note and hashtags read back "
        "exactly as before, and that no address inside the lines is taken for a link. Sends and writes nothing.",
    }
    parser = argparse.ArgumentParser(
        prog=f"links-watcher {command}", description=descriptions[command], epilog=EXIT_CODES
    )
    if command == "edit":
        parser.add_argument("message", nargs="?", metavar="MESSAGE", help=MESSAGE_HELP)
        parser.add_argument("--text-file", metavar="PATH", help="UTF-8 file holding the new text; - reads stdin")
        parser.add_argument(
            "--batch",
            metavar="PATH",
            help='edit many messages: a JSON array, or one JSON object per line, of {"message": ID or link, '
            '"text": "...", "allow_duplicate": false, ...}; - reads stdin',
        )
        parser.add_argument("--dry-run", action="store_true", help="check and show what would change; change nothing")
        parser.add_argument("--allow-duplicate", action="store_true", help="allow adding a link that is already posted")
        parser.add_argument(
            "--allow-design-reference", action="store_true", help="allow adding a link ending in # in a tier topic"
        )
        parser.add_argument("--allow-archived", action="store_true", help="allow adding a link an admin archived")
    elif command in ("show", "delete", "archive"):
        parser.add_argument("messages", nargs="+", metavar="MESSAGE", help=MESSAGE_HELP)
        if command == "archive":
            parser.add_argument("--reason", default="", metavar="TEXT", help="why, shown when the link is posted again")
    elif command == "move":
        parser.add_argument("messages", nargs="+", metavar="MESSAGE", help=MESSAGE_HELP)
        parser.add_argument(
            "--tier", type=int, choices=post.TIERS, help="move to this tier's topic (looked up in TIER_TOPICS)"
        )
        parser.add_argument("--topic", type=int, metavar="ID", help="move to this forum topic id; overrides --tier")
        parser.add_argument("--dry-run", action="store_true", help="check and say what would happen; change nothing")
        parser.add_argument(
            "--allow-duplicate", action="store_true", help="move even if another post holds one of its links"
        )
        parser.add_argument(
            "--allow-design-reference", action="store_true", help="move a link ending in # into a tier topic"
        )
        parser.add_argument("--allow-archived", action="store_true", help="move even if a link was archived since")
        settle = parser.add_mutually_exclusive_group()
        settle.add_argument(
            "--copy-at",
            metavar="COPY",
            help="after a run that stopped while sending the copy: the copy is in the topic, this is it (id or link)",
        )
        settle.add_argument(
            "--resend", action="store_true", help="after such a run: the copy is not in the topic, send it"
        )
    elif command == "dead":
        parser.add_argument("messages", nargs="*", metavar="MESSAGE", help=MESSAGE_HELP)
        parser.add_argument("--since", metavar="YYYY-MM-DD", help="the day the page was found gone (not in the future)")
        parser.add_argument("--list", action="store_true", help="list the marked posts (read-only): id, topic, day, first address, reply id")
        parser.add_argument("--dry-run", action="store_true", help="check and show the text that would be sent; change nothing")
        settle = parser.add_mutually_exclusive_group()
        settle.add_argument(
            "--reply-at",
            metavar="REPLY",
            help="after a run that stopped while sending a reply: the reply is under the message, this is it (id or link)",
        )
        settle.add_argument(
            "--resend", action="store_true", help="after such a run: the reply is not there, send it"
        )
    elif command == "alive":
        parser.add_argument("messages", nargs="+", metavar="MESSAGE", help=MESSAGE_HELP)
        parser.add_argument("--dry-run", action="store_true", help="check and show what would be done; change nothing")
    elif command == "relate":
        parser.add_argument("links", nargs="*", metavar="LINK", help=LINK_HELP + " (two of them)")
        parser.add_argument("--kind", choices=relations.KINDS, help="how the two point to each other")
        parser.add_argument(
            "--change", action="store_true", help="the pair is already related in another way: make it this one"
        )
        parser.add_argument(
            "--batch",
            metavar="PATH",
            help='relate many pairs: a JSON array, or one JSON object per line, of {"a": LINK, "b": LINK, '
            '"kind": "alternative" | "complement" | "related", "change": false}; - reads stdin',
        )
        parser.add_argument("--dry-run", action="store_true", help="check, and show the lines each post would carry; change nothing")
    elif command == "unrelate":
        parser.add_argument("links", nargs=2, metavar="LINK", help=LINK_HELP)
        parser.add_argument("--dry-run", action="store_true", help="check and show what would change; change nothing")
    elif command == "relations":
        parser.add_argument("links", nargs="*", metavar="LINK", help="only the relations of these: " + LINK_HELP)
    elif command == "relations-write":
        parser.add_argument("messages", nargs="*", metavar="MESSAGE", help=MESSAGE_HELP)
        parser.add_argument("--all", action="store_true", help="every post that keeps a related link or carries lines")
        parser.add_argument("--force", action="store_true", help="edit a post even if the database says it reads right")
        parser.add_argument("--dry-run", action="store_true", help="show the lines each post would carry; change nothing")
    elif command == "relations-check":
        parser.add_argument("--db", metavar="PATH", help="the database to read (default: DB_PATH); a copy will do")
        parser.add_argument("--chat", type=int, metavar="ID", help="the chat to check (default: ALLOWED_CHAT_IDS, else every chat with kept texts)")
    elif command == "unarchive":
        parser.add_argument("links", nargs="+", metavar="LINK", help="an archived link, in any spelling")
    elif command == "check":
        parser.add_argument("messages", nargs="*", metavar="MESSAGE", help=MESSAGE_HELP)
        parser.add_argument("--all", action="store_true", help="check every post in the database (slow)")
    elif command == "find":
        what = parser.add_mutually_exclusive_group(required=True)
        what.add_argument("--link", metavar="URL", help="posts holding this link (compared like the duplicate check)")
        what.add_argument("--tag", metavar="TAG", help="posts using this hashtag")
        what.add_argument("--tags", action="store_true", help="every hashtag used in the topics, with its post count")
    return parser


def cmd_move(args: argparse.Namespace, config: Mapping[str, str]) -> int:
    from .move import run  # imported here: move builds on this module

    return run(args, config)


def cmd_dead(args: argparse.Namespace, config: Mapping[str, str]) -> int:
    from .dead import run_dead  # imported here: dead builds on this module

    return run_dead(args, config)


def cmd_alive(args: argparse.Namespace, config: Mapping[str, str]) -> int:
    from .dead import run_alive

    return run_alive(args, config)


def cmd_relate(args: argparse.Namespace, config: Mapping[str, str]) -> int:
    from .relate import run_relate  # imported here: relate builds on this module

    return run_relate(args, config)


def cmd_unrelate(args: argparse.Namespace, config: Mapping[str, str]) -> int:
    from .relate import run_unrelate

    return run_unrelate(args, config)


def cmd_relations(args: argparse.Namespace, config: Mapping[str, str]) -> int:
    from .relate import run_list

    return run_list(args, config)


def cmd_relations_write(args: argparse.Namespace, config: Mapping[str, str]) -> int:
    from .relate import run_write

    return run_write(args, config)


def cmd_relations_check(args: argparse.Namespace, config: Mapping[str, str]) -> int:
    from .relcheck import run  # reads only: opens the database read-only and never calls Telegram

    return run(args, config)


RUN = {
    "relate": cmd_relate,
    "unrelate": cmd_unrelate,
    "relations": cmd_relations,
    "relations-write": cmd_relations_write,
    "relations-check": cmd_relations_check,
    "dead": cmd_dead,
    "alive": cmd_alive,
    "move": cmd_move,
    "edit": cmd_edit,
    "show": cmd_show,
    "delete": cmd_delete,
    "archive": cmd_archive,
    "unarchive": cmd_unarchive,
    "check": cmd_check,
    "find": cmd_find,
}


def main(command: str, argv: list[str]) -> int:
    post.set_prog(command)
    parser = build_parser(command)
    args = parser.parse_args(argv)
    if command == "edit":
        if args.batch is not None and (args.message is not None or args.text_file is not None):
            parser.error("--batch takes each message and text from the batch, not from the command line")
        if args.batch is None and (args.message is None or args.text_file is None):
            parser.error("MESSAGE and --text-file are required (or --batch)")
    if command == "move" and args.tier is None and args.topic is None:
        parser.error("one of --tier or --topic is required")
    if command == "dead":
        if args.list:
            if args.messages or args.since or args.dry_run or args.reply_at or args.resend:
                parser.error("--list takes nothing else")
        elif not args.messages or args.since is None:
            parser.error("name the posts and give --since YYYY-MM-DD (or --list)")
    if command == "check" and bool(args.messages) == args.all:
        parser.error("name the posts to check, or pass --all")
    if command == "relate":
        if args.batch is not None and (args.links or args.kind):
            parser.error("--batch takes each pair and its kind from the file, not from the command line")
        if args.batch is None and (len(args.links) != 2 or args.kind is None):
            parser.error("name two links and give --kind (or --batch)")
    if command == "relations-write" and bool(args.messages) == args.all:
        parser.error("name the posts to write, or pass --all")
    try:
        return RUN[command](args, post.load_config(os.environ))
    except PostError as err:
        say(f"error: {err}")
        return err.code
    except sqlite3.Error as err:
        say(f"error: database problem ({err}); stdout shows what was done before it")
        return EXIT_ERROR
