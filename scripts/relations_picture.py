"""Draw docs/relations-look.svg: two posts with their lines of relations, in each look.

    uv run python scripts/relations_picture.py            # writes docs/relations-look.svg
    uv run python scripts/relations_picture.py --png      # and docs/relations-look.png (on a Mac)

The PNG is drawn by Quick Look (``qlmanage``), which fills a square: the picture is put in the
middle of a square canvas for it, and the empty part is cut off afterwards (``sips``).

The posts are invented. The lines are made by the program's own code (``relmark.block``), once
for every look in ``relmark.LOOKS``, so the picture shows what a post would be sent as. Nothing
is read from a database and nothing is sent.
"""

from __future__ import annotations

import subprocess
import sys
import tempfile
from html import escape
from pathlib import Path

from links_watcher import post, relcheck, relmark
from links_watcher.relmark import Name

CHAT = "https://t.me/c/1234567890"
POSTS = [
    (
        "IINA — 5/5\nhttps://iina.io\n\nThe modern video player for macOS.\n\nNote: needs macOS 11 or later\n#video #macos",
        {
            "alternative": [Name("VLC", f"{CHAT}/102/14")],
            "complement": [Name("FFmpeg", f"{CHAT}/102/20")],
            "related": [Name("HandBrake", f"{CHAT}/102/21", dead=True), Name("mpv", f"{CHAT}/102/22")],
        },
    ),
    (
        "VLC — 4/5\nhttps://www.videolan.org/vlc/\n\nPlays everything, on every system.\n#video",
        {
            "alternative": [Name("IINA", f"{CHAT}/102/13"), Name("mpv", f"{CHAT}/102/22")],
            "related": [Name("FFmpeg", f"{CHAT}/102/20")],
        },
    ),
]
TITLES = {"marks": "A mark and a word (the look in use)", "words": "Words alone, in italics"}

# Telegram's dark look.
BACKGROUND, BUBBLE, TEXT, LINK, DIM, NAME = "#0e1621", "#182533", "#f5f5f5", "#6ab3f3", "#6d7f8f", "#5fb8a3"
FONT = "-apple-system, 'SF Pro Text', 'Helvetica Neue', 'Segoe UI', Roboto, sans-serif"
SIZE, LINE, PAD, WIDTH, GAP = 15, 22, 14, 430, 28
SCALE = 2  # the PNG is drawn at twice the size


def runs(text: str, entities: list[dict]) -> list[list[tuple[str, set[str]]]]:
    """A message as lines of (piece of text, its styles), from its entities."""
    units = 0
    styles = []
    for char in text:
        styles.append({e["type"] for e in entities if e["offset"] <= units < e["offset"] + e["length"]})
        units += post.utf16_len(char)
    lines: list[list[tuple[str, set[str]]]] = [[]]
    for char, style in zip(text, styles):
        if char == "\n":
            lines.append([])
        elif lines[-1] and lines[-1][-1][1] == style:
            lines[-1][-1] = (lines[-1][-1][0] + char, style)
        else:
            lines[-1].append((char, style))
    return lines


def tspan(piece: str, style: set[str]) -> str:
    attrs = []
    if style & {"url", "text_link", "hashtag"}:
        attrs.append(f'fill="{LINK}"')
    if "bold" in style:
        attrs.append('font-weight="600"')
    if "italic" in style:
        attrs.append('font-style="italic"')
    if "strikethrough" in style:
        attrs.append('text-decoration="line-through"')
    return f"<tspan {' '.join(attrs)}>{escape(piece)}</tspan>" if attrs else escape(piece)


def bubble(x: int, y: int, body: str, names: dict, look: relmark.Look) -> tuple[str, int]:
    """One post as a message bubble at (x, y). Returns its SVG and its height."""
    text, entities = relmark.append(body, post.bold_entities(body), relmark.block(names, 4000, look))
    lines = runs(text, [*entities, *relcheck.detected(body)])
    height = PAD + LINE + len(lines) * LINE + LINE + PAD - 6
    out = [f'<rect x="{x}" y="{y}" width="{WIDTH}" height="{height}" rx="14" fill="{BUBBLE}"/>']
    out.append(f'<text x="{x + PAD}" y="{y + PAD + 13}" font-size="{SIZE}" font-weight="600" fill="{NAME}">links-watcher</text>')
    for number, line in enumerate(lines):
        row = y + PAD + LINE + 14 + number * LINE
        pieces = "".join(tspan(piece, style) for piece, style in line)
        out.append(f'<text x="{x + PAD}" y="{row}" font-size="{SIZE}" fill="{TEXT}" xml:space="preserve">{pieces}</text>')
    out.append(f'<text x="{x + WIDTH - PAD}" y="{y + height - 10}" font-size="12" fill="{DIM}" text-anchor="end">edited 14:02</text>')
    return "\n".join(out), height


def picture(square: bool = False) -> tuple[str, int, int]:
    """The SVG, and its width and height. ``square``: on a square canvas, the picture in its middle."""
    parts = []
    tallest = 0
    for column, (name, look) in enumerate(relmark.LOOKS.items()):
        x = GAP + column * (WIDTH + GAP)
        parts.append(f'<text x="{x + 2}" y="38" font-size="14" fill="{DIM}">{escape(TITLES.get(name, name))}</text>')
        y = 56
        for body, names in POSTS:
            svg, height = bubble(x, y, body, names, look)
            parts.append(svg)
            y += height + 12
        tallest = max(tallest, y)
    width = GAP + len(relmark.LOOKS) * (WIDTH + GAP)
    height = tallest + GAP - 12
    side = max(width, height) if square else height
    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{side}" viewBox="0 0 {width} {side}" '
        f'font-family="{FONT}">\n<rect width="{width}" height="{side}" fill="{BACKGROUND}"/>\n'
        f'<g transform="translate(0 {(side - height) // 2})">\n' + "\n".join(parts) + "\n</g>\n</svg>\n"
    )
    return svg, width, height


if __name__ == "__main__":
    target = Path("docs/relations-look.svg")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(picture()[0], encoding="utf-8")
    print(target)
    if "--png" in sys.argv[1:]:
        svg, width, height = picture(square=True)
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "relations-look.svg"
            source.write_text(svg, encoding="utf-8")
            subprocess.run(["qlmanage", "-t", "-s", str(SCALE * width), "-o", folder, str(source)], check=True, capture_output=True)
            drawn = Path(folder) / "relations-look.svg.png"
            png = target.with_suffix(".png")
            # sips crops around the middle, which is where the picture is.
            subprocess.run(
                ["sips", "-c", str(SCALE * height), str(SCALE * width), str(drawn), "--out", str(png)],
                check=True, capture_output=True,
            )
            print(png)
