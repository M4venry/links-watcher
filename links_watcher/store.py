"""SQLite storage.

The Telegram Bot API cannot search a chat's history, so every link and hashtag
the bot sees is recorded here. Lookups are per chat (never per topic), so the
whole group - all topics - is searched.
"""

from __future__ import annotations

import os
import sqlite3
import sys
from collections.abc import Iterable
from dataclasses import dataclass
from urllib.parse import quote

from .normalize import normalize_url

SCHEMA = """
CREATE TABLE IF NOT EXISTS links (
    chat_id     INTEGER NOT NULL,
    url_key     TEXT    NOT NULL,
    message_id  INTEGER NOT NULL,
    thread_id   INTEGER,
    raw_url     TEXT    NOT NULL,
    created_at  INTEGER NOT NULL,
    PRIMARY KEY (chat_id, url_key, message_id)
);
CREATE INDEX IF NOT EXISTS links_by_message ON links (chat_id, message_id);

CREATE TABLE IF NOT EXISTS hashtags (
    chat_id     INTEGER NOT NULL,
    tag         TEXT    NOT NULL,
    message_id  INTEGER NOT NULL,
    thread_id   INTEGER,
    created_at  INTEGER NOT NULL,
    PRIMARY KEY (chat_id, tag, message_id)
);
CREATE INDEX IF NOT EXISTS hashtags_by_message ON hashtags (chat_id, message_id);

-- Warnings the bot posted, so they can be edited/removed when the source changes.
CREATE TABLE IF NOT EXISTS warnings (
    chat_id             INTEGER NOT NULL,
    source_message_id   INTEGER NOT NULL,
    kind                TEXT    NOT NULL,   -- 'link' | 'hashtag' | 'mark' ("#"-marked link in a tier topic) | 'archived'
    warning_message_id  INTEGER NOT NULL,
    text                TEXT    NOT NULL,
    PRIMARY KEY (chat_id, source_message_id, kind)
);

-- Links an admin archived with /archive, one row per link of the archived post. The post itself
-- is deleted and leaves the tables above; nothing that forgets posts ever touches this one.
CREATE TABLE IF NOT EXISTS archived (
    chat_id        INTEGER NOT NULL,
    url_key        TEXT    NOT NULL,
    message_id     INTEGER NOT NULL,   -- the archived post
    thread_id      INTEGER,
    raw_url        TEXT    NOT NULL,
    reason         TEXT    NOT NULL,
    archived_at    INTEGER NOT NULL,
    posted_at      INTEGER NOT NULL,   -- when the post was written
    post_text      TEXT    NOT NULL,   -- the whole post, so nothing is lost with the message
    unarchived_at  INTEGER,            -- set by /unarchive: the record stays, the link is free again
    PRIMARY KEY (chat_id, url_key, message_id)
);
CREATE INDEX IF NOT EXISTS archived_by_message ON archived (chat_id, message_id);

-- The text of every message posted or edited from the command line (links-watcher post / edit).
-- The tables above hold only links and hashtags; this keeps the words, link-less posts included.
CREATE TABLE IF NOT EXISTS posts (
    chat_id     INTEGER NOT NULL,
    message_id  INTEGER NOT NULL,
    thread_id   INTEGER,
    text        TEXT    NOT NULL,
    posted_at   INTEGER NOT NULL,
    edited_at   INTEGER,            -- set by links-watcher edit
    PRIMARY KEY (chat_id, message_id)
);

-- Posts moved to another topic by links-watcher move: a copy is sent there, then the original is
-- removed. The row is written before the copy is sent and kept afterwards, so a run that is
-- repeated (after a dropped connection, say) never sends a second copy.
CREATE TABLE IF NOT EXISTS moves (
    chat_id         INTEGER NOT NULL,
    message_id      INTEGER NOT NULL,   -- the original
    thread_id       INTEGER,            -- the topic it was in (it is forgotten once it is removed)
    target_topic    INTEGER NOT NULL,
    new_message_id  INTEGER,            -- the copy, once it is known to be out
    outcome         TEXT,               -- how the original ended: 'deleted' | 'note'; NULL while unfinished
    started_at      INTEGER NOT NULL,
    PRIMARY KEY (chat_id, message_id)
);

-- Posts marked as dead links by links-watcher dead. The mark is a record of its own: the kept text
-- above stays the unmarked text. For a post the bot sent, the mark is drawn on the message itself
-- (reply_id is NULL); for any other message the bot cannot edit, it is a silent reply under it.
CREATE TABLE IF NOT EXISTS dead_links (
    chat_id     INTEGER NOT NULL,
    message_id  INTEGER NOT NULL,   -- the marked post
    since       TEXT    NOT NULL,   -- the day it was found dead, as 2026-12-31
    reply_id    INTEGER,            -- the bot's reply under a message it did not send
    sending     INTEGER NOT NULL DEFAULT 0,   -- 1: that reply was being sent when a run stopped
    PRIMARY KEY (chat_id, message_id)
);

-- Links that point to each other (links-watcher relate). One row holds both directions: the two
-- ends are link keys, the same normal form the duplicate check uses, the smaller one first. A pair
-- has at most one kind. Rows are never tied to a message: a link that leaves the posts (deleted,
-- archived) keeps its rows, which show again when it is posted anew.
CREATE TABLE IF NOT EXISTS relations (
    chat_id     INTEGER NOT NULL,
    key_a       TEXT    NOT NULL,
    key_b       TEXT    NOT NULL,
    kind        TEXT    NOT NULL,   -- 'alternative' | 'complement' | 'related'
    created_at  INTEGER NOT NULL,
    PRIMARY KEY (chat_id, key_a, key_b),
    CHECK (key_a < key_b)
);
CREATE INDEX IF NOT EXISTS relations_by_b ON relations (chat_id, key_b);

-- The lines of relations as they were last written on a post, so that a post is edited only when
-- its lines differ from what the relations above ask for. No row: the post carries no such line.
CREATE TABLE IF NOT EXISTS relation_lines (
    chat_id     INTEGER NOT NULL,
    message_id  INTEGER NOT NULL,
    lines       TEXT    NOT NULL,
    PRIMARY KEY (chat_id, message_id)
);

-- Chat exports already loaded (by content hash), so each is imported once.
CREATE TABLE IF NOT EXISTS imports (
    sha256       TEXT PRIMARY KEY,
    path         TEXT NOT NULL,
    chat_id      INTEGER NOT NULL,
    messages     INTEGER NOT NULL,
    imported_at  INTEGER NOT NULL DEFAULT (strftime('%s', 'now'))
);
"""


# In a forum, messages outside any topic belong to General (topic id 1; the Bot API leaves the id
# out). Messages imported from an export whose topic couldn't be worked out are stored the same way.
GENERAL_TOPIC_ID = 1
# Stored in PRAGMA user_version; bump it when the rules for link keys change, so that
# ``Store.upgrade`` re-keys what older versions stored. 1: "#"-marked design references.
SCHEMA_VERSION = 1
BUSY_TIMEOUT = 30.0  # seconds a write waits for another process's transaction to end
_TOPIC = f"COALESCE({{}}thread_id, {GENERAL_TOPIC_ID})"  # a row's topic, General included


@dataclass(frozen=True)
class MessageRef:
    message_id: int
    thread_id: int | None = None


@dataclass(frozen=True)
class Warning:
    message_id: int
    text: str


@dataclass(frozen=True)
class Archived:
    """An archived link: where it was posted, when it was archived, and why."""

    key: str
    raw_url: str
    reason: str
    archived_at: int
    message_id: int
    thread_id: int | None = None


@dataclass(frozen=True)
class Post:
    """The kept text of a message the command line posted or edited."""

    text: str
    thread_id: int | None
    posted_at: int
    edited_at: int | None = None


@dataclass(frozen=True)
class Move:
    """A post's move to another topic, finished (``outcome`` is set) or not."""

    target_topic: int
    new_message_id: int | None = None
    outcome: str | None = None
    thread_id: int | None = None  # the topic the original was in


@dataclass(frozen=True)
class Dead:
    """A post marked as a dead link: since which day, and the reply that says so (if there is one)."""

    since: str  # YYYY-MM-DD
    reply_id: int | None = None
    sending: bool = False  # the reply may or may not be out: a run stopped while sending it


@dataclass(frozen=True)
class Relation:
    """Two links that point to each other; ``a`` and ``b`` are link keys, ``a`` the smaller."""

    a: str
    b: str
    kind: str
    created_at: int = 0

    def other(self, key: str) -> str:
        return self.b if key == self.a else self.a


class Store:
    """``ignored_topics``: topics the bot must not see. Their rows stay in the database (so taking
    a topic off the list brings its posts back) but every lookup of the chat's history skips them.
    Only the per-message accessors (``message_*``, ``has_message``, warnings) still reach them.
    """

    def __init__(self, path: str, ignored_topics: Iterable[int] = (), *, read_only: bool = False):
        self.ignored_topics = frozenset(int(topic) for topic in ignored_topics)
        if read_only:
            # For a check that must not change a thing: SQLite itself refuses every write on this
            # connection, and no table is added, so a database of an older version stays one.
            self.db = sqlite3.connect(f"file:{quote(os.path.abspath(path))}?mode=ro", uri=True, timeout=BUSY_TIMEOUT)
            self.db.execute("PRAGMA query_only = ON")
            return
        if path != ":memory:":
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        # The bot and the command line write to the same file: wait out the other writer's
        # (short) transaction instead of failing with "database is locked".
        self.db = sqlite3.connect(path, timeout=BUSY_TIMEOUT)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)

    def has_table(self, name: str) -> bool:
        """Does the database hold this table? (One opened read-only may be of an older version.)"""
        row = self.db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)).fetchone()
        return row is not None

    def close(self) -> None:
        self.db.close()

    def is_ignored(self, thread_id: int | None) -> bool:
        """Is this topic on the ignore list? (No topic id means General.)"""
        return (thread_id or GENERAL_TOPIC_ID) in self.ignored_topics

    def _scope(self, where: str | None = None, alias: str = "") -> str:
        """SQL that narrows rows to the visible ones: never an ignored topic, and with ``where``
        only the ``"topics"`` (a forum's General left out) or only ``"general"``."""
        topic = _TOPIC.format(alias)
        sql = ""
        if self.ignored_topics:
            sql += f" AND {topic} NOT IN ({', '.join(map(str, sorted(self.ignored_topics)))})"
        if where == "topics":
            sql += f" AND {topic} != {GENERAL_TOPIC_ID}"
        elif where == "general":
            sql += f" AND {topic} = {GENERAL_TOPIC_ID}"
        return sql

    # --- lookups ---------------------------------------------------------

    def all_message_ids(self, chat_id: int, *, topics_only: bool = False) -> list[int]:
        """Every message with a link or a hashtag, oldest first.

        ``topics_only`` leaves out a forum's General topic.
        """
        scope = self._scope("topics" if topics_only else None)
        rows = self.db.execute(
            f"SELECT message_id FROM links WHERE chat_id = ?{scope} UNION "
            f"SELECT message_id FROM hashtags WHERE chat_id = ?{scope} ORDER BY message_id",
            (chat_id, chat_id),
        )
        return [row[0] for row in rows]

    def chat_ids(self) -> list[int]:
        """Chats with any stored history (used by the first-run full scan)."""
        rows = self.db.execute("SELECT chat_id FROM links UNION SELECT chat_id FROM hashtags ORDER BY chat_id")
        return [row[0] for row in rows]

    def is_empty(self) -> bool:
        """No history, warnings or imports yet: a brand-new database."""
        return not any(
            self.db.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone()
            for table in ("links", "hashtags", "warnings", "imports", "archived", "posts")
        )

    def link_candidates(
        self, chat_id: int, key: str, before_message_id: int, *, topics_only: bool = False
    ) -> list[MessageRef]:
        """Earlier messages containing this link, oldest first.

        ``topics_only`` leaves out a forum's General topic, whose posts never count as a copy.
        """
        rows = self.db.execute(
            "SELECT message_id, thread_id FROM links WHERE chat_id = ? AND url_key = ? AND message_id < ?"
            f"{self._scope('topics' if topics_only else None)} ORDER BY message_id",
            (chat_id, key, before_message_id),
        )
        return [MessageRef(*row) for row in rows]

    def hashtag_candidates(
        self, chat_id: int, tag: str, other_than_message_id: int, *, topics_only: bool = False
    ) -> list[MessageRef]:
        """Other messages using this hashtag, newest first (most likely to still exist).

        Later messages count too: when an old message is edited, a tag first used after it
        is still not new to the group. ``topics_only`` leaves out a forum's General topic.
        """
        rows = self.db.execute(
            "SELECT message_id, thread_id FROM hashtags "
            f"WHERE chat_id = ? AND tag = ? AND message_id != ?{self._scope('topics' if topics_only else None)} "
            "ORDER BY message_id DESC",
            (chat_id, tag, other_than_message_id),
        )
        return [MessageRef(*row) for row in rows]

    def all_hashtags(self, chat_id: int, *, topics_only: bool = False) -> list[tuple[str, list[MessageRef]]]:
        """Every hashtag in the chat, alphabetically, each with its messages oldest first."""
        rows = self.db.execute(
            "SELECT tag, message_id, thread_id FROM hashtags "
            f"WHERE chat_id = ?{self._scope('topics' if topics_only else None)} ORDER BY tag, message_id",
            (chat_id,),
        )
        groups: dict[str, list[MessageRef]] = {}
        for tag, message_id, thread_id in rows:
            groups.setdefault(tag, []).append(MessageRef(message_id, thread_id))
        return list(groups.items())

    def hashtag_urls(
        self, chat_id: int, *, topics_only: bool = False
    ) -> dict[str, list[tuple[int, str, str]]]:
        """Every hashtag's links, as (message id, canonical key, raw url), posts oldest first.

        Tags whose posts contain no links are left out. ``topics_only`` leaves out a forum's General
        topic. Links from a post are shared by every hashtag that post used.
        """
        scope = self._scope("topics" if topics_only else None, alias="h.")
        rows = self.db.execute(
            "SELECT h.tag, h.message_id, l.url_key, l.raw_url FROM hashtags h "
            "JOIN links l ON l.chat_id = h.chat_id AND l.message_id = h.message_id "
            f"WHERE h.chat_id = ?{scope} ORDER BY h.tag, h.message_id, l.rowid",
            (chat_id,),
        )
        groups: dict[str, list[tuple[int, str, str]]] = {}
        for tag, message_id, key, raw in rows:
            groups.setdefault(tag, []).append((message_id, key, raw))
        return groups

    def repeated_links(self, chat_id: int, *, where: str | None = None) -> list[tuple[str, list[MessageRef]]]:
        """Every link stored more than once, as (raw url of first post, messages oldest first).

        ``where``: ``"topics"`` leaves out a forum's General topic, ``"general"`` looks only there.
        """
        scope = self._scope(where)
        rows = self.db.execute(
            f"SELECT url_key, message_id, thread_id, raw_url FROM links WHERE chat_id = ?{scope} AND url_key IN "
            f"(SELECT url_key FROM links WHERE chat_id = ?{scope} GROUP BY url_key HAVING COUNT(*) > 1) "
            "ORDER BY url_key, message_id",
            (chat_id, chat_id),
        )
        groups: dict[str, tuple[str, list[MessageRef]]] = {}
        for key, message_id, thread_id, raw in rows:
            groups.setdefault(key, (raw, []))[1].append(MessageRef(message_id, thread_id))
        return sorted(groups.values(), key=lambda g: g[1][0].message_id)

    def message_links(self, chat_id: int, message_id: int) -> list[str]:
        """Link keys stored for a message, in the order they appeared."""
        rows = self.db.execute(
            "SELECT url_key FROM links WHERE chat_id = ? AND message_id = ? ORDER BY rowid",
            (chat_id, message_id),
        )
        return [row[0] for row in rows]

    def message_hashtags(self, chat_id: int, message_id: int) -> list[str]:
        rows = self.db.execute(
            "SELECT tag FROM hashtags WHERE chat_id = ? AND message_id = ? ORDER BY rowid",
            (chat_id, message_id),
        )
        return [row[0] for row in rows]

    def message_topic(self, chat_id: int, message_id: int) -> int | None:
        """The topic a stored message is in (None: General, a group without topics, or not stored)."""
        row = self.db.execute(
            "SELECT thread_id FROM links WHERE chat_id = ? AND message_id = ? UNION ALL "
            "SELECT thread_id FROM hashtags WHERE chat_id = ? AND message_id = ? LIMIT 1",
            (chat_id, message_id, chat_id, message_id),
        ).fetchone()
        return row[0] if row else None

    def message_raw_links(self, chat_id: int, message_id: int) -> dict[str, str]:
        """A stored message's links as key -> raw url, in the order they appeared."""
        rows = self.db.execute(
            "SELECT url_key, raw_url FROM links WHERE chat_id = ? AND message_id = ? ORDER BY rowid",
            (chat_id, message_id),
        )
        return dict(rows.fetchall())

    def message_created_at(self, chat_id: int, message_id: int) -> int | None:
        """When a stored message was posted (None if it isn't stored)."""
        row = self.db.execute(
            "SELECT created_at FROM links WHERE chat_id = ? AND message_id = ? UNION ALL "
            "SELECT created_at FROM hashtags WHERE chat_id = ? AND message_id = ? LIMIT 1",
            (chat_id, message_id, chat_id, message_id),
        ).fetchone()
        return row[0] if row else None

    def link_warning_sources(self, chat_id: int, keys: list[str], after_message_id: int) -> list[int]:
        """Later messages that have a repeated-link warning and share one of ``keys``."""
        if not keys:
            return []
        marks = ",".join("?" * len(keys))
        rows = self.db.execute(
            "SELECT DISTINCT w.source_message_id FROM warnings w JOIN links l "
            "ON l.chat_id = w.chat_id AND l.message_id = w.source_message_id "
            f"WHERE w.chat_id = ? AND w.kind = 'link' AND w.source_message_id > ? AND l.url_key IN ({marks})"
            f"{self._scope(alias='l.')} ORDER BY w.source_message_id",
            (chat_id, after_message_id, *keys),
        )
        return [row[0] for row in rows]

    def recent_warnings(self, chat_id: int, since: int) -> list[tuple[int, str]]:
        """(source message id, kind) of warnings on messages posted at or after ``since``."""
        rows = self.db.execute(
            "SELECT w.source_message_id, w.kind FROM warnings w WHERE w.chat_id = ? AND EXISTS ("
            "  SELECT 1 FROM links l WHERE l.chat_id = w.chat_id AND l.message_id = w.source_message_id"
            f"  AND l.created_at >= ?{self._scope(alias='l.')} UNION ALL"
            "  SELECT 1 FROM hashtags h WHERE h.chat_id = w.chat_id AND h.message_id = w.source_message_id"
            f"  AND h.created_at >= ?{self._scope(alias='h.')}) "
            "ORDER BY w.source_message_id",
            (chat_id, since, since),
        )
        return [(mid, kind) for mid, kind in rows]

    def warning_chats(self) -> list[int]:
        return [row[0] for row in self.db.execute("SELECT DISTINCT chat_id FROM warnings")]

    def has_message(self, chat_id: int, message_id: int) -> bool:
        q = "SELECT 1 FROM {} WHERE chat_id = ? AND message_id = ? LIMIT 1"
        return any(
            self.db.execute(q.format(t), (chat_id, message_id)).fetchone() for t in ("links", "hashtags")
        )

    # --- writes ----------------------------------------------------------

    def save_message(
        self,
        chat_id: int,
        message_id: int,
        thread_id: int | None,
        links: dict[str, str],
        tags: list[str],
        created_at: int,
    ) -> None:
        """Make the stored links/hashtags of a message exactly ``links``/``tags``."""
        with self.db:
            self._delete_message_rows(chat_id, message_id)
            self.db.executemany(
                "INSERT INTO links VALUES (?, ?, ?, ?, ?, ?)",
                [(chat_id, key, message_id, thread_id, raw, created_at) for key, raw in links.items()],
            )
            self.db.executemany(
                "INSERT INTO hashtags VALUES (?, ?, ?, ?, ?)",
                [(chat_id, tag, message_id, thread_id, created_at) for tag in tags],
            )

    def purge_message(self, chat_id: int, message_id: int) -> list[int]:
        """Forget a deleted message. Returns ids of bot warnings that replied to it."""
        with self.db:
            self._delete_message_rows(chat_id, message_id)
            orphans = [
                row[0]
                for row in self.db.execute(
                    "SELECT warning_message_id FROM warnings WHERE chat_id = ? AND source_message_id = ?",
                    (chat_id, message_id),
                )
            ]
            self.db.execute(
                "DELETE FROM warnings WHERE chat_id = ? AND source_message_id = ?", (chat_id, message_id)
            )
            self.db.execute("DELETE FROM posts WHERE chat_id = ? AND message_id = ?", (chat_id, message_id))
            self.db.execute("DELETE FROM dead_links WHERE chat_id = ? AND message_id = ?", (chat_id, message_id))
            self.db.execute(
                "DELETE FROM relation_lines WHERE chat_id = ? AND message_id = ?", (chat_id, message_id)
            )
        return orphans

    def _delete_message_rows(self, chat_id: int, message_id: int) -> None:
        for table in ("links", "hashtags"):
            self.db.execute(f"DELETE FROM {table} WHERE chat_id = ? AND message_id = ?", (chat_id, message_id))

    # --- kept texts ------------------------------------------------------

    def save_text(
        self,
        chat_id: int,
        message_id: int,
        thread_id: int | None,
        text: str,
        posted_at: int,
        edited_at: int | None = None,
    ) -> None:
        """Keep the text of a message the command line posted (or, with ``edited_at``, edited).

        A message whose text is already kept keeps its ``posted_at``.
        """
        with self.db:
            self.db.execute(
                "INSERT INTO posts VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (chat_id, message_id) DO UPDATE "
                "SET thread_id = excluded.thread_id, text = excluded.text, edited_at = excluded.edited_at",
                (chat_id, message_id, thread_id, text, posted_at, edited_at),
            )

    def post(self, chat_id: int, message_id: int) -> Post | None:
        """The kept text of a message, if the command line posted or edited it."""
        row = self.db.execute(
            "SELECT text, thread_id, posted_at, edited_at FROM posts WHERE chat_id = ? AND message_id = ?",
            (chat_id, message_id),
        ).fetchone()
        return Post(*row) if row else None

    def post_ids(self, chat_id: int) -> list[int]:
        """Every message with a kept text, oldest first (link-less ones included)."""
        rows = self.db.execute("SELECT message_id FROM posts WHERE chat_id = ? ORDER BY message_id", (chat_id,))
        return [row[0] for row in rows]

    def posts_with_text(self, chat_id: int, topic: int, text: str) -> list[MessageRef]:
        """Messages in ``topic`` whose kept text is exactly ``text``, oldest first."""
        rows = self.db.execute(
            f"SELECT message_id, thread_id FROM posts WHERE chat_id = ? AND text = ? AND {_TOPIC.format('')} = ? "
            "ORDER BY message_id",
            (chat_id, text, topic),
        )
        return [MessageRef(*row) for row in rows]

    # --- dead links ------------------------------------------------------

    def dead(self, chat_id: int, message_id: int) -> Dead | None:
        """The dead-link mark of a message, if it has one."""
        row = self.db.execute(
            "SELECT since, reply_id, sending FROM dead_links WHERE chat_id = ? AND message_id = ?",
            (chat_id, message_id),
        ).fetchone()
        return Dead(row[0], row[1], bool(row[2])) if row else None

    def dead_posts(self, chat_id: int) -> list[tuple[int, Dead]]:
        """Every marked message with its mark, the oldest day first."""
        rows = self.db.execute(
            "SELECT message_id, since, reply_id, sending FROM dead_links WHERE chat_id = ? "
            "ORDER BY since, message_id",
            (chat_id,),
        )
        return [(mid, Dead(since, reply, bool(sending))) for mid, since, reply, sending in rows]

    def save_dead(
        self, chat_id: int, message_id: int, since: str, reply_id: int | None = None, sending: bool = False
    ) -> None:
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO dead_links VALUES (?, ?, ?, ?, ?)",
                (chat_id, message_id, since, reply_id, int(sending)),
            )

    def delete_dead(self, chat_id: int, message_id: int) -> None:
        with self.db:
            self.db.execute("DELETE FROM dead_links WHERE chat_id = ? AND message_id = ?", (chat_id, message_id))

    # --- relations between links -----------------------------------------

    def relations(self, chat_id: int) -> list[Relation]:
        """Every relation of the chat, in a fixed order."""
        rows = self.db.execute(
            "SELECT key_a, key_b, kind, created_at FROM relations WHERE chat_id = ? ORDER BY key_a, key_b",
            (chat_id,),
        )
        return [Relation(*row) for row in rows]

    def set_relations(self, chat_id: int, pairs: Iterable[tuple[str, str, str]], when: int) -> None:
        """Set the kind of each pair (key, key, kind), all of them in one transaction or none."""
        with self.db:
            self.db.executemany(
                "INSERT INTO relations VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT (chat_id, key_a, key_b) DO UPDATE SET kind = excluded.kind",
                [(chat_id, min(a, b), max(a, b), kind, when) for a, b, kind in pairs],
            )

    def delete_relation(self, chat_id: int, a: str, b: str) -> bool:
        with self.db:
            return bool(
                self.db.execute(
                    "DELETE FROM relations WHERE chat_id = ? AND key_a = ? AND key_b = ?",
                    (chat_id, min(a, b), max(a, b)),
                ).rowcount
            )

    def rekey_relations(self, chat_id: int, old: str, new: str) -> tuple[int, int]:
        """A link's address was replaced: its relations follow it. Returns (moved, left behind).

        A relation is left under the old key when the new one already has a relation with the same
        other end, or when the other end is the new key itself.
        """
        moved = left = 0
        with self.db:
            rows = self.db.execute(
                "SELECT key_a, key_b, kind, created_at FROM relations WHERE chat_id = ? AND (key_a = ? OR key_b = ?)",
                (chat_id, old, old),
            ).fetchall()
            for a, b, kind, created_at in rows:
                other = b if a == old else a
                done = other != new and self.db.execute(
                    "INSERT OR IGNORE INTO relations VALUES (?, ?, ?, ?, ?)",
                    (chat_id, min(new, other), max(new, other), kind, created_at),
                ).rowcount
                if done:
                    self.db.execute(
                        "DELETE FROM relations WHERE chat_id = ? AND key_a = ? AND key_b = ?", (chat_id, a, b)
                    )
                moved += bool(done)
                left += not done
        return moved, left

    def relation_lines(self, chat_id: int, message_id: int) -> str | None:
        """The lines of relations last written on a post (None: it carries none)."""
        row = self.db.execute(
            "SELECT lines FROM relation_lines WHERE chat_id = ? AND message_id = ?", (chat_id, message_id)
        ).fetchone()
        return row[0] if row else None

    def relation_line_posts(self, chat_id: int) -> list[int]:
        """Every post that carries lines of relations, as far as the database knows."""
        rows = self.db.execute(
            "SELECT message_id FROM relation_lines WHERE chat_id = ? ORDER BY message_id", (chat_id,)
        )
        return [row[0] for row in rows]

    def save_relation_lines(self, chat_id: int, message_id: int, lines: str | None) -> None:
        with self.db:
            if lines:
                self.db.execute(
                    "INSERT OR REPLACE INTO relation_lines VALUES (?, ?, ?)", (chat_id, message_id, lines)
                )
            else:
                self.db.execute(
                    "DELETE FROM relation_lines WHERE chat_id = ? AND message_id = ?", (chat_id, message_id)
                )

    def messages_with_links(self, chat_id: int, keys: Iterable[str]) -> dict[str, list[MessageRef]]:
        """For each of ``keys``: the posts in the topics holding it, oldest first (none: left out).

        The same posts the duplicate check counts: not General's, not an ignored topic's.
        """
        found: dict[str, list[MessageRef]] = {}
        for key in dict.fromkeys(keys):
            if refs := self.link_candidates(chat_id, key, sys.maxsize, topics_only=True):
                found[key] = refs
        return found

    # --- moves -----------------------------------------------------------

    def move(self, chat_id: int, message_id: int) -> Move | None:
        """The move of this (original) message, if one was ever started."""
        row = self.db.execute(
            "SELECT target_topic, new_message_id, outcome, thread_id FROM moves WHERE chat_id = ? AND message_id = ?",
            (chat_id, message_id),
        ).fetchone()
        return Move(*row) if row else None

    def start_move(
        self, chat_id: int, message_id: int, thread_id: int | None, target_topic: int, when: int
    ) -> None:
        """Note that a copy is about to be sent. Fails if a move of this message is on record."""
        with self.db:
            self.db.execute(
                "INSERT INTO moves VALUES (?, ?, ?, ?, NULL, NULL, ?)",
                (chat_id, message_id, thread_id, target_topic, when),
            )

    def set_move_copy(self, chat_id: int, message_id: int, new_message_id: int) -> None:
        with self.db:
            self.db.execute(
                "UPDATE moves SET new_message_id = ? WHERE chat_id = ? AND message_id = ?",
                (new_message_id, chat_id, message_id),
            )

    def finish_move(self, chat_id: int, message_id: int, outcome: str) -> None:
        with self.db:
            self.db.execute(
                "UPDATE moves SET outcome = ? WHERE chat_id = ? AND message_id = ?", (outcome, chat_id, message_id)
            )

    def cancel_move(self, chat_id: int, message_id: int) -> None:
        """Drop a move whose copy is not on record (it was never sent, or the caller knows it wasn't)."""
        with self.db:
            self.db.execute(
                "DELETE FROM moves WHERE chat_id = ? AND message_id = ? AND new_message_id IS NULL",
                (chat_id, message_id),
            )

    # --- bot warnings ----------------------------------------------------

    def get_warnings(self, chat_id: int, source_message_id: int) -> dict[str, Warning]:
        rows = self.db.execute(
            "SELECT kind, warning_message_id, text FROM warnings WHERE chat_id = ? AND source_message_id = ?",
            (chat_id, source_message_id),
        )
        return {kind: Warning(mid, text) for kind, mid, text in rows}

    def set_warning(self, chat_id: int, source_message_id: int, kind: str, warning: Warning) -> None:
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO warnings VALUES (?, ?, ?, ?, ?)",
                (chat_id, source_message_id, kind, warning.message_id, warning.text),
            )

    def delete_warning(self, chat_id: int, source_message_id: int, kind: str) -> None:
        with self.db:
            self.db.execute(
                "DELETE FROM warnings WHERE chat_id = ? AND source_message_id = ? AND kind = ?",
                (chat_id, source_message_id, kind),
            )

    # --- archived links --------------------------------------------------

    _ARCHIVED = "url_key, raw_url, reason, archived_at, message_id, thread_id"

    def archive_message(
        self,
        chat_id: int,
        message_id: int,
        thread_id: int | None,
        links: dict[str, str],
        reason: str,
        archived_at: int,
        posted_at: int,
        text: str,
    ) -> None:
        """Record every link of a post as archived, in one transaction (committed on return)."""
        with self.db:
            self.db.executemany(
                "INSERT OR REPLACE INTO archived VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)",
                [
                    (chat_id, key, message_id, thread_id, raw, reason, archived_at, posted_at, text)
                    for key, raw in links.items()
                ],
            )

    def archived_links(self, chat_id: int, keys: Iterable[str] | None = None) -> dict[str, Archived]:
        """The links archived right now (all of them, or those among ``keys``), oldest first.

        A link archived more than once is reported with its latest record.
        """
        rows = self.db.execute(
            f"SELECT {self._ARCHIVED} FROM archived WHERE chat_id = ? AND unarchived_at IS NULL "
            "ORDER BY archived_at, message_id",
            (chat_id,),
        )
        found = {row[0]: Archived(*row) for row in rows}
        return found if keys is None else {key: found[key] for key in keys if key in found}

    def unarchive(self, chat_id: int, key: str, when: int) -> int:
        """Make a link free to post again. Its records are kept, marked as undone; returns how many."""
        with self.db:
            return self.db.execute(
                "UPDATE archived SET unarchived_at = ? WHERE chat_id = ? AND url_key = ? AND unarchived_at IS NULL",
                (when, chat_id, key),
            ).rowcount

    def post_archived(self, chat_id: int, message_id: int) -> dict[str, Archived]:
        """The records of one post's links that are archived right now, oldest first."""
        rows = self.db.execute(
            f"SELECT {self._ARCHIVED} FROM archived WHERE chat_id = ? AND message_id = ? "
            "AND unarchived_at IS NULL ORDER BY archived_at, rowid",
            (chat_id, message_id),
        )
        return {row[0]: Archived(*row) for row in rows}

    def is_archived_post(self, chat_id: int, message_id: int) -> bool:
        """Is this message a post whose links are (still) archived?"""
        row = self.db.execute(
            "SELECT 1 FROM archived WHERE chat_id = ? AND message_id = ? AND unarchived_at IS NULL LIMIT 1",
            (chat_id, message_id),
        ).fetchone()
        return row is not None

    def was_archived(self, chat_id: int, message_id: int) -> bool:
        """Was this post archived at some point (even if its links were un-archived since)?"""
        return (
            self.db.execute(
                "SELECT 1 FROM archived WHERE chat_id = ? AND message_id = ? LIMIT 1", (chat_id, message_id)
            ).fetchone()
            is not None
        )

    def archived_warning_sources(self, chat_id: int, keys: list[str]) -> list[int]:
        """Messages that carry an archived-link warning and hold one of ``keys``."""
        if not keys:
            return []
        marks = ",".join("?" * len(keys))
        rows = self.db.execute(
            "SELECT DISTINCT w.source_message_id FROM warnings w JOIN links l "
            "ON l.chat_id = w.chat_id AND l.message_id = w.source_message_id "
            f"WHERE w.chat_id = ? AND w.kind = 'archived' AND l.url_key IN ({marks}) ORDER BY w.source_message_id",
            (chat_id, *keys),
        )
        return [row[0] for row in rows]

    # --- imports ---------------------------------------------------------

    def was_imported(self, sha256: str) -> bool:
        return self.db.execute("SELECT 1 FROM imports WHERE sha256 = ?", (sha256,)).fetchone() is not None

    def mark_imported(self, sha256: str, path: str, chat_id: int, messages: int) -> None:
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO imports (sha256, path, chat_id, messages) VALUES (?, ?, ?, ?)",
                (sha256, path, chat_id, messages),
            )

    def stats(self, chat_id: int) -> tuple[int, int]:
        links = self.db.execute(
            f"SELECT COUNT(DISTINCT url_key) FROM links WHERE chat_id = ?{self._scope()}", (chat_id,)
        ).fetchone()[0]
        tags = self.db.execute(
            f"SELECT COUNT(DISTINCT tag) FROM hashtags WHERE chat_id = ?{self._scope()}", (chat_id,)
        ).fetchone()[0]
        return links, tags

    # --- upgrades --------------------------------------------------------

    def upgrade(self) -> int:
        """Bring a database written by an older version in line with today's link keys (once).

        Every link's key is recomputed from its stored raw url; returns how many changed. A row is
        left alone if its url no longer yields a key, or if the message already holds the new key.
        """
        if self.db.execute("PRAGMA user_version").fetchone()[0] >= SCHEMA_VERSION:
            return 0
        rows = self.db.execute("SELECT rowid, url_key, raw_url FROM links").fetchall()
        changed = 0
        with self.db:
            for rowid, key, raw in rows:
                new = normalize_url(raw)
                if new and new != key:
                    changed += self.db.execute(
                        "UPDATE OR IGNORE links SET url_key = ? WHERE rowid = ?", (new, rowid)
                    ).rowcount
            self.db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        return changed

    def replace_link_key(self, chat_id: int, message_id: int, old_key: str, new_key: str, raw: str) -> bool:
        """Re-key one stored link of a message. False if it doesn't hold ``old_key`` (or already holds the new one)."""
        with self.db:
            return bool(
                self.db.execute(
                    "UPDATE OR IGNORE links SET url_key = ?, raw_url = ? "
                    "WHERE chat_id = ? AND message_id = ? AND url_key = ?",
                    (new_key, raw, chat_id, message_id, old_key),
                ).rowcount
            )
