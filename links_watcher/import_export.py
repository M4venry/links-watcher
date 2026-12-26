"""Seed the database from Telegram Desktop chat exports (JSON).

The bot only sees messages posted after it joins. To make it aware of older
links/hashtags: Telegram Desktop -> group -> ⋮ -> Export chat history ->
format "Machine-readable JSON" (media can be unchecked), and drop the
resulting folder into ./archive/. The bot imports every new
archive/**/result.json on startup (each file only once).

Manual use:
    links-watcher-import archive/            # a folder of exports
    links-watcher-import path/to/result.json # a single export
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import sys
from pathlib import Path

from . import relmark
from .checker import normalize_all
from .normalize import DESIGN_MARK, is_design_reference, with_design_mark
from .store import Store

log = logging.getLogger("links_watcher")


def chat_id_from_export(data: dict) -> int:
    raw = int(data["id"])
    if raw < 0:
        return raw
    if "supergroup" in data.get("type", "") or "channel" in data.get("type", ""):
        return int(f"-100{raw}")
    return -raw


def _entities(msg: dict) -> tuple[list[str], list[str]]:
    urls, tags = [], []
    entities = msg.get("text_entities") or []
    # The lines of relations under one of the bot's posts are not the post's links: find them the
    # way a live message is read (an export gives pieces of text, not offsets).
    text, placed, starts = "", [], []
    for ent in entities:
        piece = str(ent.get("text", ""))
        starts.append(relmark.utf16_len(text))
        placed.append({"type": ent.get("type"), "offset": starts[-1], "url": ent.get("href")})
        text += piece
    own = relmark.own_spans(text, placed)
    for ent, following, at in zip(entities, [*entities[1:], {}], starts):
        if any(start <= at < end for start, end in own):
            continue
        kind = ent.get("type")
        if kind == "link":
            # Telegram leaves a lone "#" out of the link: it then opens the next piece of text.
            urls.append(with_design_mark(ent.get("text", ""), following.get("text", "")))
        elif kind == "text_link" and ent.get("href"):
            urls.append(ent["href"])
        elif kind == "hashtag":
            tags.append(ent.get("text", ""))
    return urls, tags


def _topic_resolver(messages: list[dict]):
    """Exports don't store a topic id. Recover it by walking reply chains up to the
    'topic_created' service message that roots each topic. Replies that carry an
    explicit reply_to_peer_id are quote-replies that may cross topics, so the
    chain is not trusted past them (the topic is left unknown)."""
    parent = {
        m["id"]: m.get("reply_to_message_id")
        for m in messages
        if "reply_to_peer_id" not in m
    }
    roots = {m["id"] for m in messages if m.get("action") == "topic_created"}
    cache: dict[int, int | None] = {}

    def resolve(message_id: int) -> int | None:
        chain, current, found = [], message_id, None
        while True:
            if current in cache:
                found = cache[current]
                break
            chain.append(current)
            up = parent.get(current)
            if up is None or up in chain:
                break
            if up in roots:
                found = up
                break
            current = up
        for mid in chain:
            cache[mid] = found
        return found

    return resolve


def import_export(
    store: Store, data: dict, chat_id: int | None = None, *, remark: bool = False
) -> tuple[int, int]:
    """Load one export. Messages the bot already knows (seen live) are left alone.

    The one exception, with ``remark``: a link stored without its design-reference "#" gets it, if
    the export shows the mark. Versions from before design references existed dropped a "#" that
    Telegram had left outside the link, and an export is the only record of it.
    """
    chat_id = chat_id if chat_id is not None else chat_id_from_export(data)
    all_messages = data.get("messages", [])
    resolve_topic = _topic_resolver(all_messages)
    count = 0
    for msg in sorted((m for m in all_messages if m.get("type") == "message"), key=lambda m: m["id"]):
        keys, tags = normalize_all(*_entities(msg))
        if not keys and not tags or store.was_archived(chat_id, msg["id"]):
            continue  # nothing to store, or a post an admin archived: it must not come back to life
        if store.has_message(chat_id, msg["id"]):
            for key, raw in keys.items() if remark else ():
                if is_design_reference(key):
                    store.replace_link_key(chat_id, msg["id"], key.removesuffix(DESIGN_MARK), key, raw)
            continue
        ts = int(msg.get("date_unixtime") or 0)
        store.save_message(chat_id, msg["id"], resolve_topic(msg["id"]), keys, tags, ts)
        count += 1
    return chat_id, count


def import_file(store: Store, path: Path, chat_id: int | None = None, force: bool = False) -> bool:
    raw = path.read_bytes()
    sha = hashlib.sha256(raw).hexdigest()
    if store.was_imported(sha) and not force:
        log.debug("Already imported %s", path)
        return False
    data = json.loads(raw)
    # Marks are only restored the first time an export is read: on a re-read, what the bot has
    # seen since (say, an edit that removed the "#") is newer than the export.
    cid, count = import_export(store, data, chat_id, remark=not store.was_imported(sha))
    store.mark_imported(sha, str(path), cid, count)
    links, tags = store.stats(cid)
    log.info(
        "Imported %s: %d messages with links/hashtags (chat %s now has %d links, %d hashtags)",
        path, count, cid, links, tags,
    )
    return True


def import_archive_dir(store: Store, directory: str | Path, force: bool = False) -> int:
    """Import every export under ``directory``. With ``force``, re-read files already imported too.

    Returns how many files were read. Re-reading is safe: messages the bot already knows (seen live,
    or from an earlier export) are never overwritten, so this only fills in what's missing.
    """
    directory = Path(directory)
    if not directory.is_dir():
        log.info("No archive folder at %s, skipping history import", directory)
        return 0
    imported = 0
    for path in sorted(directory.rglob("result.json")):
        try:
            imported += import_file(store, path, None, force)
        except (OSError, ValueError, KeyError) as err:
            log.error("Could not import %s: %s", path, err)
    return imported


def main(argv: list[str] | None = None) -> None:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("path", help="a result.json, or a folder searched for result.json files")
    parser.add_argument("--db", default=os.environ.get("DB_PATH", "data/links_watcher.db"))
    parser.add_argument("--chat-id", type=int, help="override chat id (e.g. -1001234567890)")
    parser.add_argument("--force", action="store_true", help="re-import files already imported")
    args = parser.parse_args(argv)

    store = Store(args.db)
    store.upgrade()
    path = Path(args.path)
    if path.is_dir():
        if args.chat_id:
            for p in sorted(path.rglob("result.json")):
                import_file(store, p, args.chat_id, args.force)
        else:
            import_archive_dir(store, path, force=args.force)
    else:
        if not import_file(store, path, args.chat_id, args.force):
            print(f"{path} was already imported (use --force to redo)")
    store.close()


if __name__ == "__main__":
    main(sys.argv[1:])
