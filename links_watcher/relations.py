"""Links that point to each other, and the lines that say so in the posts.

The database holds the relations (table ``relations``), by link key and never by message: one row
for a pair, in both directions. This module works out, from those rows alone, the lines a post is
to carry, and brings a post in line with them:

* ``names_for``: the other ends a post shows. An end shows only while a post in the topics holds
  its link, so a relation of a deleted or archived link is kept but not shown, and shows again when
  the link is posted anew. A post marked as a dead link stays shown, its name struck through.
* ``outgoing``: what Telegram is sent for a post: its text, the dead-link mark if it has one, and
  the lines. Everything that sends a post's text (``edit``, ``move``, ``dead``, ``alive``) goes
  through here, so none of them wipes the lines.
* ``sync``: edit one post so that it carries the lines the database asks for. What was written is
  remembered (table ``relation_lines``), so a post that already reads right is not edited again.
* ``refresh``: ``sync`` for the posts a command touched, for the commands that are not about
  relations (a moved post has a new number, an edited one maybe a new title).

Nothing is worked out from other relations or from hashtags: a line holds what a row says.

The commands (``relate``, ``unrelate``, ``relations``, ``relations-write``) are in ``relate``; the
look of the lines is in ``relmark``.
"""

from __future__ import annotations

import sys
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass

from . import deadmark, post, relmark
from .checker import message_link
from .deadmark import Rendered
from .normalize import DESIGN_MARK
from .post import MAX_TEXT_LEN, PostError, TelegramRefused
from .relmark import KINDS, Block, Name
from .store import GENERAL_TOPIC_ID, MessageRef, Relation, Store

EXIT_NOT_WRITTEN = 9  # the relations are recorded, but a post could not be given its lines
_ANY_MESSAGE = sys.maxsize


class NotWritten(PostError):
    """Telegram refused to write a post's lines; the database is unchanged by it."""

    def __init__(self, message: str):
        super().__init__(message, EXIT_NOT_WRITTEN)


class Graph:
    """The relations of a chat, in memory: read once, asked many times, changed for a dry run."""

    def __init__(self, relations: Iterable[Relation] = ()):
        self.by_key: dict[str, dict[str, str]] = {}
        for relation in relations:
            self.set(relation.a, relation.b, relation.kind)

    @classmethod
    def load(cls, store: Store, chat_id: int) -> Graph:
        return cls(store.relations(chat_id))

    def __bool__(self) -> bool:
        return bool(self.by_key)

    def kind(self, a: str, b: str) -> str | None:
        return self.by_key.get(a, {}).get(b)

    def others(self, key: str) -> dict[str, str]:
        """The links ``key`` points to (and that point to it), each with the kind."""
        return self.by_key.get(key, {})

    def set(self, a: str, b: str, kind: str) -> None:
        self.by_key.setdefault(a, {})[b] = kind
        self.by_key.setdefault(b, {})[a] = kind

    def remove(self, a: str, b: str) -> None:
        for one, other in ((a, b), (b, a)):
            self.by_key.get(one, {}).pop(other, None)
            if not self.by_key.get(one, True):
                del self.by_key[one]

    def pairs(self) -> list[Relation]:
        return [
            Relation(a, b, kind) for a, others in sorted(self.by_key.items()) for b, kind in sorted(others.items()) if a < b
        ]


def holders(store: Store, chat_id: int, key: str) -> list[MessageRef]:
    """The posts that keep a link: those in the topics, oldest first (as the duplicate check counts)."""
    return store.link_candidates(chat_id, key, _ANY_MESSAGE, topics_only=True)


def is_kept(store: Store, chat_id: int, message_id: int) -> bool:
    """Is this message a post of the topics (not General's, not an ignored topic's)?"""
    if not store.has_message(chat_id, message_id):
        return False
    topic = store.message_topic(chat_id, message_id) or GENERAL_TOPIC_ID
    return topic != GENERAL_TOPIC_ID and not store.is_ignored(topic)


def post_name(store: Store, chat_id: int, message_id: int, key: str) -> str:
    """What a post is called in another post's line: its title without the score, else its address."""
    kept = store.post(chat_id, message_id)
    title = deadmark.title_of(kept.text) if kept else ""
    return relmark.clean_name(title or key.removesuffix(DESIGN_MARK))


def names_for(store: Store, chat_id: int, message_id: int, graph: Graph) -> dict[str, list[Name]]:
    """The other ends a post shows, by kind, each kind's names in alphabetical order."""
    if not graph or not is_kept(store, chat_id, message_id):
        return {}
    found: dict[int, tuple[str, Name]] = {}  # the other post -> (kind, name): a post is named once
    for key in store.message_links(chat_id, message_id):
        for other, kind in graph.others(key).items():
            posts = holders(store, chat_id, other)
            if not posts or any(ref.message_id == message_id for ref in posts):
                continue  # nobody keeps that link now, or this very post does
            ref = posts[0]
            mark = store.dead(chat_id, ref.message_id)
            name = Name(
                post_name(store, chat_id, ref.message_id, other),
                message_link(chat_id, None, ref),
                dead=mark is not None and not mark.sending,
            )
            found.setdefault(ref.message_id, (kind, name))
    names: dict[str, list[Name]] = {}
    for kind in KINDS:
        if mine := sorted((name for k, name in found.values() if k == kind), key=lambda n: (n.text.casefold(), n.url)):
            names[kind] = mine
    return names


def neighbours(store: Store, chat_id: int, message_id: int, graph: Graph | None = None) -> list[int]:
    """The posts whose lines name this post (or would): every post keeping a link it points to."""
    graph = Graph.load(store, chat_id) if graph is None else graph
    if not graph:
        return []
    found: dict[int, None] = {}
    for key in store.message_links(chat_id, message_id):
        for other in graph.others(key):
            for ref in holders(store, chat_id, other):
                found.setdefault(ref.message_id)
    found.pop(message_id, None)
    return list(found)


def posts_of(store: Store, chat_id: int, keys: Iterable[str]) -> list[int]:
    """Every post keeping one of these links, each once, oldest first."""
    return sorted({ref.message_id for key in dict.fromkeys(keys) for ref in holders(store, chat_id, key)})


# --- the text that is sent ---------------------------------------------------------


def compose(store: Store, chat_id: int, message_id: int, base: Rendered, graph: Graph | None = None) -> tuple[Rendered, Block]:
    """``base`` (a post as it would be sent without relations) with the post's lines under it.

    The lines take the room the post leaves below Telegram's limit and no more: the post itself is
    never shortened for them (see ``relmark.block``).
    """
    graph = Graph.load(store, chat_id) if graph is None else graph
    names = names_for(store, chat_id, message_id, graph)
    if not names:
        return base, Block()
    room = MAX_TEXT_LEN - post.utf16_len(base.text) - post.utf16_len(relmark.GAP)
    lines = relmark.block(names, room)
    if not lines.text:
        return base, lines
    return Rendered(*relmark.append(base.text, base.entities, lines)), lines


def outgoing(store: Store, chat_id: int, message_id: int, text: str, graph: Graph | None = None) -> tuple[Rendered, Block]:
    """What Telegram is sent for a post of the bot with this kept text: the dead-link mark if it
    has one, and its lines of relations. Also returns the lines, to be remembered once it is out."""
    return compose(store, chat_id, message_id, deadmark.outgoing(store, chat_id, message_id, text), graph)


def remember(store: Store, chat_id: int, message_id: int, lines: Block) -> None:
    """Note the lines a post was just sent with."""
    if lines.signature != store.relation_lines(chat_id, message_id):
        store.save_relation_lines(chat_id, message_id, lines.signature)


# --- bringing a post in line -------------------------------------------------------


@dataclass(frozen=True)
class Synced:
    """How a post stands after ``sync``:

    ``written`` (its lines were edited in), ``cleared`` (its last line was taken off),
    ``unchanged`` (it already read right), ``none`` (it has no relation to show and carries no
    line), ``not-editable`` (it should carry lines, but the bot did not send it).
    """

    state: str
    cut: int = 0  # names left out: the post is too near Telegram's limit


def plan(store: Store, chat_id: int, message_id: int, graph: Graph, *, force: bool = False) -> tuple[Synced, Rendered | None, Block]:
    """What ``sync`` would do, from the database alone: the state it would end in, and what it would send."""
    kept = store.post(chat_id, message_id)
    if kept is None:
        wanted = names_for(store, chat_id, message_id, graph)
        return Synced("not-editable" if wanted else "none"), None, Block()
    rendered, lines = outgoing(store, chat_id, message_id, kept.text, graph)
    written = store.relation_lines(chat_id, message_id)
    if lines.signature == written and not (force and written):
        return Synced("unchanged" if written else "none", lines.cut), None, lines
    return Synced("written" if lines.text else "cleared", lines.cut), rendered, lines


def sync(store: Store, token: str, chat_id: int, message_id: int, graph: Graph, *, force: bool = False) -> Synced:
    """Make one post carry the lines the database asks for. Telegram is called only if it must be.

    Raises ``NotWritten`` when Telegram refuses the edit, and ``PostError`` (exit 5) when the
    connection fails: either way nothing is remembered, so the next run tries again.
    """
    result, rendered, lines = plan(store, chat_id, message_id, graph, force=force)
    if rendered is None:
        return result
    payload: dict = {
        "chat_id": chat_id,
        "message_id": message_id,
        "text": rendered.text,
        "link_preview_options": {"is_disabled": True},
    }
    if rendered.entities:
        payload["entities"] = rendered.entities
    try:
        post.call_api(
            token,
            "editMessageText",
            payload,
            unknown="the post may or may not have been edited",
            undone="not done",
        )
    except TelegramRefused as err:
        if "not modified" not in err.description.lower():  # "not modified": it already reads like this
            raise NotWritten(f"Telegram refused the edit: {err.description}") from None
    store.save_relation_lines(chat_id, message_id, lines.signature)
    return result


def refresh(
    store: Store,
    token: str,
    chat_id: int,
    message_ids: Iterable[int],
    note: Callable[[str], None] = post.say,
    graph: Graph | None = None,
) -> int:
    """After a command that is not about relations: rewrite the lines of the posts it touched.

    Never raises: the command has done its own work, so a post that could not be rewritten is a
    warning, with the command that puts it right. Returns how many posts were left unwritten.
    """
    try:
        graph = Graph.load(store, chat_id) if graph is None else graph
        if not graph and not store.relation_line_posts(chat_id):
            return 0  # no relation anywhere: nothing to look at
    except Exception as err:
        note(f"warning: the lines of relations were not looked at ({type(err).__name__}: {err})")
        return 1
    failed = edited = 0
    for message_id in dict.fromkeys(message_ids):
        link = post_link(store, chat_id, message_id)
        try:
            if plan(store, chat_id, message_id, graph)[1] is not None:
                if edited:
                    time.sleep(post.BATCH_PAUSE)
                edited += 1
            result = sync(store, token, chat_id, message_id, graph)
        except Exception as err:
            failed += 1
            note(
                f"warning: the lines of relations of {link} were not rewritten ({err}); "
                f"run: links-watcher relations-write {message_id}"
            )
            continue
        if result.state in ("written", "cleared"):
            note(f"lines of relations of {link}: {result.state}")
        elif result.state == "not-editable":
            note(f"{link} is not a post of the bot: its lines of relations cannot be written")
        if result.cut and result.state == "written":
            note(f"warning: {link} is too near Telegram's limit: {result.cut} name(s) are left out of its lines")
    return failed


def refresh_around(
    store: Store, token: str, chat_id: int, message_id: int, note: Callable[[str], None] = post.say, before: Iterable[int] = ()
) -> int:
    """``refresh`` for a post and the posts that name it. ``before``: those that named it before
    the command changed it. Never raises, like ``refresh``."""
    try:
        around = [message_id, *before, *neighbours(store, chat_id, message_id)]
    except Exception as err:
        note(f"warning: the lines of relations were not looked at ({type(err).__name__}: {err})")
        return 1
    return refresh(store, token, chat_id, around, note)


def post_link(store: Store, chat_id: int, message_id: int) -> str:
    """The link to a message, with the topic the database knows for it."""
    kept = store.post(chat_id, message_id)
    topic = store.message_topic(chat_id, message_id) if store.has_message(chat_id, message_id) else None
    if topic is None and kept is not None:
        topic = kept.thread_id
    return message_link(chat_id, None, MessageRef(message_id, None if topic == GENERAL_TOPIC_ID else topic))
