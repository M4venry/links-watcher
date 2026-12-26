"""``links-watcher relations-check``: show, on the real posts, that lines of relations do no harm.

    links-watcher relations-check [--db PATH] [--chat ID]

For every kept post (a text the command line posted, in a topic the bot checks) the check puts
lines of relations under the text, of all three kinds, naming other kept posts, exactly as
``relate`` would write them, and reads the result back the way the program reads a message:

* the text with the lines taken off is the text that was there, to the letter, and so its title,
  score, addresses, description, ``Note:`` lines and hashtags are what they were (the tier is the
  topic, which nothing here touches);
* the links and hashtags read from the message are those read without the lines: no address
  inside a line (a link to another post, a name that looks like a domain) is taken for a link of
  the post, so none can count as a duplicate or as a new link, and no name adds a hashtag;
* the lines are found again as lines, and the post is not shortened for them: where a post is
  near Telegram's limit, names are left out of the lines, and the check says how many.

Telegram decides what is a link only when a message is sent; here its detection is played by the
same pattern ``post`` uses before sending, run over the whole text, the lines included, as if
Telegram found a link in every name that looks like one.

**It only reads.** The database is opened read-only (SQLite refuses any write on the connection,
and no table is added to a database of an older version), no token is read, and nothing in this
module calls Telegram. stdout: one line per post, ``ok``, ``FAIL`` or ``skipped``, tab-separated.
Exit code 0 when no post failed, 1 otherwise.
"""

from __future__ import annotations

import argparse
import os
import sqlite3
from collections.abc import Mapping

from . import deadmark, post, relations, relmark
from .checker import message_link, normalize_all
from .deadmark import Rendered
from .manage import out
from .normalize import normalize_url
from .post import EXIT_ERROR, EXIT_OK, MAX_TEXT_LEN, PostError, say
from .relmark import KINDS, Name
from .store import GENERAL_TOPIC_ID, MessageRef, Store

NAMES_PER_KIND = 2


def parts(text: str) -> dict[str, object]:
    """A post's text in its parts: title, score, addresses, description, Note lines, hashtags."""
    lines = text.split("\n")
    first = lines[0].rstrip()
    found = deadmark._SCORE_RE.match(first)
    title = (found["title"] if found else first).strip()
    score = found["score"].strip(" \t—–-") if found else ""
    at = 1
    addresses = []
    while at < len(lines) and (spans := post.url_spans(lines[at])):
        addresses += [lines[at][start:end] for start, end in spans]
        at += 1
    body = lines[at:]
    tags: list[str] = []
    while body and body[-1].strip() and all(word.startswith("#") for word in body[-1].split()):
        tags = body.pop().split() + tags
    notes = [line.strip() for line in body if line.strip().startswith(post.BOLD_PREFIXES)]
    description = "\n".join(line for line in body if not line.strip().startswith(post.BOLD_PREFIXES)).strip("\n")
    return {"title": title, "score": score, "addresses": addresses, "description": description, "note": notes, "tags": tags}


def detected(text: str) -> list[dict]:
    """The link and hashtag entities Telegram would add to a text, by ``post``'s own pattern."""
    entities: list[dict] = []
    offset = 0
    for line in text.split("\n"):
        for start, end in post.url_spans(line):
            entities.append({"type": "url", "offset": offset + post.utf16_len(line[:start]), "length": post.utf16_len(line[start:end])})
        rest = post._URL_RE.sub(lambda match: " " * len(match.group()), line)
        for match in post._HASHTAG_RE.finditer(rest):
            if not match.group()[1:].isdigit():
                entities.append({"type": "hashtag", "offset": offset + post.utf16_len(line[: match.start()]), "length": post.utf16_len(match.group())})
        offset += post.utf16_len(line) + 1
    return entities


def read(rendered: Rendered) -> tuple[dict[str, str], list[str]]:
    """The links and hashtags the program stores for a message that reads like this."""
    message = {"text": rendered.text, "entities": [*rendered.entities, *detected(rendered.text)]}
    return normalize_all(*post.extract_from_message(message))


def examine(base: Rendered, names: Mapping[str, list[Name]]) -> tuple[list[str], relmark.Block]:
    """Put lines under one post and read it back. Returns what went wrong (nothing, one hopes) and the lines."""
    room = MAX_TEXT_LEN - post.utf16_len(base.text) - post.utf16_len(relmark.GAP)
    lines = relmark.block(names, room)
    text, entities = relmark.append(base.text, base.entities, lines)
    shown = Rendered(text, entities)
    wrong: list[str] = []
    if not text.startswith(base.text):
        wrong.append("the post itself was changed")
    if post.utf16_len(text) > MAX_TEXT_LEN:
        wrong.append(f"{post.utf16_len(text)} characters, over Telegram's {MAX_TEXT_LEN}")
    seen = [*entities, *detected(text)]
    back = relmark.without_lines(text, seen)
    if back != base.text:
        wrong.append("the text without the lines is not the text that was there")
    before, after = parts(base.text), parts(back)
    wrong += [f"the {name} reads back differently" for name in before if before[name] != after[name]]
    spans = relmark.own_spans(text, seen)
    if len(spans) != (lines.text.count("\n") + 1 if lines.text else 0):
        wrong.append("the lines are not found again as lines")
    keys_before, tags_before = read(base)
    keys_after, tags_after = read(shown)
    if keys_after != keys_before:
        new = [key for key in keys_after if key not in keys_before]
        wrong.append("the links read from the post changed" + (f": {', '.join(new)} would be new" if new else ""))
    if tags_after != tags_before:
        wrong.append("the hashtags read from the post changed")
    inside = [normalize_url(entity["url"]) for entity in lines.entities if entity["type"] == "text_link"]
    if taken := [key for key in inside if key in keys_after and key not in keys_before]:
        wrong.append(f"an address inside the lines is read as a link: {', '.join(taken)}")
    return wrong, lines


def trial_names(kept: list[tuple[int, Name]], position: int, awkward: list[Name]) -> dict[str, list[Name]]:
    """Lines to try on the post at ``position``: the posts after it, two for each kind, and the
    names (a few of them) that Telegram could take for a link or a hashtag."""
    others = [name for _mid, name in kept[position + 1 :] + kept[:position]]
    names: dict[str, list[Name]] = {}
    for number, kind in enumerate(KINDS):  # with few posts the same ones are named again: every kind is tried
        start = number * NAMES_PER_KIND
        chosen = [others[(start + step) % len(others)] for step in range(min(NAMES_PER_KIND, len(others)))]
        if chosen:
            names[kind] = list(dict.fromkeys(chosen))
    own = kept[position][1]
    extra = [name for name in awkward if name != own and all(name not in chosen for chosen in names.values())]
    if extra:
        names["related"] = [*names.get("related", []), *extra]
    if len(names.get("alternative", [])) > 1:  # one name struck through, as for a post marked dead
        first, *rest = names["alternative"]
        names["alternative"] = [Name(first.text, first.url, dead=True), *rest]
    return names


def check_chat(store: Store, chat_id: int, tiers: Mapping[int, int]) -> tuple[int, int, int, int]:
    """Check every kept post of a chat. Returns (checked, failed, near the limit, skipped)."""
    has_dead = store.has_table("dead_links")
    graph = relations.Graph.load(store, chat_id) if store.has_table("relations") else relations.Graph()
    kept: list[tuple[int, Name]] = []
    skipped: list[tuple[str, str]] = []
    for message_id in store.post_ids(chat_id):
        topic = store.post(chat_id, message_id).thread_id or GENERAL_TOPIC_ID
        ref = MessageRef(message_id, None if topic == GENERAL_TOPIC_ID else topic)
        if not relations.is_kept(store, chat_id, message_id):
            why = "holds no link" if not store.message_links(chat_id, message_id) else "in General or an ignored topic"
            skipped.append((message_link(chat_id, None, ref), f"{why}: it gets no lines"))
            continue
        key = store.message_links(chat_id, message_id)[0]
        name = Name(relations.post_name(store, chat_id, message_id, key), message_link(chat_id, None, ref))
        kept.append((message_id, name))
    awkward = [name for _mid, name in kept if any(post.extract_from_text(name.text))][:5]
    failed = near = 0
    for position, (message_id, name) in enumerate(kept):
        text = store.post(chat_id, message_id).text
        try:
            base = deadmark.outgoing(store, chat_id, message_id, text) if has_dead else deadmark.plain(text)
        except PostError:  # a dead-link mark that no longer fits: not this check's business
            base = deadmark.plain(text)
        if len(kept) < 2:
            skipped.append((name.url, "the only kept post: there is no other post to name"))
            continue
        trials = [trial_names(kept, position, awkward)]
        if real := relations.names_for(store, chat_id, message_id, graph):
            trials.append(real)
        wrong: list[str] = []
        cut = count = 0
        for names in trials:
            found, lines = examine(base, names)
            wrong += [reason for reason in found if reason not in wrong]
            cut = max(cut, lines.cut)
            count = max(count, lines.text.count("\n") + 1 if lines.text else 0)
        topic = store.message_topic(chat_id, message_id)
        tier = f"tier={tiers[topic]}" if topic in tiers else f"topic={topic}"
        if wrong:
            failed += 1
            out("FAIL", name.url, tier, "; ".join(wrong))
        else:
            near += bool(cut)
            out("ok", name.url, tier, f"lines={count}", *([f"left-out={cut}"] if cut else []))
    for link, why in skipped:
        out("skipped", link, why)
    return len(kept) if len(kept) > 1 else 0, failed, near, len(skipped)


def run(args: argparse.Namespace, config: Mapping[str, str]) -> int:
    path = args.db or config.get("DB_PATH") or "data/links_watcher.db"
    if not os.path.isfile(path):
        raise PostError(f"no database at {path} (give it with --db, or set DB_PATH)")
    try:
        tiers = {topic: tier for tier, topic in post.parse_tier_topics(config.get("TIER_TOPICS", "")).items()}
    except PostError:
        tiers = {}
    store = Store(path, post.parse_ignored_topics(config.get("IGNORED_TOPIC_IDS", "")), read_only=True)
    try:
        if args.chat is not None:
            chats = [args.chat]
        elif config.get("ALLOWED_CHAT_IDS", "").strip():
            chats = [post.single_chat_id(config["ALLOWED_CHAT_IDS"])]
        else:
            chats = [row[0] for row in store.db.execute("SELECT DISTINCT chat_id FROM posts ORDER BY chat_id")]
        say(f"database {path}, opened read-only; look in use: {next(n for n, look in relmark.LOOKS.items() if look == relmark.LOOK)}")
        checked = failed = near = skipped = 0
        for chat_id in chats:
            found = check_chat(store, chat_id, tiers)
            checked, failed, near, skipped = (a + b for a, b in zip((checked, failed, near, skipped), found))
        say(
            f"{checked} kept post(s) read with lines of relations added: {failed} failed, "
            f"{near} too near Telegram's limit for every name, {skipped} skipped"
        )
        if not checked:
            say("warning: no kept post was found, so nothing was shown (is this the bot's database, and the right chat?)")
        say("nothing was sent and nothing was written")
        return EXIT_ERROR if failed else EXIT_OK
    except sqlite3.Error as err:
        raise PostError(f"database problem ({err}); nothing was written") from None
    finally:
        store.close()
