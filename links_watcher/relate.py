"""``links-watcher relate``, ``unrelate``, ``relations`` and ``relations-write``.

    links-watcher relate LINK LINK --kind {alternative,complement,related} [--change] [--dry-run]
    links-watcher relate --batch PATH [--change] [--dry-run]
    links-watcher unrelate LINK LINK [--dry-run]
    links-watcher relations [LINK ...]
    links-watcher relations-write MESSAGE [MESSAGE ...] | --all [--force] [--dry-run]

One link of the dictionary can point to another as its ``alternative`` (they compete, you would
pick one), its ``complement`` (they work well together) or as ``related`` (close by, neither of the
two). A relation is set once and holds in both directions; two links have at most one.

LINK is a link in any spelling (compared as the duplicate check compares links), or a post: its
message id or its ``https://t.me/c/...`` link, which stands for the address under the post's title.

The order of work is always the same. First every pair is checked, and one that fails stops
everything with nothing changed. Then the relations are written to the database, all of them in
one transaction. Then each post that keeps one of the links is edited, once, to carry its lines.
The database is what counts: a post that could not be edited is named, and the same command, or
``relations-write``, puts it right, without touching the posts that already read right.

stdout, tab-separated, one line for each pair and then one for each post:

    related|changed|unchanged   kind   link   link   [was:<kind>]
    unrelated|not-related       kind   link   link
    written|cleared|unchanged|not-editable|refused   link to the post

``not-editable``: a post the bot did not send. The relation is kept and shows on the other end.
Exit codes are those of the other commands (see ``manage``), and 9: the relations are recorded,
but Telegram refused to write a post's lines.
"""

from __future__ import annotations

import argparse
import json
import time
from collections.abc import Mapping

from . import deadmark, post, relations
from .manage import _REF_RE, Session, out
from .normalize import normalize_url
from .post import EXIT_OK, PostError, say
from .relations import EXIT_NOT_WRITTEN, Graph
from .relmark import KINDS

PAIR_KEYS = ("a", "b", "kind", "change")


def end(session: Session, word: str) -> str:
    """One end of a relation as a link key: from a link, or from a post (its address)."""
    store, chat_id = session.store, session.chat_id
    word = str(word).strip()
    if word.isdigit() or _REF_RE.fullmatch(word):
        ref = session.ref(word)
        keys = store.message_links(chat_id, ref.message_id)
        if not keys:
            raise PostError(f"{session.link(ref)} holds no stored link, so it has no address to relate")
        kept = store.post(chat_id, ref.message_id)
        shown = normalize_url(deadmark.first_address(kept.text) or "") if kept else None
        return shown if shown in keys else keys[0]
    key = None if any(char.isspace() for char in word) else normalize_url(word)
    if key is None:
        raise PostError(f"{word!r} is neither a link nor a post")
    return key


def kept_end(session: Session, key: str) -> None:
    """Refuse a link no post in the topics holds."""
    store, chat_id = session.store, session.chat_id
    if relations.holders(store, chat_id, key):
        return
    if key in store.archived_links(chat_id, [key]):
        raise PostError(f"{key} is not a kept link: it is archived")
    if store.link_candidates(chat_id, key, relations._ANY_MESSAGE):
        raise PostError(f"{key} is not a kept link: only a post in General or in an ignored topic holds it")
    raise PostError(f"{key} is not a kept link: no post holds it")


def read_pairs(source: str) -> list[dict]:
    """The pairs of a file: a JSON array of objects, or one JSON object per line."""
    raw = post.read_source(source, "batch")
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
        raise PostError("the batch holds no pairs")
    for number, item in enumerate(items, 1):
        if not isinstance(item, dict):
            raise PostError(f"batch item {number} is not a JSON object")
        if unknown := sorted(set(item) - set(PAIR_KEYS)):
            raise PostError(f"batch item {number} has unknown key(s) {', '.join(unknown)} (known: {', '.join(PAIR_KEYS)})")
        for key in ("a", "b"):
            if type(item.get(key)) not in (str, int):
                raise PostError(f'batch item {number} needs "{key}": a link, or a post (message id or link)')
        if item.get("kind") not in KINDS:
            raise PostError(f'batch item {number}: "kind" must be one of {", ".join(KINDS)}')
        if not isinstance(item.get("change", False), bool):
            raise PostError(f'batch item {number}: "change" must be true or false')
    return items


# --- writing the posts -------------------------------------------------------------


def preview(session: Session, message_ids: list[int], graph: Graph, *, force: bool = False) -> None:
    """For a dry run: what each post would be left carrying."""
    store, chat_id = session.store, session.chat_id
    for message_id in message_ids:
        link = relations.post_link(store, chat_id, message_id)
        result, rendered, lines = relations.plan(store, chat_id, message_id, graph, force=force)
        if result.state == "not-editable":
            say(f"dry run: {link} was not sent by the bot and cannot be edited; the relation would show on the other end only")
        elif rendered is None:
            say(f"dry run: {link} would stay as it is")
        elif not lines.text:
            say(f"dry run: {link} would lose its lines of relations and read as before them")
        else:
            say(f"dry run: {link} would carry:")
            for line in lines.text.split("\n"):
                say(f"  | {line}")
        if result.cut:
            say(f"dry run: {link} is too near Telegram's limit: {result.cut} name(s) would be left out")


def write_posts(session: Session, message_ids: list[int], graph: Graph, *, force: bool = False, every: bool = False) -> int:
    """Edit each post once so that it carries its lines, paced to Telegram's limit. Returns the exit code.

    A refusal is reported and the next post is tried; a failed connection stops the run, since
    nothing is known then. ``every``: print a line for a post with nothing to write as well.
    """
    store, chat_id = session.store, session.chat_id
    code = EXIT_OK
    edits = 0
    for position, message_id in enumerate(message_ids):
        link = relations.post_link(store, chat_id, message_id)
        try:
            if relations.plan(store, chat_id, message_id, graph, force=force)[1] is not None:
                if edits:
                    time.sleep(post.BATCH_PAUSE)
                edits += 1
            result = relations.sync(store, session.token, chat_id, message_id, graph, force=force)
        except relations.NotWritten as err:
            say(f"error: {link}: {err}; its lines were not written (the relations themselves are recorded)")
            out("refused", link)
            code = EXIT_NOT_WRITTEN
            continue
        except PostError as err:
            rest = len(message_ids) - position
            say(f"error: {link}: {err}")
            say(
                f"{rest} post(s) were not looked at; the relations themselves are recorded. "
                "Run the same command again: posts that already read right are left alone"
            )
            return err.code
        if result.state == "not-editable":
            say(f"{link} was not sent by the bot, so it cannot be edited: the relation is kept and shows on the other end")
        if result.cut:
            say(f"warning: {link} is too near Telegram's limit: {result.cut} name(s) are left out of its lines")
        if result.state != "none" or every:
            out(result.state, link)
    if code == EXIT_NOT_WRITTEN:
        say("to try the refused posts again: links-watcher relations-write --all")
    return code


# --- relate ------------------------------------------------------------------------


def run_relate(args: argparse.Namespace, config: Mapping[str, str]) -> int:
    single = args.batch is None
    session = Session(config)
    try:
        store, chat_id = session.store, session.chat_id
        if single:
            items = [{"a": args.links[0], "b": args.links[1], "kind": args.kind}]
        else:
            items = read_pairs(args.batch)
        graph = Graph.load(store, chat_id)
        planned = Graph(graph.pairs())
        pairs: list[tuple[str, str, str, str | None]] = []
        failed: list[tuple[int, PostError]] = []
        seen: dict[tuple[str, str], int] = {}
        for number, item in enumerate(items, 1):
            try:
                a, b, kind = end(session, item["a"]), end(session, item["b"]), item["kind"]
                if a == b:
                    raise PostError(f"a link cannot be related to itself: {a}")
                kept_end(session, a)
                kept_end(session, b)
                pair = (min(a, b), max(a, b))
                if pair in seen:
                    raise PostError(f"{a} and {b} are also the pair of item {seen[pair]}")
                was = graph.kind(a, b)
                if was is not None and was != kind and not (args.change or item.get("change")):
                    raise PostError(f"{a} and {b} are already related as {was}; to make them {kind}, say --change")
            except PostError as err:
                if single:
                    raise PostError(f"{err}; nothing changed", err.code) from None
                say(f"item {number}: error: {err}")
                failed.append((number, err))
                continue
            seen[pair] = number
            planned.set(a, b, kind)
            pairs.append((a, b, kind, was))
        if failed:
            numbers = ", ".join(str(number) for number, _ in failed)
            raise PostError(
                f"{len(failed)} of {len(items)} pair(s) failed the checks (item {numbers}); nothing changed",
                failed[0][1].code,
            )
        touched = relations.posts_of(store, chat_id, [key for a, b, _kind, _was in pairs for key in (a, b)])
        if args.dry_run:
            for a, b, kind, was in pairs:
                if was == kind:
                    say(f"dry run: {a} and {b} are already related as {kind}")
                elif was is not None:
                    say(f"dry run: {a} and {b} would change from {was} to {kind}")
                else:
                    say(f"dry run: {a} and {b} would be related as {kind}")
            preview(session, touched, planned)
            say("dry run: nothing changed, nothing sent")
            return EXIT_OK
        if changes := [(a, b, kind) for a, b, kind, was in pairs if was != kind]:
            store.set_relations(chat_id, changes, int(time.time()))  # all of them, or none
        for a, b, kind, was in pairs:
            if was == kind:
                out("unchanged", kind, a, b)
            elif was is not None:
                out("changed", kind, a, b, f"was:{was}")
            else:
                out("related", kind, a, b)
        if not single:
            say(f"{len(changes)} relation(s) recorded, {len(pairs) - len(changes)} already there; {len(touched)} post(s) to look at")
        return write_posts(session, touched, Graph.load(store, chat_id))
    finally:
        session.close()


# --- unrelate ----------------------------------------------------------------------


def run_unrelate(args: argparse.Namespace, config: Mapping[str, str]) -> int:
    session = Session(config)
    try:
        store, chat_id = session.store, session.chat_id
        a, b = end(session, args.links[0]), end(session, args.links[1])
        graph = Graph.load(store, chat_id)
        kind = graph.kind(a, b)
        if kind is None:
            say(f"{a} and {b} are not related; nothing changed")
            out("not-related", "-", a, b)
            return EXIT_OK
        touched = relations.posts_of(store, chat_id, [a, b])
        if args.dry_run:
            graph.remove(a, b)
            say(f"dry run: {a} and {b} ({kind}) would be related no more")
            preview(session, touched, graph)
            say("dry run: nothing changed, nothing sent")
            return EXIT_OK
        store.delete_relation(chat_id, a, b)
        out("unrelated", kind, a, b)
        return write_posts(session, touched, Graph.load(store, chat_id))
    finally:
        session.close()


# --- relations (the list) ----------------------------------------------------------


def run_list(args: argparse.Namespace, config: Mapping[str, str]) -> int:
    """One line for each relation: kind, the two links, the post of each (or -), and shown or hidden."""
    session = Session(config, online=False)
    try:
        store, chat_id = session.store, session.chat_id
        only = [end(session, word) for word in args.links]
        found = 0
        pairs = sorted(Graph.load(store, chat_id).pairs(), key=lambda pair: (KINDS.index(pair.kind), pair.a, pair.b))
        for pair in pairs:
            if only and pair.a not in only and pair.b not in only:
                continue
            found += 1
            posts = [relations.holders(store, chat_id, key) for key in (pair.a, pair.b)]
            links = [relations.post_link(store, chat_id, refs[0].message_id) if refs else "-" for refs in posts]
            out(pair.kind, pair.a, pair.b, *links, "shown" if all(posts) else "hidden")
        if not found:
            say("no relation" + (" for " + ", ".join(only) if only else "s recorded"))
        return EXIT_OK
    finally:
        session.close()


# --- relations-write ---------------------------------------------------------------


def run_write(args: argparse.Namespace, config: Mapping[str, str]) -> int:
    """Write the lines of posts anew from the database: for an edit that failed on the way, or a new look."""
    session = Session(config)
    try:
        store, chat_id = session.store, session.chat_id
        graph = Graph.load(store, chat_id)
        if args.all:
            keys = [key for pair in graph.pairs() for key in (pair.a, pair.b)]
            ids = sorted({*relations.posts_of(store, chat_id, keys), *store.relation_line_posts(chat_id)})
            say(f"{len(ids)} post(s) keep a related link or carry lines")
        else:
            ids = [ref.message_id for ref in session.refs(args.messages)]
        if args.dry_run:
            preview(session, ids, graph, force=args.force)
            say("dry run: nothing changed, nothing sent")
            return EXIT_OK
        return write_posts(session, ids, graph, force=args.force, every=not args.all)
    finally:
        session.close()

