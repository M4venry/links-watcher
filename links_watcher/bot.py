"""Telegram handlers and entrypoint."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import time
from collections.abc import Awaitable, Callable, Collection
from dataclasses import dataclass
from datetime import timedelta

from telegram import Bot, BotCommand, LinkPreviewOptions, Message, MessageEntity, Update
from telegram.error import BadRequest, RetryAfter, TelegramError
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

from .checker import (
    HashtagMode,
    Incoming,
    archive_date,
    archive_post,
    handle,
    list_archived,
    list_hashtags,
    recheck,
    says_message_missing,
    scan_repeats,
    short_reason,
    sweep_all,
    unarchive_links,
)
from . import relmark
from .import_export import import_archive_dir
from .normalize import clickable_url, normalize_url, with_design_mark
from .post import PostError, parse_tier_topics
from .store import Archived, Store

log = logging.getLogger("links_watcher")

NO_PREVIEW = LinkPreviewOptions(is_disabled=True)
# Telegram rate-limits reactions hard; a full scan must stay under that limit or wait it out.
FULL_SCAN_PAUSE = 3.0


def extract(message: Message) -> tuple[list[str], list[str]]:
    """Pull links and hashtags out of a message's text or caption entities."""
    urls: list[str] = []
    hashtags: list[str] = []
    for body, entities in ((message.text, message.entities), (message.caption, message.caption_entities)):
        data = (body or "").encode("utf-16-le")  # entity offsets are UTF-16 code units
        # The lines of relations under one of the bot's posts are not links somebody posted: a
        # copy of such a post (the bot never receives its own) is read without them.
        seen = [{"type": getattr(e.type, "value", e.type), "offset": e.offset, "length": e.length, "url": e.url} for e in entities or ()]
        own = relmark.own_spans(body or "", seen)
        for entity in sorted(entities or (), key=lambda e: e.offset):
            if any(start <= entity.offset < end for start, end in own):
                continue
            end = (entity.offset + entity.length) * 2
            text = data[entity.offset * 2 : end].decode("utf-16-le")
            if entity.type == MessageEntity.URL:
                # Telegram leaves a lone "#" out of the link; it marks a design reference.
                urls.append(with_design_mark(text, data[end:].decode("utf-16-le")))
            elif entity.type == MessageEntity.TEXT_LINK and entity.url:
                urls.append(entity.url)
            elif entity.type == MessageEntity.HASHTAG:
                hashtags.append(text)
    return urls, hashtags


def to_incoming(message: Message) -> Incoming:
    urls, hashtags = extract(message)
    return Incoming(
        chat_id=message.chat.id,
        chat_username=message.chat.username,
        message_id=message.message_id,
        # message_thread_id is also set for plain reply chains, so only trust it in topics.
        thread_id=message.message_thread_id if message.is_topic_message else None,
        created_at=int(message.date.timestamp()),
        urls=urls,
        hashtags=hashtags,
        forum=bool(message.chat.is_forum),
    )


def _seconds(retry_after: float | timedelta) -> float:
    """python-telegram-bot gives RetryAfter either seconds or a timedelta."""
    return retry_after.total_seconds() if isinstance(retry_after, timedelta) else float(retry_after)


def _is_missing(err: BadRequest) -> bool:
    return says_message_missing(err.message)


class TelegramResponder:
    def __init__(self, bot: Bot, message: Message | None = None):
        self.bot = bot
        self.message = message

    async def message_exists(self, chat_id: int, message_id: int) -> bool:
        # The Bot API has no "get message". Clearing the bot's own (non-existent)
        # reaction is invisible to users but fails if the message was deleted.
        for _ in range(3):
            try:
                await self.bot.set_message_reaction(chat_id, message_id, reaction=[])
                return True
            except BadRequest as err:
                if _is_missing(err):
                    return False
                # "Reaction_empty" means Telegram found the post but had nothing to clear.
                if "reaction_empty" in err.message.lower():
                    return True
                log.warning("Existence check for %s inconclusive (%s); assuming it exists", message_id, err)
                return True
            except RetryAfter as err:
                wait = _seconds(err.retry_after) + 1
                log.info("Existence check for %s rate limited; retrying in %ss", message_id, wait)
                await asyncio.sleep(wait)
            except TelegramError as err:
                log.warning("Existence check for %s failed (%s); assuming it exists", message_id, err)
                return True
        log.warning("Existence check for %s still rate limited; assuming it exists", message_id)
        return True

    async def reply(self, text: str) -> int:
        # Replying keeps the warning inside the same topic automatically.
        assert self.message is not None, "reply needs the message being answered"
        sent = await self.message.reply_text(text, do_quote=True, link_preview_options=NO_PREVIEW)
        return sent.message_id

    async def edit(self, chat_id: int, message_id: int, text: str) -> bool:
        try:
            await self.bot.edit_message_text(text, chat_id, message_id, link_preview_options=NO_PREVIEW)
            return True
        except BadRequest as err:
            if "not modified" in err.message.lower():
                return True
            log.info("Could not edit warning %s (%s)", message_id, err)
            return False

    async def delete(self, chat_id: int, message_id: int) -> bool:
        try:
            await self.bot.delete_message(chat_id, message_id)
            return True
        except TelegramError as err:  # e.g. older than 48h, or already gone
            log.info("Could not delete message %s (%s)", message_id, err)
            return False

    async def rewrite(self, chat_id: int, message_id: int, text: str, entities: list[dict]) -> bool:
        """Replace the text of one of the bot's own posts, formatting included (lines of relations)."""
        try:
            await self.bot.edit_message_text(
                text,
                chat_id,
                message_id,
                entities=[MessageEntity(**entity) for entity in entities],
                link_preview_options=NO_PREVIEW,
            )
            return True
        except BadRequest as err:
            if "not modified" in err.message.lower():
                return True
            log.warning("Could not rewrite post %s (%s)", message_id, err)
            return False
        except TelegramError as err:
            log.warning("Could not rewrite post %s (%s)", message_id, err)
            return False


def _allowed(context: ContextTypes.DEFAULT_TYPE, chat_id: int) -> bool:
    allowed: set[int] = context.bot_data["allowed_chats"]
    seen: set[int] = context.bot_data.setdefault("seen_chats", set())
    if chat_id not in seen:
        seen.add(chat_id)
        log.info("Seeing messages from chat id %s", chat_id)
    if allowed and chat_id not in allowed:
        log.warning("Ignoring message from chat %s (not in ALLOWED_CHAT_IDS)", chat_id)
        return False
    return True


def _is_own_command(message: Message) -> bool:
    """Does the message open with one of this bot's commands?

    New command messages never get here (their handlers come first), but edited ones do, and
    "/unarchive example.com" must not be taken for a post of that link.
    """
    first = next((e for e in message.entities or () if e.offset == 0), None)
    if first is None or first.type != MessageEntity.BOT_COMMAND:
        return False
    name = (message.text or "")[1 : first.length].split("@", 1)[0].lower()
    return name in {command for command, _ in COMMANDS}


async def on_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """New and edited messages go through the same path."""
    message = update.effective_message
    if not message or not _allowed(context, message.chat.id) or _is_own_command(message):
        return
    async with context.bot_data["lock"]:
        await handle(
            context.bot_data["store"],
            TelegramResponder(context.bot, message),
            to_incoming(message),
            tier_topics=context.bot_data.get("tier_topics", ()),
        )


SCANNING_TEXT = "Scanning..."
SCAN_FAILED_TEXT = "Scan failed, please try again."
SCAN_CANCELLED_TEXT = "Scan cancelled."
GENERAL_SKIPPED_TEXT = "Skipped: {} posts in General (use /general_repeated_links to check those)"
# How often the "Scanning..." message is refreshed; a full scan can take many minutes.
SCAN_TICK = 10.0


def _duration(seconds: float) -> str:
    """Elapsed time as "45s", "2m 05s" or "1h 05m"."""
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds}s"
    minutes, seconds = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes}m {seconds:02d}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes:02d}m"


@dataclass
class ScanProgress:
    """What a scan's existence checks have reached so far, shown while it runs."""

    done: int = 0
    total: int = 0

    def __call__(self, done: int, total: int) -> None:  # handed to scan_*/sweep_all as on_progress
        self.done, self.total = done, total

    def text(self) -> str | None:  # handed to run_scan as detail; nothing to say before the first check
        return f"{self.done}/{self.total} posts checked" if self.total else None


async def _cancel(task: asyncio.Task) -> None:
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


async def run_scan(
    responder: TelegramResponder,
    chat_id: int,
    scan: Callable[[], Awaitable[list[str]]],
    *,
    detail: Callable[[], str | None] | None = None,
    tick: float = SCAN_TICK,
) -> None:
    """Post "Scanning..." at once, then turn it into the first page of ``await scan()``.

    The existence checks behind a scan take a while; this shows the command was received, and a
    ticker keeps editing the placeholder with the elapsed time (plus ``detail()``, when the scan can
    report progress) so a slow scan never looks stuck. Further pages are sent as new replies.

    If the task running this is cancelled, the ticker stops and the placeholder becomes
    "Scan cancelled.", so no progress message is left behind looking alive.
    """
    log.info("Scan of chat %s started", chat_id)
    placeholder = await responder.reply(SCANNING_TEXT)
    started = time.monotonic()

    def status() -> str:
        extra = detail() if detail is not None else None
        elapsed = _duration(time.monotonic() - started)
        return f"{SCANNING_TEXT} {extra} · {elapsed}" if extra else f"{SCANNING_TEXT} {elapsed}"

    async def ticker() -> None:
        while True:
            await asyncio.sleep(tick)
            try:
                await responder.edit(chat_id, placeholder, status())
            except Exception as err:  # never let the indicator take the scan down with it
                log.info("Could not update the scan progress message (%s)", err)

    ticks = asyncio.create_task(ticker())
    try:
        texts = await scan()
    except asyncio.CancelledError:
        await _cancel(ticks)
        log.info("Scan of chat %s cancelled after %s", chat_id, _duration(time.monotonic() - started))
        with contextlib.suppress(Exception):
            await responder.edit(chat_id, placeholder, SCAN_CANCELLED_TEXT)
        raise
    except Exception:
        await _cancel(ticks)
        log.exception("Scan of chat %s failed after %s", chat_id, _duration(time.monotonic() - started))
        await responder.edit(chat_id, placeholder, SCAN_FAILED_TEXT)
        raise
    await _cancel(ticks)
    log.info("Scan of chat %s done in %s", chat_id, _duration(time.monotonic() - started))
    first, *rest = texts
    if not await responder.edit(chat_id, placeholder, first):
        await responder.reply(first)
    for text in rest:
        await responder.reply(text)


async def _repeated_links(update: Update, context: ContextTypes.DEFAULT_TYPE, general: bool) -> None:
    message = update.effective_message
    if not message or not _allowed(context, message.chat.id):
        return
    responder = TelegramResponder(context.bot, message)
    chat = message.chat
    progress = ScanProgress()

    async def scan() -> list[str]:
        async with context.bot_data["lock"]:
            return await scan_repeats(
                context.bot_data["store"],
                responder,
                chat.id,
                chat.username,
                forum=bool(chat.is_forum),
                general=general,
                on_progress=progress,
            )

    await run_scan(responder, chat.id, scan, detail=progress.text)


async def on_repeated_links(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/repeated_links (or /repeated-links): list every link posted more than once in the topics."""
    await _repeated_links(update, context, general=False)


async def on_general_repeated_links(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/general_repeated_links: list every link posted more than once in the General topic."""
    await _repeated_links(update, context, general=True)


async def _hashtags(update: Update, context: ContextTypes.DEFAULT_TYPE, mode: HashtagMode) -> None:
    message = update.effective_message
    if not message or not _allowed(context, message.chat.id):
        return
    responder = TelegramResponder(context.bot, message)
    chat = message.chat
    progress = ScanProgress()

    async def scan() -> list[str]:
        async with context.bot_data["lock"]:
            return await list_hashtags(
                context.bot_data["store"],
                responder,
                chat.id,
                chat.username,
                forum=bool(chat.is_forum),
                mode=mode,
                on_progress=progress,
            )

    if mode == "counts":  # no existence checks, so it's instant: no "Scanning..." placeholder
        for text in await scan():
            await responder.reply(text)
    else:
        await run_scan(responder, chat.id, scan, detail=progress.text)


async def on_hashtags(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/hashtags: list every hashtag and how many posts use it (General topic left out)."""
    await _hashtags(update, context, "counts")


async def on_hashtag_links(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/hashtag_links: list the actual web links posted under each hashtag (General topic left out)."""
    await _hashtags(update, context, "urls")


async def on_hashtag_channel_links(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/hashtag_channel_links: list every hashtag with a link to each post using it (General left out)."""
    await _hashtags(update, context, "posts")


async def on_scan_everything(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/scan_everything: rebuild from the chat exports, then verify every stored topic post still exists.

    The posts of General are not verified: the existence checks are what makes a scan slow, and
    General's links are compared with nothing but each other (by /general_repeated_links, which
    verifies them itself).

    Sent again while a full scan of the same chat is running, it cancels that one and starts over
    from the beginning. (The handler is registered with ``block=False``, so it runs as a task of
    its own: the bot keeps handling messages meanwhile, this command included.)
    """
    message = update.effective_message
    if not message or not _allowed(context, message.chat.id):
        return
    # One full scan per chat. The newest command wins: it cancels every scan that is running or
    # still starting, and waits until they have let go of the lock before it begins.
    scans: set[asyncio.Task] = context.bot_data.setdefault("full_scans", {}).setdefault(message.chat.id, set())
    me = asyncio.current_task()
    earlier = set(scans)
    scans.add(me)
    try:
        if earlier:
            log.info("Full scan of chat %s requested again: cancelling the running one", message.chat.id)
            for task in earlier:
                task.cancel()
            await asyncio.wait(earlier)
        await _scan_everything(message, context)
    finally:
        scans.discard(me)


async def _scan_everything(message: Message, context: ContextTypes.DEFAULT_TYPE) -> None:
    responder = TelegramResponder(context.bot, message)
    chat = message.chat
    store: Store = context.bot_data["store"]
    archive_dir = context.bot_data["archive_dir"]
    lock: asyncio.Lock = context.bot_data["lock"]
    progress = ScanProgress()

    async def scan() -> list[str]:
        async with lock:
            before = len(store.all_message_ids(chat.id))
            files = import_archive_dir(store, archive_dir, force=True)
            restored = len(store.all_message_ids(chat.id)) - before
        checked, forgotten = await sweep_all(
            store, responder, chat.id, chat.username,
            pause=FULL_SCAN_PAUSE, lock=lock, on_progress=progress, forum=bool(chat.is_forum),
            skip_general=True,
        )
        links, tags = store.stats(chat.id)
        posts = len(store.all_message_ids(chat.id))
        # In a group with topics, General is left out: that is what keeps the scan short.
        skipped = posts - len(store.all_message_ids(chat.id, topics_only=True)) if chat.is_forum else 0
        return [
            "Full scan done.\n\n"
            f"Exports re-read: {files} ({restored} posts restored)\n"
            f"Posts checked: {checked}; deleted posts forgotten: {forgotten}\n"
            + (GENERAL_SKIPPED_TEXT.format(skipped) + "\n" if chat.is_forum else "")
            + f"Now tracking: {posts} posts, {links} distinct links, {tags} hashtags."
        ]

    await run_scan(responder, chat.id, scan, detail=progress.text)


# Shown by /help, and sent to Telegram at startup for the "/" command menu.
COMMANDS = [
    ("help", "Show the bot's commands"),
    ("repeated_links", "List every link posted more than once in the topics, with a link to each copy"),
    (
        "general_repeated_links",
        "List every link posted more than once in General, with a link to each copy",
    ),
    (
        "scan_everything",
        "Rebuild from the chat exports and check that every post in the topics still exists "
        "(General is skipped); sent again, it starts over",
    ),
    (
        "hashtags",
        "List every hashtag used in the topics (as plain words, without the #), with how many posts use it",
    ),
    ("hashtag_links", "List every hashtag with the web links posted under it"),
    ("hashtag_channel_links", "List every hashtag used in the topics, with a link to each post"),
    ("archive", "Admins: reply to a post to archive its links and delete it; a reason may follow"),
    ("unarchive", "Admins: make an archived link free to post again, /unarchive <link>"),
    ("archived", "List the archived links, with the date and the reason"),
]

HELP_TEXT = (
    "I reply when a message repeats a link posted before, or uses a hashtag nobody has used yet "
    "(General doesn't count). A link ending in a bare # is a design reference: those are only "
    "compared with each other. I also reply when a link an admin archived is posted again."
    "\n\nCommands:\n"
    + "\n".join(f"/{name} - {description}" for name, description in COMMANDS)
)


async def on_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/help: list the bot's commands."""
    message = update.effective_message
    if not message or not _allowed(context, message.chat.id):
        return
    await TelegramResponder(context.bot, message).reply(HELP_TEXT)


# --- /archive, /unarchive, /archived ---------------------------------------

ARCHIVE_USAGE_TEXT = (
    "Reply to the post you want archived with /archive, optionally followed by a reason "
    "(/archive out of date). I record its links, then delete the post and your command. "
    "The post must hold at least one link."
)
ARCHIVE_OWN_REPLY_TEXT = "That is one of my own replies, not a post, so there is nothing to archive."
ARCHIVE_NO_LINK_TEXT = "That post holds no link, so there is nothing to archive."
UNARCHIVE_USAGE_TEXT = "Say which link: /unarchive https://example.com/page"
ADMINS_ONLY_TEXT = "Only the group's admins can do that."
ARCHIVE_IGNORED_TOPIC_TEXT = "This topic is on my ignore list, so I archive nothing here."
NOT_ARCHIVED_TEXT = "Not archived"
UNARCHIVED_TEXT = "No longer archived"
NOT_A_LINK_TEXT = "Not a link"
ADMIN_STATUSES = ("creator", "administrator")


async def is_admin(bot: Bot, message: Message) -> bool:
    """Was the message sent by an admin of its group? Anonymous admins count.

    An anonymous admin posts as the group itself (``sender_chat`` is the group). Anything that
    can't be verified, like a failed lookup or a post made as a channel, is not an admin.
    """
    if message.sender_chat is not None:
        return message.sender_chat.id == message.chat.id
    if message.from_user is None:
        return False
    try:
        member = await bot.get_chat_member(message.chat.id, message.from_user.id)
    except TelegramError as err:
        log.warning("Could not check whether user %s is an admin (%s)", message.from_user.id, err)
        return False
    return member.status in ADMIN_STATUSES


def replied_post(message: Message) -> Message | None:
    """The post a command replies to, or None if it replies to nothing.

    In a topic, a message that replies to nothing still carries a ``reply_to_message``: the
    service message that created the topic. That one is never a post (and must never be deleted).
    """
    post = message.reply_to_message
    if post is None or post.forum_topic_created is not None:
        return None
    if message.is_topic_message and post.message_id == message.message_thread_id:
        return None
    return post


async def _why_not_deleted(bot: Bot, chat_id: int, *, too_old: str) -> str:
    """Why a delete failed, in words for the admin who has to do it by hand.

    ``too_old``: what to say when the bot has the right to delete, so that the likely cause is
    Telegram's limit on posts older than 48 hours.
    """
    try:
        me = await bot.get_chat_member(chat_id, bot.id)
    except TelegramError:
        return "Telegram refused"
    if me.status == "creator" or getattr(me, "can_delete_messages", False):
        return too_old
    return 'I am missing the "Delete messages" admin right'


def _already_archived(records: dict[str, Archived]) -> str:
    """ "link is already archived (2026-12-31: reason)", from a post's records (the oldest one's date)."""
    first = next(iter(records.values()))
    when, reason = archive_date(first.archived_at), short_reason(first)
    subject = "link is" if len(records) == 1 else "links are"
    return f"{subject} already archived ({when}: {reason})" if reason else f"{subject} already archived ({when})"


def _turned_down(case: str, message_id: int, chat_id: int) -> None:
    log.info("/archive turned down (%s): message %s in chat %s", case, message_id, chat_id)


async def on_archive(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/archive [reason], as a reply to a post: record its links as archived, then delete the post."""
    message = update.effective_message
    if not message or not _allowed(context, message.chat.id):
        return
    responder = TelegramResponder(context.bot, message)
    store: Store = context.bot_data["store"]
    if not await is_admin(context.bot, message):
        _turned_down("not an admin", message.message_id, message.chat.id)
        await responder.reply(ADMINS_ONLY_TEXT)
        return
    post = replied_post(message)
    if post is None:
        _turned_down("not a reply to a post", message.message_id, message.chat.id)
        await responder.reply(ARCHIVE_USAGE_TEXT)
        return
    incoming = to_incoming(post)
    if store.is_ignored(incoming.thread_id):
        _turned_down("ignored topic", incoming.message_id, incoming.chat_id)
        await responder.reply(ARCHIVE_IGNORED_TOPIC_TEXT)
        return
    # A post archived before that could not be deleted then: it has left the live data, so this
    # comes before the check below, which would take one of my own posts for one of my replies.
    already = store.post_archived(incoming.chat_id, incoming.message_id)
    # One of my own replies (a warning, a listing) is not a post, whatever links it shows.
    mine = post.from_user is not None and post.from_user.id == context.bot.id
    if mine and not already and not store.has_message(incoming.chat_id, incoming.message_id):
        _turned_down("one of my own replies", incoming.message_id, incoming.chat_id)
        await responder.reply(ARCHIVE_OWN_REPLY_TEXT)
        return
    reason = ((message.text or "").split(None, 1) + [""])[1].strip()
    async with context.bot_data["lock"]:
        result = await archive_post(
            store, responder, incoming, post.text or post.caption or "", reason, int(time.time())
        )
    if result is None:
        _turned_down("no link in the post", incoming.message_id, incoming.chat_id)
        await responder.reply(ARCHIVE_NO_LINK_TEXT)
        return
    links, deleted = result  # the links recorded now: none, if they all were archived already
    log.info(
        "Archived %d link(s) of message %s in chat %s (already archived: %d, post deleted: %s)",
        len(links), incoming.message_id, incoming.chat_id, len(already), deleted,
    )
    if deleted:
        # The command goes too, so nothing is left behind. (If only the post could be deleted,
        # which happens when it was one of my own, say what was done instead.)
        if not await responder.delete(message.chat.id, message.message_id):
            if links:
                await responder.reply(f"Archived {len(links)} link(s) and deleted the post.")
            else:
                await responder.reply(f"Deleted the post. Its {_already_archived(already)}.")
        return
    log.info(
        "/archive could not delete the post: message %s in chat %s", incoming.message_id, incoming.chat_id
    )
    if not links:
        why = await _why_not_deleted(
            context.bot, message.chat.id, too_old="Telegram won't let me delete posts older than 48 hours"
        )
        await responder.reply(
            f"This post's {_already_archived(already)}, but I can't delete it: {why}. Please delete it by hand."
        )
        return
    why = await _why_not_deleted(
        context.bot,
        message.chat.id,
        too_old="Telegram refused (it may not let bots delete posts older than 48 hours)",
    )
    await responder.reply(
        f"Archived {len(links)} link(s), and the record is kept, but I could not delete the post: {why}. "
        "Please delete it by hand."
    )


async def on_unarchive(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/unarchive <link> [<link> ...]: make archived links free to post again."""
    message = update.effective_message
    if not message or not _allowed(context, message.chat.id):
        return
    responder = TelegramResponder(context.bot, message)
    if not await is_admin(context.bot, message):
        await responder.reply(ADMINS_ONLY_TEXT)
        return
    words = (message.text or "").split()[1:]
    if not words:
        await responder.reply(UNARCHIVE_USAGE_TEXT)
        return
    keys = {word: normalize_url(word) for word in words}
    chat = message.chat
    async with context.bot_data["lock"]:
        freed = await unarchive_links(
            context.bot_data["store"], responder, chat.id, chat.username,
            [key for key in keys.values() if key], int(time.time()),
        )
    lines = []
    for word, key in keys.items():
        verdict = NOT_A_LINK_TEXT if key is None else UNARCHIVED_TEXT if key in freed else NOT_ARCHIVED_TEXT
        lines.append(f"{verdict}: {clickable_url(word) if key else word}")
    await responder.reply("\n".join(lines))


async def on_archived(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/archived: list the archived links with their date and reason."""
    message = update.effective_message
    if not message or not _allowed(context, message.chat.id):
        return
    responder = TelegramResponder(context.bot, message)
    for text in list_archived(context.bot_data["store"], message.chat.id):
        await responder.reply(text)


# Telegram command names can't contain "-", so "/repeated-links" arrives as plain text.
REPEATED_LINKS_TEXT = filters.Regex(r"^/repeated-links(@\w+)?\s*$")


async def initial_sweep(app: Application) -> None:
    """A brand-new database was seeded from the exports: verify every imported post once.

    Bots can't read chat history, so the exports are all we have of the topics. This pass drops
    posts deleted since the export and re-points any warnings that referred to them.
    """
    store: Store = app.bot_data["store"]
    responder = TelegramResponder(app.bot)
    for chat_id in store.chat_ids():
        try:
            chat = await app.bot.get_chat(chat_id)
            checked, forgotten = await sweep_all(
                store, responder, chat_id, chat.username,
                pause=FULL_SCAN_PAUSE, lock=app.bot_data["lock"], forum=bool(chat.is_forum),
            )
            log.info(
                "Initial full scan of chat %s: %d posts checked, %d deleted ones forgotten",
                chat_id, checked, forgotten,
            )
        except Exception:
            log.exception("Initial full scan of chat %s failed", chat_id)


async def recheck_loop(app: Application, interval: float, days: float, pause: float = 0.2) -> None:
    """Every ``interval`` seconds, look for deletions behind warnings posted in the last ``days`` days."""
    store: Store = app.bot_data["store"]
    lock: asyncio.Lock = app.bot_data["lock"]
    responder = TelegramResponder(app.bot)
    chats: dict[int, tuple[str | None, bool]] = {}  # chat id -> (username, has topics)
    while True:
        await asyncio.sleep(interval)
        since = int(time.time() - days * 86400)
        for chat_id in app.bot_data["allowed_chats"] or store.warning_chats():
            try:
                if chat_id not in chats:
                    chat = await app.bot.get_chat(chat_id)
                    chats[chat_id] = (chat.username, bool(chat.is_forum))
                username, forum = chats[chat_id]
                await recheck(store, responder, chat_id, username, since, lock=lock, pause=pause, forum=forum)
            except Exception:
                log.exception("Re-check of chat %s failed", chat_id)


def parse_ids(raw: str) -> set[int]:
    """A comma-separated list of numeric ids (ALLOWED_CHAT_IDS, IGNORED_TOPIC_IDS)."""
    return {int(part) for part in raw.replace(" ", "").split(",") if part}


def tier_topic_ids(raw: str) -> frozenset[int]:
    """The topic ids named in TIER_TOPICS ("1=101,2=102,3=103").

    The bot only uses them to flag "#"-marked links there, so a malformed value must not stop it:
    it is logged, and nothing is flagged until it is fixed.
    """
    try:
        return frozenset(parse_tier_topics(raw).values())
    except PostError as err:
        log.warning("%s; links ending in # are not flagged in the tier topics until this is fixed", err)
        return frozenset()


def build_app(
    token: str,
    store: Store,
    allowed_chats: set[int],
    recheck_minutes: float = 0,
    recheck_days: float = 7,
    *,
    archive_dir: str = "archive",
    initial_scan: bool = False,
    tier_topics: Collection[int] = (),
) -> Application:
    background: list[asyncio.Task] = []

    async def start_recheck(app: Application) -> None:
        try:
            await app.bot.set_my_commands([BotCommand(name, desc) for name, desc in COMMANDS])
        except TelegramError as err:
            log.warning("Could not set the command menu (%s)", err)
        if initial_scan:
            log.info("Fresh database: running a full scan of the posts imported from the exports")
            background.append(asyncio.create_task(initial_sweep(app)))
        if recheck_minutes > 0:
            background.append(asyncio.create_task(recheck_loop(app, recheck_minutes * 60, recheck_days)))

    async def stop_recheck(app: Application) -> None:
        for task in background:
            task.cancel()

    app = Application.builder().token(token).post_init(start_recheck).post_stop(stop_recheck).build()
    app.bot_data["store"] = store
    app.bot_data["allowed_chats"] = allowed_chats
    app.bot_data["archive_dir"] = archive_dir
    app.bot_data["tier_topics"] = frozenset(tier_topics)
    app.bot_data["lock"] = asyncio.Lock()  # one handler or sweep step touches the db/warnings at a time
    groups = filters.ChatType.GROUPS
    # Registered before the catch-all so a command isn't also treated as a regular message.
    app.add_handler(CommandHandler("help", on_help, filters=groups & filters.UpdateType.MESSAGE))
    app.add_handler(
        CommandHandler("repeated_links", on_repeated_links, filters=groups & filters.UpdateType.MESSAGE)
    )
    app.add_handler(
        MessageHandler(groups & filters.UpdateType.MESSAGE & REPEATED_LINKS_TEXT, on_repeated_links)
    )
    app.add_handler(
        CommandHandler(
            "general_repeated_links", on_general_repeated_links, filters=groups & filters.UpdateType.MESSAGE
        )
    )
    # Not blocking: a full scan takes many minutes, and the bot handles one blocking update at a
    # time. This way it keeps answering messages meanwhile, and sees a second /scan_everything.
    app.add_handler(
        CommandHandler(
            "scan_everything", on_scan_everything, filters=groups & filters.UpdateType.MESSAGE, block=False
        )
    )
    app.add_handler(CommandHandler("hashtags", on_hashtags, filters=groups & filters.UpdateType.MESSAGE))
    app.add_handler(
        CommandHandler("hashtag_links", on_hashtag_links, filters=groups & filters.UpdateType.MESSAGE)
    )
    app.add_handler(
        CommandHandler(
            "hashtag_channel_links", on_hashtag_channel_links, filters=groups & filters.UpdateType.MESSAGE
        )
    )
    for name, callback in (("archive", on_archive), ("unarchive", on_unarchive), ("archived", on_archived)):
        app.add_handler(CommandHandler(name, callback, filters=groups & filters.UpdateType.MESSAGE))
    app.add_handler(
        MessageHandler(groups & (filters.UpdateType.MESSAGE | filters.UpdateType.EDITED_MESSAGE), on_message)
    )
    return app


def main() -> None:
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    token = os.environ["BOT_TOKEN"]
    db_path = os.environ.get("DB_PATH", "data/links_watcher.db")
    archive_dir = os.environ.get("ARCHIVE_DIR", "archive")
    allowed = parse_ids(os.environ.get("ALLOWED_CHAT_IDS", ""))
    ignored_topics = parse_ids(os.environ.get("IGNORED_TOPIC_IDS", ""))
    tier_topics = tier_topic_ids(os.environ.get("TIER_TOPICS", ""))
    recheck_minutes = float(os.environ.get("RECHECK_MINUTES", "10"))
    recheck_days = float(os.environ.get("RECHECK_DAYS", "7"))
    if not allowed:
        log.warning("ALLOWED_CHAT_IDS is empty: the bot will work in ANY group it is added to")
    log.info(
        "Starting, db=%s archive=%s allowed_chats=%s ignored_topics=%s tier_topics=%s",
        db_path, archive_dir, sorted(allowed) or "any", sorted(ignored_topics) or "none",
        sorted(tier_topics) or "none",
    )

    store = Store(db_path, ignored_topics)
    fresh = store.is_empty()  # before importing, so a lost database gets a one-off full scan
    if rekeyed := store.upgrade():
        log.info("Database upgraded: %d stored link(s) re-keyed (design references)", rekeyed)
    imported = import_archive_dir(store, archive_dir)
    log.info("Startup archive import: %d export(s) read, fresh database=%s", imported, fresh)
    app = build_app(
        token, store, allowed, recheck_minutes, recheck_days,
        archive_dir=archive_dir, initial_scan=fresh, tier_topics=tier_topics,
    )
    app.run_polling(allowed_updates=[Update.MESSAGE, Update.EDITED_MESSAGE])


if __name__ == "__main__":
    main()
