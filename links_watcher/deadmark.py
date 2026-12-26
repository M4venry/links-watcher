"""The text of a post marked as a dead link, and the days it is marked with.

Kept apart from the commands (``dead``) so that ``manage`` and ``move`` can send a marked post
without importing them. The database keeps the unmarked text of a post; this module turns it into
what Telegram is sent: plain text, and the formatting as message entities.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, timezone

from . import post
from .post import MAX_TEXT_LEN, PostError
from .store import Store

MONTHS = (
    "January February March April May June July August September October November December"
).split()
WORKS_AGAIN_TEXT = "This link works again."
# "Title — 4/5": what follows the title is the score (a dash and a rating out of something).
_SCORE_RE = re.compile(r"^(?P<title>.*?)(?P<score>\s+[—–-]\s+\d+(?:[.,]\d+)?\s*/\s*\d+)$")
_DAY_RE = re.compile(r"\d{4}-\d{2}-\d{2}")


# --- the days ------------------------------------------------------------


def today() -> date:
    """Today, in UTC (the bot's own clock for days, as in the archive dates)."""
    return datetime.now(timezone.utc).date()


def parse_day(word: str) -> date:
    """``YYYY-MM-DD`` as a real day that is not in the future; anything else is refused."""
    word = word.strip()
    try:
        if not _DAY_RE.fullmatch(word):
            raise ValueError
        day = date.fromisoformat(word)
    except ValueError:
        raise PostError(f"{word!r} is not a day: write it as YYYY-MM-DD, a day that exists (2026-12-27)") from None
    if day > today():
        raise PostError(f"{word} is in the future; a link cannot be dead since a day that has not come yet")
    return day


def day_text(day: date) -> str:
    """27 December 2026 (not the locale's month name: the text must not change with the machine)."""
    return f"{day.day} {MONTHS[day.month - 1]} {day.year}"


def dead_line(day: date) -> str:
    return f"Dead link since {day_text(day)}."


def iso_text(iso: str) -> str:
    return day_text(date.fromisoformat(iso))


# --- the text ------------------------------------------------------------


@dataclass(frozen=True)
class Rendered:
    """What Telegram is sent for a message: plain text, and formatting as entities."""

    text: str
    entities: list[dict]


def plain(text: str) -> Rendered:
    """A post as it is sent without a mark (what ``post`` and ``edit`` send)."""
    return Rendered(text, post.bold_entities(text))


def title_of(text: str) -> str:
    """A post's title: its first line, without the score ("Title — 4/5" -> "Title")."""
    first = text.split("\n")[0].rstrip()
    found = _SCORE_RE.match(first)
    return (found["title"] if found else first).strip()


def _first_address(spans: list[list[tuple[int, int]]]) -> tuple[int, tuple[int, int]] | None:
    """(line, span) of a post's first address. An address line right under the title is the address,
    even when the title looks like one ("Example.io"); only a post with none has its title as its address."""
    if len(spans) > 1 and spans[1]:
        return 1, spans[1][0]
    return next(((i, span[0]) for i, span in enumerate(spans) if span), None)


def first_address(text: str) -> str | None:
    """The first address of a post's (unmarked) text, as ``mark_text`` takes it."""
    lines = text.split("\n")
    found = _first_address([post.url_spans(line) for line in lines])
    return None if found is None else lines[found[0]][slice(*found[1])]


def mark_text(text: str, day: date) -> Rendered:
    """A post's text with the dead-link mark on it: the title and the first address struck through,
    and the line under the last address. ``text`` is the unmarked text, which is what the database keeps.

    A title is what comes before the score ("Title — 4/5"); a post without a score is struck whole
    on its first line. When the title is itself the address, there is nothing more to strike, and
    the line goes under the title. Further addresses stay as they are.
    """
    lines = text.split("\n")
    first = lines[0].rstrip()
    found = _SCORE_RE.match(first)
    title_start = len(first) - len(first.lstrip())
    title_end = len(found["title"].rstrip()) if found else len(first)
    strikes = [(0, title_start, title_end)]
    spans = [post.url_spans(line) for line in lines]
    address = _first_address(spans)
    if address is not None:
        i, (start, end) = address
        if not (i == 0 and title_start <= start and end <= title_end):  # unless the title is the address
            strikes.append((i, start, end))
    last = 0  # the last line of the addresses that follow the title line
    while last + 1 < len(lines) and spans[last + 1]:
        last += 1
    marked = [*lines[: last + 1], dead_line(day), *lines[last + 1 :]]
    starts, offset = [], 0
    for line in marked:
        starts.append(offset)
        offset += post.utf16_len(line) + 1
    entities = []
    for i, start, end in strikes:
        row = i if i <= last else i + 1  # the new line sits between two of the old ones
        line = marked[row]
        entities.append(
            {
                "type": "strikethrough",
                "offset": starts[row] + post.utf16_len(line[:start]),
                "length": post.utf16_len(line[start:end]),
            }
        )
    entities.append({"type": "bold", "offset": starts[last + 1], "length": post.utf16_len("Dead link")})
    result = "\n".join(marked)
    entities += post.bold_entities(result)
    entities.sort(key=lambda entity: (entity["offset"], entity["type"]))
    length = post.utf16_len(result)
    if length > MAX_TEXT_LEN:
        raise PostError(
            f"with the dead-link line the post would be {length} characters; "
            f"Telegram allows {MAX_TEXT_LEN} per message; nothing changed"
        )
    return Rendered(result, entities)


def outgoing(store: Store, chat_id: int, message_id: int, text: str) -> Rendered:
    """What is sent to Telegram for a post of the bot with this (unmarked) text: marked if it is."""
    mark = store.dead(chat_id, message_id)
    if mark is None or mark.reply_id is not None or mark.sending:
        return plain(text)
    return mark_text(text, date.fromisoformat(mark.since))


def describe(rendered: Rendered) -> list[str]:
    """The text and its formatting in words, for a dry run."""
    lines = ["  | " + line for line in rendered.text.split("\n")]
    for entity in rendered.entities:
        lines.append(f"  {entity['type']}: {post.entity_text(rendered.text, entity)}")
    return lines
