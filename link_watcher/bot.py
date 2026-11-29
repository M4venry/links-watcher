"""Telegram handlers and entrypoint."""

from __future__ import annotations

import asyncio
import logging
import os
import time

from telegram import Bot, BotCommand, LinkPreviewOptions, Message, MessageEntity, Update
from telegram.error import BadRequest, TelegramError
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

from .checker import Incoming, handle, list_hashtags, recheck, scan_repeats
from .import_export import import_archive_dir
from .store import Store

log = logging.getLogger("link_watcher")

NO_PREVIEW = LinkPreviewOptions(is_disabled=True)


def extract(message: Message) -> tuple[list[str], list[str]]:
    """Pull links and hashtags out of a message's text or caption entities."""
    urls: list[str] = []
    hashtags: list[str] = []
    types = [MessageEntity.URL, MessageEntity.TEXT_LINK, MessageEntity.HASHTAG]
    parsed = {**message.parse_entities(types), **message.parse_caption_entities(types)}
    for entity, text in sorted(parsed.items(), key=lambda kv: kv[0].offset):
        if entity.type == MessageEntity.URL:
            urls.append(text)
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


def _is_missing(err: BadRequest) -> bool:
    text = err.message.lower()
    return "message" in text and ("not found" in text or "invalid" in text) and "chat" not in text


class TelegramResponder:
    def __init__(self, bot: Bot, message: Message | None = None):
        self.bot = bot
        self.message = message

    async def message_exists(self, chat_id: int, message_id: int) -> bool:
        # The Bot API has no "get message". Clearing the bot's own (non-existent)
        # reaction is invisible to users but fails if the message was deleted.
        try:
            await self.bot.set_message_reaction(chat_id, message_id, reaction=[])
            return True
        except BadRequest as err:
            if _is_missing(err):
                return False
            log.warning("Existence check for %s inconclusive (%s); assuming it exists", message_id, err)
            return True
        except TelegramError as err:
            log.warning("Existence check for %s failed (%s); assuming it exists", message_id, err)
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
            log.info("Could not delete warning %s (%s)", message_id, err)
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


async def on_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """New and edited messages go through the same path."""
    message = update.effective_message
    if not message or not _allowed(context, message.chat.id):
        return
    async with context.bot_data["lock"]:
        await handle(context.bot_data["store"], TelegramResponder(context.bot, message), to_incoming(message))


SCANNING_TEXT = "Scanning..."
SCAN_FAILED_TEXT = "Scan failed, please try again."


async def run_scan(responder: TelegramResponder, chat_id: int, scan) -> None:
    """Post "Scanning..." at once, then turn it into the first page of ``await scan()``.

    The existence checks behind a scan take a while; this shows the command was received.
    Further pages are sent as new replies.
    """
    placeholder = await responder.reply(SCANNING_TEXT)
    try:
        texts = await scan()
    except Exception:
        await responder.edit(chat_id, placeholder, SCAN_FAILED_TEXT)
        raise
    first, *rest = texts
    if not await responder.edit(chat_id, placeholder, first):
        await responder.reply(first)
    for text in rest:
        await responder.reply(text)


async def _scan_links(update: Update, context: ContextTypes.DEFAULT_TYPE, general: bool) -> None:
    message = update.effective_message
    if not message or not _allowed(context, message.chat.id):
        return
    responder = TelegramResponder(context.bot, message)
    chat = message.chat

    async def scan() -> list[str]:
        async with context.bot_data["lock"]:
            return await scan_repeats(
                context.bot_data["store"],
                responder,
                chat.id,
                chat.username,
                forum=bool(chat.is_forum),
                general=general,
            )

    await run_scan(responder, chat.id, scan)


async def on_scan_links(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/scan_links (or /scan-links): list every link posted more than once in the topics (not General)."""
    await _scan_links(update, context, general=False)


async def on_scan_general_links(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/scan_general_links: list every link posted more than once in the General topic."""
    await _scan_links(update, context, general=True)


async def _hashtags(update: Update, context: ContextTypes.DEFAULT_TYPE, links: bool) -> None:
    message = update.effective_message
    if not message or not _allowed(context, message.chat.id):
        return
    responder = TelegramResponder(context.bot, message)
    chat = message.chat

    async def scan() -> list[str]:
        async with context.bot_data["lock"]:
            return await list_hashtags(
                context.bot_data["store"],
                responder,
                chat.id,
                chat.username,
                forum=bool(chat.is_forum),
                links=links,
            )

    await run_scan(responder, chat.id, scan)


async def on_hashtags(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/hashtags: list every hashtag and how many posts use it (General topic left out)."""
    await _hashtags(update, context, links=False)


async def on_hashtag_links(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/hashtag_links: list every hashtag with a link to each post using it (General topic left out)."""
    await _hashtags(update, context, links=True)


# Shown by /help, and sent to Telegram at startup for the "/" command menu.
COMMANDS = [
    ("help", "Show the bot's commands"),
    ("scan_links", "List every link posted more than once in the topics, with a link to each copy"),
    ("scan_general_links", "List every link posted more than once in General, with a link to each copy"),
    ("hashtags", "List every hashtag used in the topics, with how many posts use it"),
    ("hashtag_links", "List every hashtag used in the topics, with a link to each post"),
]

HELP_TEXT = (
    "I reply when a message repeats a link posted before, or uses a hashtag nobody has used yet "
    "(hashtags in General don't count).\n\nCommands:\n"
    + "\n".join(f"/{name} - {description}" for name, description in COMMANDS)
)


async def on_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/help: list the bot's commands."""
    message = update.effective_message
    if not message or not _allowed(context, message.chat.id):
        return
    await TelegramResponder(context.bot, message).reply(HELP_TEXT)


# Telegram command names can't contain "-", so "/scan-links" arrives as plain text.
SCAN_LINKS_TEXT = filters.Regex(r"^/scan-links(@\w+)?\s*$")


async def recheck_loop(app: Application, interval: float, days: float, pause: float = 0.2) -> None:
    """Every ``interval`` seconds, look for deletions behind warnings posted in the last ``days`` days."""
    store: Store = app.bot_data["store"]
    lock: asyncio.Lock = app.bot_data["lock"]
    responder = TelegramResponder(app.bot)
    usernames: dict[int, str | None] = {}
    while True:
        await asyncio.sleep(interval)
        since = int(time.time() - days * 86400)
        for chat_id in app.bot_data["allowed_chats"] or store.warning_chats():
            try:
                if chat_id not in usernames:
                    usernames[chat_id] = (await app.bot.get_chat(chat_id)).username
                await recheck(store, responder, chat_id, usernames[chat_id], since, lock=lock, pause=pause)
            except Exception:
                log.exception("Re-check of chat %s failed", chat_id)


def parse_chat_ids(raw: str) -> set[int]:
    return {int(part) for part in raw.replace(" ", "").split(",") if part}


def build_app(
    token: str, store: Store, allowed_chats: set[int], recheck_minutes: float = 0, recheck_days: float = 7
) -> Application:
    background: list[asyncio.Task] = []

    async def start_recheck(app: Application) -> None:
        try:
            await app.bot.set_my_commands([BotCommand(name, desc) for name, desc in COMMANDS])
        except TelegramError as err:
            log.warning("Could not set the command menu (%s)", err)
        if recheck_minutes > 0:
            background.append(asyncio.create_task(recheck_loop(app, recheck_minutes * 60, recheck_days)))

    async def stop_recheck(app: Application) -> None:
        for task in background:
            task.cancel()

    app = Application.builder().token(token).post_init(start_recheck).post_stop(stop_recheck).build()
    app.bot_data["store"] = store
    app.bot_data["allowed_chats"] = allowed_chats
    app.bot_data["lock"] = asyncio.Lock()  # one handler or sweep step touches the db/warnings at a time
    groups = filters.ChatType.GROUPS
    # Registered before the catch-all so a command isn't also treated as a regular message.
    app.add_handler(CommandHandler("help", on_help, filters=groups & filters.UpdateType.MESSAGE))
    app.add_handler(CommandHandler("scan_links", on_scan_links, filters=groups & filters.UpdateType.MESSAGE))
    app.add_handler(MessageHandler(groups & filters.UpdateType.MESSAGE & SCAN_LINKS_TEXT, on_scan_links))
    app.add_handler(
        CommandHandler("scan_general_links", on_scan_general_links, filters=groups & filters.UpdateType.MESSAGE)
    )
    app.add_handler(CommandHandler("hashtags", on_hashtags, filters=groups & filters.UpdateType.MESSAGE))
    app.add_handler(
        CommandHandler("hashtag_links", on_hashtag_links, filters=groups & filters.UpdateType.MESSAGE)
    )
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
    db_path = os.environ.get("DB_PATH", "data/link_watcher.db")
    archive_dir = os.environ.get("ARCHIVE_DIR", "archive")
    allowed = parse_chat_ids(os.environ.get("ALLOWED_CHAT_IDS", ""))
    recheck_minutes = float(os.environ.get("RECHECK_MINUTES", "10"))
    recheck_days = float(os.environ.get("RECHECK_DAYS", "7"))
    if not allowed:
        log.warning("ALLOWED_CHAT_IDS is empty: the bot will work in ANY group it is added to")
    log.info("Starting, db=%s archive=%s allowed_chats=%s", db_path, archive_dir, sorted(allowed) or "any")

    store = Store(db_path)
    import_archive_dir(store, archive_dir)
    app = build_app(token, store, allowed, recheck_minutes, recheck_days)
    app.run_polling(allowed_updates=[Update.MESSAGE, Update.EDITED_MESSAGE])


if __name__ == "__main__":
    main()
