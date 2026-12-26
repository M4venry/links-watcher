"""Decide which warnings a message should have, and keep the posted ones in sync.

Telegram-agnostic: everything that talks to Telegram goes through ``Responder``.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable, Collection, Coroutine, Iterable, Literal, Protocol

from .normalize import clickable_url, is_design_reference, normalize_hashtag, normalize_url
from .store import GENERAL_TOPIC_ID, Archived, MessageRef, Store, Warning

log = logging.getLogger("links_watcher")

REPEATED_TEXT = "Repeated link found!"
NEW_HASHTAG_TEXT = "A new hashtag is created!"
NO_REPEATS_TEXT = "No repeated links found."
SCAN_HEADER = "Repeated links"
NO_GENERAL_REPEATS_TEXT = "No repeated links found in General."
GENERAL_SCAN_HEADER = "Repeated links in General"
NO_TOPICS_TEXT = "This group has no topics, so it has no General chat. Use /repeated_links instead."
NO_HASHTAGS_TEXT = "No hashtags found."
NO_HASHTAG_LINKS_TEXT = "No links found under any hashtag."
HASHTAGS_HEADER = "Hashtags"
HASHTAG_LINKS_HEADER = "Hashtag links"
# What a hashtag listing shows: just the post count, links to the posts, or the web links in them.
HashtagMode = Literal["counts", "posts", "urls"]
# Shown instead when a stale warning can't be deleted (bots can't delete messages older than 48h).
RETRACTED_TEXT = {
    "link": "No longer a repeated link.",
    "hashtag": "No longer a new hashtag.",
    "mark": 'No link ending in "#" here any more.',
    "archived": "No archived link here any more.",
}
# A link an admin archived with /archive, posted again.
ARCHIVED_TEXT = "Archived link found!"
NO_ARCHIVED_TEXT = "No archived links."
ARCHIVED_HEADER = "Archived links"
NO_REASON_TEXT = "no reason given"
MAX_REASON_LEN = 300  # of a reason quoted in a reply; the full one stays in the database
# A "#"-marked link (a design reference) posted in a tier topic, where those don't belong.
MARK_TEXT = 'Link ending in "#" found!'
MARK_ADVICE = (
    'A "#" at the end marks a design reference, and those don\'t belong in this topic. '
    'If the "#" got there by accident (it often comes along when copying from a browser), '
    "edit the message and remove it. Otherwise please post the link where design references go."
)
MAX_REPLY_LEN = 4000  # Telegram allows 4096 (UTF-16 units); leave headroom
# A "#" that starts a hashtag in free text: not the one inside a link (example.com/page#part,
# example.com/#/route), and not a lone "#".
_HASHTAG_MARK_RE = re.compile(r"(?<![\w/#])#+(?=\w)")


def plain_tag(tag: str) -> str:
    """A stored hashtag as a plain word: '#design' -> 'design'.

    Telegram indexes every "#word" as a hashtag, in the bot's own messages too, so a listing that
    kept the "#" would turn up whenever somebody searches the group for that tag. Everything the
    bot says about hashtags therefore names them without it; only the posts themselves keep theirs.
    """
    return tag.lstrip("#")


def plain_tags(text: str) -> str:
    """Free text (an archive reason) with its hashtags made plain words; links keep their "#"."""
    return _HASHTAG_MARK_RE.sub("", text)


def says_message_missing(description: str) -> bool:
    """Does this Telegram error say the message is gone (rather than the chat, or a right)?"""
    text = description.lower()
    return "message" in text and ("not found" in text or "invalid" in text) and "chat" not in text


async def finish(step: Coroutine) -> None:
    """Run ``step`` to its end even if this task is cancelled meanwhile; the cancellation is passed on after it.

    For the steps that must not stop half way: a post taken out of the database whose warnings
    were then never removed from the chat would leave replies nobody keeps track of.
    """
    task = asyncio.ensure_future(step)
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            if task.cancelled():
                raise
            cancelled = True
    if cancelled:
        raise asyncio.CancelledError
    task.result()


class Responder(Protocol):
    async def message_exists(self, chat_id: int, message_id: int) -> bool: ...
    async def reply(self, text: str) -> int: ...
    async def edit(self, chat_id: int, message_id: int, text: str) -> bool: ...
    async def delete(self, chat_id: int, message_id: int) -> bool: ...

    # Optional: ``async def rewrite(chat_id, message_id, text, entities) -> bool`` replaces the text
    # of one of the bot's posts, formatting included. The bot's responder has it, and so the lines
    # of relations follow what the bot itself finds out (see ``related_posts``). The command line's
    # has not: its commands rewrite those lines themselves, and report on it.


def related_posts(store: Store, responder: Responder, chat_id: int, message_id: int) -> list[int]:
    """The posts whose lines of relations name this message's links (see ``relations``); to be
    asked *before* the message changes or is forgotten. Empty for a responder that cannot rewrite."""
    if not hasattr(responder, "rewrite"):
        return []
    from . import relations  # imported late: relations builds on post, which builds on this module

    try:
        return relations.neighbours(store, chat_id, message_id)
    except Exception:
        log.exception("Could not look up the relations of message %s", message_id)
        return []


async def rewrite_lines(store: Store, responder: Responder, chat_id: int, message_ids: Iterable[int]) -> None:
    """Bring the lines of relations of these posts in line with the database, where they differ.

    A link that left the posts (deleted, archived) stops showing on the other ends, and one that
    came back shows again. A post that cannot be rewritten is logged and stays known as behind:
    ``links-watcher relations-write`` puts it right.
    """
    ids = list(dict.fromkeys(message_ids))
    if not ids or not hasattr(responder, "rewrite"):
        return
    from . import relations

    try:
        graph = relations.Graph.load(store, chat_id)
        for message_id in ids:
            _result, rendered, lines = relations.plan(store, chat_id, message_id, graph)
            if rendered is None:
                continue
            if await responder.rewrite(chat_id, message_id, rendered.text, rendered.entities):
                store.save_relation_lines(chat_id, message_id, lines.signature)
            else:
                log.warning(
                    "The lines of relations of message %s were not rewritten; run: links-watcher relations-write %s",
                    message_id, message_id,
                )
    except Exception:
        log.exception("Could not rewrite lines of relations in chat %s", chat_id)


@dataclass
class Incoming:
    chat_id: int
    chat_username: str | None
    message_id: int
    thread_id: int | None
    created_at: int
    urls: list[str] = field(default_factory=list)
    hashtags: list[str] = field(default_factory=list)
    forum: bool = False  # the chat has topics

    @property
    def in_general(self) -> bool:
        """Posted in a forum's General topic, which is for discussion, not posts."""
        return self.forum and self.thread_id in (None, GENERAL_TOPIC_ID)


def normalize_all(urls: Iterable[str], hashtags: Iterable[str]) -> tuple[dict[str, str], list[str]]:
    keys: dict[str, str] = {}
    for raw in urls:
        key = normalize_url(raw)
        if key and key not in keys:
            keys[key] = raw
    tags: list[str] = []
    for raw in hashtags:
        tag = normalize_hashtag(raw)
        if tag and tag not in tags:
            tags.append(tag)
    return keys, tags


def message_link(chat_id: int, username: str | None, ref: MessageRef) -> str:
    if username:
        base = f"https://t.me/{username}"
    else:
        internal = str(chat_id)
        internal = internal[4:] if internal.startswith("-100") else internal.lstrip("-")
        base = f"https://t.me/c/{internal}"
    if ref.thread_id:
        return f"{base}/{ref.thread_id}/{ref.message_id}"
    return f"{base}/{ref.message_id}"


def repeated_text(chat_id: int, username: str | None, refs: list[MessageRef]) -> str:
    return REPEATED_TEXT + "\n" + "\n".join(message_link(chat_id, username, r) for r in refs)


def marked_links(keys: dict[str, str]) -> dict[str, str]:
    """The "#"-marked links (design references) among a message's links, as key -> raw url."""
    return {key: raw for key, raw in keys.items() if is_design_reference(key)}


def mark_text(marked: dict[str, str]) -> str:
    """The reply to a "#"-marked link in a tier topic: which link(s), and what to do about it."""
    return MARK_TEXT + "\n" + "\n".join(clickable_url(raw) for raw in marked.values()) + "\n\n" + MARK_ADVICE


async def retract(store: Store, responder: Responder, chat_id: int, source: int, kind: str, warning: Warning) -> None:
    """Remove a warning that no longer applies (or neutralise it if Telegram won't let us delete it)."""
    if not await responder.delete(chat_id, warning.message_id):
        await responder.edit(chat_id, warning.message_id, RETRACTED_TEXT[kind])
    store.delete_warning(chat_id, source, kind)


def archive_date(timestamp: int) -> str:
    """The day something was archived, as 2026-12-31 (UTC)."""
    return datetime.fromtimestamp(timestamp, timezone.utc).strftime("%Y-%m-%d")


def short_reason(record: Archived) -> str:
    """The reason on one line, cut to what a reply can quote; empty if none was given.

    Hashtags in it are shown as plain words (see ``plain_tag``); the database keeps it as written.
    """
    reason = plain_tags(" ".join(record.reason.split()))
    return reason[: MAX_REASON_LEN - 1] + "…" if len(reason) > MAX_REASON_LEN else reason


def _reason(record: Archived) -> str:
    return short_reason(record) or NO_REASON_TEXT


def archived_text(links: dict[str, str], archived: dict[str, Archived]) -> str:
    """The reply to a post holding archived links: each link, when it was archived, and why.

    ``links`` are the post's own (key -> raw url); the link is shown the way it was just posted.
    """
    lines = [
        f"{clickable_url(links[key])}\narchived on {archive_date(record.archived_at)}: {_reason(record)}"
        for key, record in archived.items()
    ]
    return ARCHIVED_TEXT + "\n" + "\n".join(lines)


def list_archived(store: Store, chat_id: int) -> list[str]:
    """Every archived link with its date and reason, oldest first, as reply texts."""
    records = store.archived_links(chat_id).values()
    if not records:
        return [NO_ARCHIVED_TEXT]
    blocks = [
        f"{clickable_url(record.raw_url)}\narchived on {archive_date(record.archived_at)}: {_reason(record)}"
        for record in records
    ]
    return _chunked(f"{ARCHIVED_HEADER}: {len(blocks)}", blocks)


class Checker:
    """Existence checks for one chat, cached for one run.

    Telegram never tells bots about deletions, so they're found here, lazily. A deleted message is
    forgotten, the bot's warnings replying to it are removed, and every repeated-link warning on a
    later message that shares a link with it is re-evaluated (it may have pointed at the deleted one).

    ``forum``: the chat has topics. Its General topic is then for discussion, not posts: a link there
    is never a repeat, and never the earlier copy of one.
    """

    def __init__(
        self,
        store: Store,
        responder: Responder,
        chat_id: int,
        username: str | None,
        *,
        skip: int | None = None,  # message being handled right now; its warnings are synced by the caller
        pause: float = 0.0,  # seconds between API calls, for background sweeps
        forum: bool = False,
    ):
        self.store, self.responder, self.chat_id, self.username = store, responder, chat_id, username
        self.skip, self.pause, self.forum = skip, pause, forum
        self.cache: dict[int, bool] = {}

    async def alive(self, message_id: int) -> bool:
        if message_id not in self.cache:
            if self.pause:
                await asyncio.sleep(self.pause)
            self.cache[message_id] = ok = await self.responder.message_exists(self.chat_id, message_id)
            if not ok:
                # Forgetting is all or nothing: a scan cancelled here still finishes this post.
                await finish(self._forget(message_id))
        return self.cache[message_id]

    async def _forget(self, message_id: int) -> None:
        log.info("Message %s in chat %s was deleted; forgetting it", message_id, self.chat_id)
        await self.forget(message_id)

    async def forget(self, message_id: int) -> None:
        """Take a post out of the live data, and tidy up the warnings that depended on it."""
        keys = self.store.message_links(self.chat_id, message_id)
        around = related_posts(self.store, self.responder, self.chat_id, message_id)
        mark = self.store.dead(self.chat_id, message_id)
        if mark is not None and mark.reply_id:  # the reply under a message the bot could not edit goes with it
            await self.responder.delete(self.chat_id, mark.reply_id)
        for orphan in self.store.purge_message(self.chat_id, message_id):
            await self.responder.delete(self.chat_id, orphan)
        for source in self.store.link_warning_sources(self.chat_id, keys, message_id):
            if source != self.skip:
                await self.resync_link_warning(source)
        # Its relations stay on record; the posts that named it stop showing it.
        await rewrite_lines(self.store, self.responder, self.chat_id, around)

    async def earliest_copies(self, keys: Iterable[str], before_message_id: int) -> dict[str, MessageRef]:
        """For each repeated link, the oldest earlier copy that still exists."""
        earliest: dict[str, MessageRef] = {}
        for key in keys:
            for ref in self.store.link_candidates(self.chat_id, key, before_message_id, topics_only=self.forum):
                if await self.alive(ref.message_id):
                    earliest[key] = ref
                    break
        return earliest

    async def repeated_refs(self, keys: Iterable[str], before_message_id: int) -> list[MessageRef]:
        """The earlier copies a repeated-link warning lists, each once."""
        return list(dict.fromkeys((await self.earliest_copies(keys, before_message_id)).values()))

    async def is_new_hashtag(self, tag: str, message_id: int, *, topics_only: bool = False) -> bool:
        """True if no other message in the chat (earlier or later) still uses ``tag``.

        ``topics_only``: uses in a forum's General topic don't count.
        """
        for ref in self.store.hashtag_candidates(self.chat_id, tag, message_id, topics_only=topics_only):
            if await self.alive(ref.message_id):
                return False
        return True

    async def resync_link_warning(self, source: int) -> None:
        """Bring an already-posted repeated-link warning up to date (edit it, or remove it)."""
        if source == self.skip or "link" not in self.store.get_warnings(self.chat_id, source):
            return
        # A warning from before General stopped being checked: nothing there is a repeat any more.
        in_general = self.forum and self.store.message_topic(self.chat_id, source) in (None, GENERAL_TOPIC_ID)
        keys = [] if in_general else self.store.message_links(self.chat_id, source)
        refs = await self.repeated_refs(keys, source)
        current = self.store.get_warnings(self.chat_id, source).get("link")  # re-read: checks may have changed it
        if current is None:
            return
        if not refs:
            log.info("Warning on message %s no longer applies; removing it", source)
            await retract(self.store, self.responder, self.chat_id, source, "link", current)
            return
        text = repeated_text(self.chat_id, self.username, refs)
        if text == current.text:
            return
        if await self.responder.edit(self.chat_id, current.message_id, text):
            self.store.set_warning(self.chat_id, source, "link", Warning(current.message_id, text))
        else:  # our warning is gone (deleted by an admin?); nothing left to keep in sync
            self.store.delete_warning(self.chat_id, source, "link")

    async def resync_archived_warning(self, source: int) -> None:
        """Bring an already-posted archived-link warning up to date (after an /unarchive)."""
        current = self.store.get_warnings(self.chat_id, source).get("archived")
        if current is None:
            return
        links = self.store.message_raw_links(self.chat_id, source)
        archived = self.store.archived_links(self.chat_id, links)
        if not archived:
            await retract(self.store, self.responder, self.chat_id, source, "archived", current)
            return
        text = archived_text(links, archived)
        if text == current.text:
            return
        if await self.responder.edit(self.chat_id, current.message_id, text):
            self.store.set_warning(self.chat_id, source, "archived", Warning(current.message_id, text))
        else:
            self.store.delete_warning(self.chat_id, source, "archived")


class _Progress:
    """Run existence checks while reporting ``on_progress(done, total)`` after each of them."""

    def __init__(self, total: int, report: Callable[[int, int], None] | None):
        self.total = total
        self.report = report
        self.done = 0

    async def alive(self, checker: Checker, message_id: int) -> bool:
        alive = await checker.alive(message_id)
        self.done += 1
        if self.report is not None:
            self.report(self.done, self.total)
        return alive


async def scan_repeats(
    store: Store,
    responder: Responder,
    chat_id: int,
    username: str | None,
    *,
    forum: bool = False,
    general: bool = False,
    on_progress: Callable[[int, int], None] | None = None,
) -> list[str]:
    """All links currently posted more than once, as reply texts (each under MAX_REPLY_LEN).

    In a forum, only the topics are scanned (General left out), or with ``general`` only General.
    Every copy is confirmed to still exist first; deleted messages are forgotten, as in ``handle``.
    ``on_progress(done, total)`` reports how many copies have been checked so far.
    """
    if general and not forum:
        return [NO_TOPICS_TEXT]
    checker = Checker(store, responder, chat_id, username, forum=forum)
    where = ("general" if general else "topics") if forum else None
    repeated = store.repeated_links(chat_id, where=where)
    progress = _Progress(sum(len(refs) for _, refs in repeated), on_progress)
    groups: list[tuple[str, list[MessageRef]]] = []
    for raw, refs in repeated:
        alive = [ref for ref in refs if await progress.alive(checker, ref.message_id)]
        if len(alive) > 1:
            groups.append((raw, alive))

    if not groups:
        return [NO_GENERAL_REPEATS_TEXT if general else NO_REPEATS_TEXT]
    blocks = [_block(f"{raw} ({len(refs)}×)", chat_id, username, refs) for raw, refs in groups]
    return _chunked(f"{GENERAL_SCAN_HEADER if general else SCAN_HEADER}: {len(groups)}", blocks)


async def list_hashtags(
    store: Store,
    responder: Responder,
    chat_id: int,
    username: str | None,
    *,
    forum: bool = False,
    mode: HashtagMode = "posts",
    on_progress: Callable[[int, int], None] | None = None,
) -> list[str]:
    """Every hashtag in the chat, as reply texts, in one of three ``mode`` s. The tags are shown as
    plain words, without their "#" (see ``plain_tag``).

    * ``"counts"``: each tag and how many posts use it (no Telegram calls, so it answers at once).
    * ``"posts"``: each tag and a link to each post using it (t.me channel links).
    * ``"urls"``: each tag and the actual web links that were posted under it. Each distinct link
      is listed once per tag; tags whose posts hold no links are left out.

    In a forum, the General topic is left out. ``"posts"`` and ``"urls"`` confirm every hashtag post
    still exists first and forget deleted ones, as in ``handle``. ``"counts"`` uses the stored counts
    as they are, and may still count a deleted post that nothing has run into yet.
    ``on_progress(done, total)`` reports how many posts have been checked so far.
    """
    groups = store.all_hashtags(chat_id, topics_only=forum)
    if mode != "counts":
        checker = Checker(store, responder, chat_id, username, forum=forum)
        progress = _Progress(sum(len(refs) for _, refs in groups), on_progress)
        checked: list[tuple[str, list[MessageRef]]] = []
        for tag, refs in groups:
            alive = [ref for ref in refs if await progress.alive(checker, ref.message_id)]
            if alive:
                checked.append((tag, alive))
        groups = checked

    if mode == "urls":
        blocks = _hashtag_url_blocks(store, chat_id, groups, topics_only=forum)
        if not blocks:
            return [NO_HASHTAG_LINKS_TEXT]
        return _chunked(f"{HASHTAG_LINKS_HEADER}: {len(blocks)}", blocks)

    if not groups:
        return [NO_HASHTAGS_TEXT]
    header = f"{HASHTAGS_HEADER}: {len(groups)}"
    if mode == "counts":
        return _chunked(header, [f"{plain_tag(tag)} ({len(refs)})" for tag, refs in groups], sep="\n")
    blocks = [_block(f"{plain_tag(tag)} ({len(refs)})", chat_id, username, refs) for tag, refs in groups]
    return _chunked(header, blocks)


def _hashtag_url_blocks(
    store: Store, chat_id: int, groups: list[tuple[str, list[MessageRef]]], *, topics_only: bool
) -> list[str]:
    """One block per hashtag: the distinct web links in its posts, oldest post first.

    ``by_tag`` is read after the existence checks, so deleted posts are already gone from the db;
    ``alive`` also keeps out anything that wasn't among the posts we just confirmed.
    """
    alive = {ref.message_id for _, refs in groups for ref in refs}
    by_tag = store.hashtag_urls(chat_id, topics_only=topics_only)
    blocks = []
    for tag, _refs in groups:
        urls: dict[str, str] = {}  # canonical key -> first raw url, so a repost is listed once
        for message_id, key, raw in by_tag.get(tag, ()):
            if message_id in alive:
                urls.setdefault(key, raw)
        if urls:
            blocks.append(f"{plain_tag(tag)} ({len(urls)})\n" + "\n".join(clickable_url(raw) for raw in urls.values()))
    return blocks


def _block(title: str, chat_id: int, username: str | None, refs: list[MessageRef]) -> str:
    return title + "\n" + "\n".join(message_link(chat_id, username, r) for r in refs)


def _chunked(header: str, blocks: list[str], sep: str = "\n\n") -> list[str]:
    """Join blocks under ``header`` (separated by a blank line), split into replies of at most
    MAX_REPLY_LEN. ``sep`` joins the blocks to each other."""
    chunks = [header]
    for block in blocks:
        block = block[:MAX_REPLY_LEN]
        glue = "\n\n" if chunks[-1] == header else sep
        if len(chunks[-1]) + len(glue) + len(block) > MAX_REPLY_LEN:
            chunks.append(block)
        else:
            chunks[-1] += glue + block
    return chunks


async def sweep_all(
    store: Store,
    responder: Responder,
    chat_id: int,
    username: str | None,
    *,
    pause: float = 0.0,
    lock: asyncio.Lock | None = None,
    on_progress: Callable[[int, int], None] | None = None,
    forum: bool = False,
    skip_general: bool = False,
) -> tuple[int, int]:
    """Confirm every stored post in a chat still exists; forget the deleted ones.

    ``skip_general``: in a forum, leave the posts of the General topic unchecked. Telegram limits
    the existence checks to about 20 a minute, so what isn't checked is time saved; General's links
    are never compared with the topics', and /general_repeated_links verifies them when it is used.

    Returns (checked, forgotten). Unlike ``recheck`` this looks at *all* posts, not just warned ones,
    which is what a rebuilt database needs. The lock is taken one message at a time so new messages
    aren't blocked while the (slow) Telegram calls happen; ``pause`` spaces those calls out.
    Cancelling the task stops it between two posts (or during an existence check, which changes
    nothing); a deleted post it is in the middle of forgetting is finished first.
    ``on_progress(done, total)`` is called after each post, so a caller can show how far it got.
    """
    checker = Checker(store, responder, chat_id, username, forum=forum)
    guard = lock or contextlib.nullcontext()
    message_ids = store.all_message_ids(chat_id, topics_only=forum and skip_general)
    for done, message_id in enumerate(message_ids, 1):
        if pause:
            await asyncio.sleep(pause)
        async with guard:
            await checker.alive(message_id)
        if on_progress is not None:
            on_progress(done, len(message_ids))
    return len(checker.cache), sum(1 for alive in checker.cache.values() if not alive)


async def recheck(
    store: Store,
    responder: Responder,
    chat_id: int,
    username: str | None,
    since: int,
    *,
    lock: asyncio.Lock | None = None,
    pause: float = 0.0,
    forum: bool = False,
) -> None:
    """Background sweep over warnings on messages posted since ``since``.

    Catches deletions nobody has stumbled on yet: a warned message that was deleted (its warning goes
    too), and an earlier copy a repeated-link warning points at that was deleted (the warning is
    re-pointed at the next-oldest copy, or removed).
    """
    checker = Checker(store, responder, chat_id, username, pause=pause, forum=forum)
    guard = lock or contextlib.nullcontext()
    for source, kind in store.recent_warnings(chat_id, since):
        async with guard:
            if kind not in store.get_warnings(chat_id, source):
                continue  # already cleaned up during this sweep
            if await checker.alive(source) and kind == "link":
                await checker.resync_link_warning(source)


async def archive_post(
    store: Store, responder: Responder, post: Incoming, text: str, reason: str, now: int
) -> tuple[dict[str, str], bool] | None:
    """Archive a post: record its links, drop it from the live data, then delete the message.

    Returns (the links recorded now as key -> raw url, whether the message could be deleted), or
    None if the post holds no link and none of its links is archived (nothing is changed then).
    A link of this post that is already archived keeps its record, with its date and reason, so
    a second /archive on a post that could not be deleted records nothing and only tries the
    deletion again. The record is committed before anything is deleted, and it stays if Telegram
    refuses the deletion: the caller then has to say so.
    """
    keys, _tags = normalize_all(post.urls, post.hashtags)
    recorded = store.post_archived(post.chat_id, post.message_id)
    if not keys and not recorded:
        return None
    keys = {key: raw for key, raw in keys.items() if key not in recorded}
    if keys:
        store.archive_message(
            post.chat_id, post.message_id, post.thread_id, keys, reason, now, post.created_at, text
        )
    # Out of the live data: its links are no copies any more, and the warnings that replied to it
    # or pointed at it are removed or re-pointed, exactly as for a post found deleted.
    checker = Checker(store, responder, post.chat_id, post.chat_username, forum=post.forum)
    await checker.forget(post.message_id)
    return keys, await responder.delete(post.chat_id, post.message_id)


async def unarchive_links(
    store: Store, responder: Responder, chat_id: int, username: str | None, keys: list[str], now: int
) -> list[str]:
    """Make links free to post again. Returns those that were archived.

    Archived-link warnings already posted on other messages are edited or removed to match.
    """
    freed = [key for key in keys if store.unarchive(chat_id, key, now)]
    checker = Checker(store, responder, chat_id, username)
    for source in store.archived_warning_sources(chat_id, freed):
        await checker.resync_archived_warning(source)
    return freed


async def handle(
    store: Store, responder: Responder, msg: Incoming, *, tier_topics: Collection[int] = ()
) -> None:
    """Process a new or edited message: check history, save it, sync warnings.

    ``tier_topics``: the topics where a "#"-marked link (a design reference) is out of place and
    gets a reply saying so.
    """
    keys, tags = normalize_all(msg.urls, msg.hashtags)
    if store.is_ignored(msg.thread_id):
        # An ignored topic is invisible: nothing is checked or answered. Its posts are still kept
        # (every lookup skips them), so that taking the topic off the list brings them back.
        if keys or tags or store.has_message(msg.chat_id, msg.message_id):
            store.save_message(msg.chat_id, msg.message_id, msg.thread_id, keys, tags, msg.created_at)
        return
    if store.is_archived_post(msg.chat_id, msg.message_id):
        # An archived post the bot could not delete, edited before an admin removed it by hand:
        # it stays out of the live data, and is not answered with a warning about itself.
        return
    existing = store.get_warnings(msg.chat_id, msg.message_id)
    if not keys and not tags and not existing and not store.has_message(msg.chat_id, msg.message_id):
        return  # nothing to check, nothing to clean up

    # What the message held before this edit (nothing, for a new message).
    before = {
        "link": set(store.message_links(msg.chat_id, msg.message_id)),
        "hashtag": set(store.message_hashtags(msg.chat_id, msg.message_id)),
    }

    checker = Checker(store, responder, msg.chat_id, msg.chat_username, skip=msg.message_id, forum=msg.forum)
    # The General topic is for discussion: its links are never repeats and its hashtags never new,
    # and neither makes a link or a tag known to the topics.
    earliest = {} if msg.in_general else await checker.earliest_copies(keys, msg.message_id)
    repeated = list(dict.fromkeys(earliest.values()))
    new_tags = (
        []
        if msg.in_general
        else [tag for tag in tags if await checker.is_new_hashtag(tag, msg.message_id, topics_only=msg.forum)]
    )

    around = related_posts(store, responder, msg.chat_id, msg.message_id)  # by the links it held
    store.save_message(msg.chat_id, msg.message_id, msg.thread_id, keys, tags, msg.created_at)
    # An edit that took a link away (or turned it into, or out of, a design reference) may leave
    # the warnings of later messages pointing here: bring those up to date.
    dropped = sorted(before["link"] - set(keys))
    for source in store.link_warning_sources(msg.chat_id, dropped, msg.message_id):
        await checker.resync_link_warning(source)
    # A link with relations that is posted again shows on the other ends again, and one an edit
    # took away stops showing there.
    around += related_posts(store, responder, msg.chat_id, msg.message_id)
    await rewrite_lines(store, responder, msg.chat_id, around)

    marked = marked_links(keys) if msg.thread_id in tier_topics else {}
    # Links an admin archived: like everything else, not looked at in General.
    archived = {} if msg.in_general else store.archived_links(msg.chat_id, keys)

    desired: dict[str, str | None] = {"link": None, "hashtag": None, "mark": None, "archived": None}
    if repeated:
        desired["link"] = repeated_text(msg.chat_id, msg.chat_username, repeated)
    if new_tags:
        desired["hashtag"] = NEW_HASHTAG_TEXT
    if marked:
        desired["mark"] = mark_text(marked)
    if archived:
        desired["archived"] = archived_text(keys, archived)
    # Did this edit add a repeated link / new hashtag / "#"-marked link the message didn't have
    # before? (Always true for a new message, since it had nothing before.)
    added = {
        "link": not set(earliest) <= before["link"],
        "hashtag": not set(new_tags) <= before["hashtag"],
        "mark": not set(marked) <= before["link"],
        "archived": not set(archived) <= before["link"],
    }

    for kind, text in desired.items():
        current = existing.get(kind)
        if text and current is None:
            # An edit only warns about what it added: a message that never had a warning (imported
            # from an export, or seen while the bot had no record of it) isn't flagged retroactively.
            if not added[kind]:
                continue
            sent = await responder.reply(text)
            store.set_warning(msg.chat_id, msg.message_id, kind, Warning(sent, text))
        elif text and current:
            await _update_warning(store, responder, msg, kind, current, text, added[kind])
        elif not text and current:
            await retract(store, responder, msg.chat_id, msg.message_id, kind, current)


async def _update_warning(
    store: Store, responder: Responder, msg: Incoming, kind: str, current: Warning, text: str, added: bool
) -> None:
    """Keep an existing warning in line with an edited message.

    Deleting a warning dismisses it: it only comes back when an edit adds something it didn't cover
    (a newly repeated link, or another new hashtag). The hashtag text never changes, so that case
    needs an explicit check that the warning is still there.
    """
    if current.text != text:
        gone = not await responder.edit(msg.chat_id, current.message_id, text)
    else:
        gone = added and not await responder.message_exists(msg.chat_id, current.message_id)
    if not gone:
        store.set_warning(msg.chat_id, msg.message_id, kind, Warning(current.message_id, text))
    elif added:
        log.info("Warning %s on message %s was deleted; posting a fresh one", current.message_id, msg.message_id)
        sent = await responder.reply(text)
        store.set_warning(msg.chat_id, msg.message_id, kind, Warning(sent, text))
    else:  # dismissed, and the edit brings nothing new
        store.delete_warning(msg.chat_id, msg.message_id, kind)
