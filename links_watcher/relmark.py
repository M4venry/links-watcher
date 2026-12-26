"""The lines of relations in a post: how they look, and how they are told apart from the post.

A link of the dictionary can point to another one in three ways (``KINDS``). A post whose link has
relations carries one line for each kind that has any, under everything else, after one empty line::

    Paddle — 4/5
    https://paddle.com

    Merchant of record for software.
    #payments

    ⚖️ Alternative: Polar
    🧩 Works with: Stripe Tax

Each name is a link to that post in the group (a ``text_link`` entity: the text stays plain).

**The look lives here and nowhere else**: the words, the marks, what stands between two names
(``LOOKS``, and ``LOOK``, the one in use). After changing it, ``links-watcher relations-write
--all`` writes every post anew. A wording that was ever in use stays known (``LOOKS``, or
``PAST_LABELS``), so that a post still carrying it is read correctly.

Nothing here talks to Telegram or to the database, and nothing here imports the rest of the
program: ``post``, the bot and the importer all use ``own_spans`` to leave these lines out when
they read a message's links and hashtags.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

KINDS = ("alternative", "complement", "related")  # also the order of the lines in a post
KIND_WORDS = {
    "alternative": "they compete, you would pick one",
    "complement": "they work well together",
    "related": "close by, neither of the two",
}


@dataclass(frozen=True)
class Look:
    """How the lines are written. ``labels``: kind -> (in front of one name, in front of several)."""

    labels: Mapping[str, tuple[str, str]]
    after_label: str = ": "
    between: str = " · "  # two names
    more: str = "and {} more"  # stands for the names a post near Telegram's limit has no room for
    label_style: str | None = None  # an entity type for the label ("italic", "bold"), or none


LOOKS = {
    # A mark and a word. No human figure, no cross and no plus among the marks.
    "marks": Look(
        {
            "alternative": ("⚖️ Alternative", "⚖️ Alternatives"),
            "complement": ("🧩 Works with", "🧩 Works with"),
            "related": ("📎 Related", "📎 Related"),
        }
    ),
    # Words alone, in italics, names separated by commas.
    "words": Look(
        {
            "alternative": ("Instead", "Instead"),
            "complement": ("Together with", "Together with"),
            "related": ("See also", "See also"),
        },
        between=", ",
        label_style="italic",
    ),
}
LOOK = LOOKS["marks"]  # the one in use
PAST_LABELS: tuple[str, ...] = ()  # labels of a look that was in use once and is in LOOKS no more

GAP = "\n\n"  # between the post and its lines
MAX_NAME_LEN = 60
# A link to a message of a Telegram group: what every name in a line points at.
MESSAGE_URL_RE = re.compile(
    r"(?:https?://)?(?:www\.)?(?:t|telegram)\.me/(?:c/\d+|[A-Za-z]\w*)/(?:\d+/)?\d+/?(?:[?#].*)?", re.IGNORECASE
)


def utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


@dataclass(frozen=True)
class Name:
    """One end of a relation as a post shows it: the other post's name, and the link to it."""

    text: str
    url: str
    dead: bool = False  # that post is marked as a dead link: its name is struck through


@dataclass(frozen=True)
class Block:
    """The lines of one post. ``entities`` count from the block's first character (UTF-16 units)."""

    text: str = ""
    entities: list[dict] = field(default_factory=list)
    cut: int = 0  # names left out for want of room

    @property
    def signature(self) -> str | None:
        """What the database remembers of lines written on a post (None: no line)."""
        if not self.text:
            return None
        return json.dumps({"text": self.text, "entities": self.entities}, ensure_ascii=False, sort_keys=True)


def clean_name(text: str) -> str:
    """A name fit for a line: one line, no "#" that would make a hashtag of it, not endless."""
    text = " ".join(text.split())
    text = re.sub(r"(?<![\w/#])#+(?=\w)", "", text)  # as the bot names hashtags in its own messages
    return text[: MAX_NAME_LEN - 1].rstrip() + "…" if len(text) > MAX_NAME_LEN else text


def _line(kind: str, names: Sequence[Name], shown: int, look: Look) -> tuple[str, list[dict]]:
    """One line with its first ``shown`` names; the others become "and N more"."""
    label = look.labels[kind][len(names) > 1]
    text = label + look.after_label
    entities: list[dict] = []
    if look.label_style:
        entities.append({"type": look.label_style, "offset": 0, "length": utf16_len(label)})
    for position, name in enumerate(names[:shown]):
        if position:
            text += look.between
        span = {"offset": utf16_len(text), "length": utf16_len(name.text)}
        if name.dead:
            entities.append({"type": "strikethrough", **span})
        entities.append({"type": "text_link", **span, "url": name.url})
        text += name.text
    if shown < len(names):
        text += look.between + look.more.format(len(names) - shown)
    return text, entities


def block(names: Mapping[str, Sequence[Name]], room: int, look: Look | None = None) -> Block:
    """The lines for these names, in at most ``room`` UTF-16 units (the gap before them not counted).

    What does not fit is left out, never the post: first the last names of a line (the line then
    ends in "and N more"), then the line itself.
    """
    look = look or LOOK
    lines: list[str] = []
    entities: list[dict] = []
    used = cut = 0
    for kind in KINDS:
        wanted = names.get(kind) or ()
        for shown in range(len(wanted), 0, -1):
            text, found = _line(kind, wanted, shown, look)
            start = used + (1 if lines else 0)  # the "\n" between two lines
            if start + utf16_len(text) <= room:
                entities += [{**entity, "offset": entity["offset"] + start} for entity in found]
                lines.append(text)
                used = start + utf16_len(text)
                cut += len(wanted) - shown
                break
        else:
            cut += len(wanted)
    return Block("\n".join(lines), entities, cut)


def append(text: str, entities: Sequence[dict], lines: Block) -> tuple[str, list[dict]]:
    """A post's text and formatting with its lines under it. No lines: the post, to the letter."""
    if not lines.text:
        return text, list(entities)
    start = utf16_len(text) + utf16_len(GAP)
    moved = [{**entity, "offset": entity["offset"] + start} for entity in lines.entities]
    return text + GAP + lines.text, [*entities, *moved]


# --- reading a message that may carry such lines ----------------------------------


def label_prefixes() -> tuple[str, ...]:
    """What a line of relations can start with, in any look that is or was in use."""
    found = {label + look.after_label for look in LOOKS.values() for pair in look.labels.values() for label in pair}
    found.update(label + LOOK.after_label for pair in LOOK.labels.values() for label in pair)
    found.update(PAST_LABELS)
    return tuple(sorted(found, key=len, reverse=True))


def own_spans(text: str, entities: Sequence[Mapping]) -> list[tuple[int, int]]:
    """The lines of relations in a message, as (start, end) in UTF-16 units.

    A line is one of them when it starts with a label and holds a ``text_link`` to a message of a
    Telegram group. A line somebody typed ("Related: example.com") is not: it has no such link.
    """
    prefixes = label_prefixes()
    links = [
        entity["offset"]
        for entity in entities
        if entity.get("type") == "text_link" and MESSAGE_URL_RE.fullmatch(str(entity.get("url") or "").strip())
    ]
    spans = []
    offset = 0
    for line in text.split("\n"):
        end = offset + utf16_len(line)
        if line.startswith(prefixes) and any(offset <= start < end for start in links):
            spans.append((offset, end))
        offset = end + 1
    return spans


def foreign(text: str, entities: Sequence[Mapping]) -> list[Mapping]:
    """The entities of a message that are not inside its lines of relations: the post's own."""
    spans = own_spans(text, entities)
    if not spans:
        return list(entities)
    return [entity for entity in entities if not any(start <= entity["offset"] < end for start, end in spans)]


def without_lines(text: str, entities: Sequence[Mapping]) -> str:
    """A message's text with the lines of relations at its end, and the gap before them, taken off."""
    spans = own_spans(text, entities)
    data = text.encode("utf-16-le")
    end = len(data) // 2
    while spans and spans[-1][1] == end:
        end = spans.pop()[0] - 1  # the line, and the "\n" before it
    if end == len(data) // 2:
        return text
    return data[: max(end, 0) * 2].decode("utf-16-le").removesuffix("\n")
