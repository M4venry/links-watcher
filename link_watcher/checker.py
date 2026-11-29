"""Decide which warnings a message should have, and keep the posted ones in sync.

Telegram-agnostic: everything that talks to Telegram goes through ``Responder``.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from dataclasses import dataclass, field
from typing import Iterable, Protocol

from .normalize import normalize_hashtag, normalize_url
from .store import GENERAL_TOPIC_ID, MessageRef, Store, Warning

log = logging.getLogger("link_watcher")

REPEATED_TEXT = "Repeated link found!"
NEW_HASHTAG_TEXT = "A new hashtag is created!"
NO_REPEATS_TEXT = "No repeated links found."
SCAN_HEADER = "Repeated links"
NO_GENERAL_REPEATS_TEXT = "No repeated links found in General."
GENERAL_SCAN_HEADER = "Repeated links in General"
NO_TOPICS_TEXT = "This group has no topics, so it has no General chat. Use /scan_links instead."
NO_HASHTAGS_TEXT = "No hashtags found."
HASHTAGS_HEADER = "Hashtags"
# Shown instead when a stale warning can't be deleted (bots can't delete messages older than 48h).
RETRACTED_TEXT = {"link": "No longer a repeated link.", "hashtag": "No longer a new hashtag."}
MAX_REPLY_LEN = 4000  # Telegram allows 4096 (UTF-16 units); leave headroom


class Responder(Protocol):
    async def message_exists(self, chat_id: int, message_id: int) -> bool: ...
    async def reply(self, text: str) -> int: ...
    async def edit(self, chat_id: int, message_id: int, text: str) -> bool: ...
    async def delete(self, chat_id: int, message_id: int) -> bool: ...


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


async def retract(store: Store, responder: Responder, chat_id: int, source: int, kind: str, warning: Warning) -> None:
    """Remove a warning that no longer applies (or neutralise it if Telegram won't let us delete it)."""
    if not await responder.delete(chat_id, warning.message_id):
        await responder.edit(chat_id, warning.message_id, RETRACTED_TEXT[kind])
    store.delete_warning(chat_id, source, kind)


class Checker:
    """Existence checks for one chat, cached for one run.

    Telegram never tells bots about deletions, so they're found here, lazily. A deleted message is
    forgotten, the bot's warnings replying to it are removed, and every repeated-link warning on a
    later message that shares a link with it is re-evaluated (it may have pointed at the deleted one).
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
    ):
        self.store, self.responder, self.chat_id, self.username = store, responder, chat_id, username
        self.skip, self.pause = skip, pause
        self.cache: dict[int, bool] = {}

    async def alive(self, message_id: int) -> bool:
        if message_id not in self.cache:
            if self.pause:
                await asyncio.sleep(self.pause)
            self.cache[message_id] = ok = await self.responder.message_exists(self.chat_id, message_id)
            if not ok:
                await self._forget(message_id)
        return self.cache[message_id]

    async def _forget(self, message_id: int) -> None:
        log.info("Message %s in chat %s was deleted; forgetting it", message_id, self.chat_id)
        keys = self.store.message_links(self.chat_id, message_id)
        for orphan in self.store.purge_message(self.chat_id, message_id):
            await self.responder.delete(self.chat_id, orphan)
        for source in self.store.link_warning_sources(self.chat_id, keys, message_id):
            if source != self.skip:
                await self.resync_link_warning(source)

    async def earliest_copies(self, keys: Iterable[str], before_message_id: int) -> dict[str, MessageRef]:
        """For each repeated link, the oldest earlier copy that still exists."""
        earliest: dict[str, MessageRef] = {}
        for key in keys:
            for ref in self.store.link_candidates(self.chat_id, key, before_message_id):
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
        refs = await self.repeated_refs(self.store.message_links(self.chat_id, source), source)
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


async def scan_repeats(
    store: Store,
    responder: Responder,
    chat_id: int,
    username: str | None,
    *,
    forum: bool = False,
    general: bool = False,
) -> list[str]:
    """All links currently posted more than once, as reply texts (each under MAX_REPLY_LEN).

    In a forum, only the topics are scanned (General left out), or with ``general`` only General.
    Every copy is confirmed to still exist first; deleted messages are forgotten, as in ``handle``.
    """
    if general and not forum:
        return [NO_TOPICS_TEXT]
    checker = Checker(store, responder, chat_id, username)
    groups: list[tuple[str, list[MessageRef]]] = []
    where = ("general" if general else "topics") if forum else None
    for raw, refs in store.repeated_links(chat_id, where=where):
        alive = [ref for ref in refs if await checker.alive(ref.message_id)]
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
    links: bool = True,
) -> list[str]:
    """Every hashtag in the chat with its post count, as reply texts. With ``links``, each tag is
    followed by a link to every message using it.

    In a forum, the General topic is left out. Every message is confirmed to still exist first;
    deleted ones are forgotten, as in ``handle``.
    """
    checker = Checker(store, responder, chat_id, username)
    groups: list[tuple[str, list[MessageRef]]] = []
    for tag, refs in store.all_hashtags(chat_id, topics_only=forum):
        alive = [ref for ref in refs if await checker.alive(ref.message_id)]
        if alive:
            groups.append((tag, alive))

    if not groups:
        return [NO_HASHTAGS_TEXT]
    header = f"{HASHTAGS_HEADER}: {len(groups)}"
    if not links:
        return _chunked(header, [f"{tag} ({len(refs)})" for tag, refs in groups], sep="\n")
    blocks = [_block(f"{tag} ({len(refs)})", chat_id, username, refs) for tag, refs in groups]
    return _chunked(header, blocks)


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


async def recheck(
    store: Store,
    responder: Responder,
    chat_id: int,
    username: str | None,
    since: int,
    *,
    lock: asyncio.Lock | None = None,
    pause: float = 0.0,
) -> None:
    """Background sweep over warnings on messages posted since ``since``.

    Catches deletions nobody has stumbled on yet: a warned message that was deleted (its warning goes
    too), and an earlier copy a repeated-link warning points at that was deleted (the warning is
    re-pointed at the next-oldest copy, or removed).
    """
    checker = Checker(store, responder, chat_id, username, pause=pause)
    guard = lock or contextlib.nullcontext()
    for source, kind in store.recent_warnings(chat_id, since):
        async with guard:
            if kind not in store.get_warnings(chat_id, source):
                continue  # already cleaned up during this sweep
            if await checker.alive(source) and kind == "link":
                await checker.resync_link_warning(source)


async def handle(store: Store, responder: Responder, msg: Incoming) -> None:
    """Process a new or edited message: check history, save it, sync warnings."""
    keys, tags = normalize_all(msg.urls, msg.hashtags)
    existing = store.get_warnings(msg.chat_id, msg.message_id)
    if not keys and not tags and not existing and not store.has_message(msg.chat_id, msg.message_id):
        return  # nothing to check, nothing to clean up

    # What the message held before this edit (nothing, for a new message).
    before = {
        "link": set(store.message_links(msg.chat_id, msg.message_id)),
        "hashtag": set(store.message_hashtags(msg.chat_id, msg.message_id)),
    }

    checker = Checker(store, responder, msg.chat_id, msg.chat_username, skip=msg.message_id)
    earliest = await checker.earliest_copies(keys, msg.message_id)
    repeated = list(dict.fromkeys(earliest.values()))
    # The General topic is for discussion: its hashtags are never new, and don't make a tag known.
    new_tags = (
        []
        if msg.in_general
        else [tag for tag in tags if await checker.is_new_hashtag(tag, msg.message_id, topics_only=msg.forum)]
    )

    store.save_message(msg.chat_id, msg.message_id, msg.thread_id, keys, tags, msg.created_at)

    desired: dict[str, str | None] = {"link": None, "hashtag": None}
    if repeated:
        desired["link"] = repeated_text(msg.chat_id, msg.chat_username, repeated)
    if new_tags:
        desired["hashtag"] = NEW_HASHTAG_TEXT
    # Did this edit add a repeated link / new hashtag the message didn't have before?
    # (Always true for a new message, since it had nothing before.)
    added = {
        "link": not set(earliest) <= before["link"],
        "hashtag": not set(new_tags) <= before["hashtag"],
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
