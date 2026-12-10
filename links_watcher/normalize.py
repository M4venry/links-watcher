"""Turn a URL into a canonical key so that "the same link" compares equal.

Rules (what is IGNORED when comparing):
  * scheme            http:// vs https:// vs no scheme at all
  * host prefixes     www. / m. / mobile.
  * host case, trailing dot, default ports (80/443)
  * trailing slash    example.com/a/ == example.com/a
  * fragment          anything after #
  * query string      anything after ?   (except a few well-known sites where
                      the query IS the content id, see KEEP_QUERY below)

What is KEPT: the host and the path. Same site + different path = different link.

Design references: a link with a bare "#" appended (``example.com/#``, ``example.com#``) is the
owner's mark for "this site is posted as a design reference". Its key ends in "#", which no
ordinary key can (fragments are dropped), so marked links only ever match other marked links.
"""

from __future__ import annotations

import re
from urllib.parse import parse_qsl, quote, unquote, urlencode, urlsplit

_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.\-]*://")
_STRIP_HOST_PREFIXES = ("www.", "m.", "mobile.")
_PATH_SAFE = "/:@!$&'()*+,;=-._~"

# Domains that are the same site under a different name.
HOST_ALIASES = {
    "twitter.com": "x.com",
    "youtube-nocookie.com": "youtube.com",
}

# Sites where dropping the query string would make every page look identical
# (e.g. every YouTube video is youtube.com/watch?v=...). For these host+path
# combos only the listed params are kept; everything else is still dropped.
KEEP_QUERY: dict[tuple[str, str], tuple[str, ...]] = {
    ("youtube.com", "/watch"): ("v",),
    ("youtube.com", "/playlist"): ("list",),
    ("news.ycombinator.com", "/item"): ("id",),
    ("facebook.com", "/watch"): ("v",),
    ("facebook.com", "/profile.php"): ("id",),
    ("facebook.com", "/permalink.php"): ("story_fbid", "id"),
    ("facebook.com", "/story.php"): ("story_fbid", "id"),
}

# Appended to the key of a design reference (see the module docstring).
DESIGN_MARK = "#"
# Telegram ends a link before a "#" that nothing follows ("example.com#" -> link "example.com"),
# so the mark can also be the text right after the link: a "#", then at most the punctuation that
# closes a sentence, then whitespace or the end. "#section" or " #hashtag" are not marks.
_MARK_AFTER_RE = re.compile(r"#[.,:;!?'\"`)\]}»…]*(?:\s|$)")

# youtube.com/shorts/ID, /embed/ID, /live/ID and youtu.be/ID are all the same video.
_YT_ID_PATH_RE = re.compile(r"^/(?:shorts|embed|live|v)/([A-Za-z0-9_\-]+)$")


def _normalize_host(parts) -> str | None:
    host = parts.hostname  # lowercased, without userinfo / port
    if not host:
        return None
    host = host.rstrip(".")
    try:
        host = host.encode("idna").decode("ascii")
    except UnicodeError:
        pass
    for prefix in _STRIP_HOST_PREFIXES:
        if host.startswith(prefix) and host.count(".") >= 2:
            host = host[len(prefix):]
            break
    host = HOST_ALIASES.get(host, host)

    try:
        port = parts.port
    except ValueError:
        port = None
    if port and port not in (80, 443):
        host = f"{host}:{port}"
    return host


def _normalize_path(path: str) -> str:
    path = quote(unquote(path), safe=_PATH_SAFE)
    path = re.sub(r"/{2,}", "/", path)
    return path.rstrip("/")


def normalize_url(raw: str) -> str | None:
    """Return the comparison key for ``raw``, or None if it isn't a web link."""
    s = (raw or "").strip()
    # A lone "#" at the very end marks a design reference; "#frag#" or "##" are just fragments.
    marked = s.endswith("#") and s.index("#") == len(s) - 1
    if marked:
        s = s[:-1]
    if not s:
        return None
    if not _SCHEME_RE.match(s):
        if s.startswith("//"):
            s = "http:" + s
        elif re.match(r"^[a-zA-Z][a-zA-Z0-9+.\-]*:", s) and not re.match(r"^[^:/]+:\d", s):
            return None  # mailto:, tg:, tel: ... (but keep "host:8080/path")
        else:
            s = "http://" + s
    try:
        parts = urlsplit(s)
    except ValueError:
        return None
    if parts.scheme.lower() not in ("http", "https"):
        return None

    host = _normalize_host(parts)
    if not host:
        return None
    path = _normalize_path(parts.path)
    query = parse_qsl(parts.query, keep_blank_values=False)

    # Collapse the YouTube family onto youtube.com/watch?v=ID.
    if host == "youtu.be" and path.count("/") == 1 and len(path) > 1:
        host, query, path = "youtube.com", [("v", path[1:])], "/watch"
    elif host == "youtube.com" and (m := _YT_ID_PATH_RE.match(path)):
        path, query = "/watch", [("v", m.group(1))]

    key = host + path
    keep = KEEP_QUERY.get((host, path))
    if keep:
        kept = [(k, v) for k, v in query if k in keep]
        kept.sort(key=lambda kv: keep.index(kv[0]))
        if kept:
            key += "?" + urlencode(kept)
    return key + DESIGN_MARK if marked else key


def is_design_reference(key: str) -> bool:
    """True for the key of a "#"-marked link."""
    return key.endswith(DESIGN_MARK)


def with_design_mark(raw: str, following: str) -> str:
    """``raw``, with the "#" mark put back when it is the text right after the link.

    ``following`` is whatever comes after the link in the message. Links that already hold a "#"
    are left alone: Telegram kept theirs inside the link.
    """
    if "#" not in raw and _MARK_AFTER_RE.match(following or ""):
        return raw + DESIGN_MARK
    return raw


def clickable_url(raw: str) -> str:
    """Make a stored raw URL a real, tappable link in a Telegram reply.

    URL entities (and export "link" entities) often hold a bare domain such as
    ``example.com/a``. Telegram doesn't turn that into a link in a bot's own
    message, so give it an ``https://`` while leaving full URLs untouched.
    """
    s = (raw or "").strip()
    if not s or _SCHEME_RE.match(s):
        return s
    return "https:" + s if s.startswith("//") else "https://" + s


def normalize_hashtag(raw: str) -> str | None:
    """'#Foo@somebot' -> '#foo'. Hashtags are compared case-insensitively."""
    tag = (raw or "").strip().split("@", 1)[0]
    if not tag.startswith("#"):
        tag = "#" + tag
    if len(tag) < 2:
        return None
    return tag.casefold()
