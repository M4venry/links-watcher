"""`links-watcher post`: everything runs against a temp database and a fake HTTP layer (no network)."""

import asyncio
import io
import json
import sqlite3
from urllib.error import HTTPError, URLError

import pytest

from links_watcher import cli, post
from links_watcher.checker import REPEATED_TEXT, Incoming, handle
from links_watcher.normalize import normalize_url
from links_watcher.store import MessageRef, Store

CHAT_ID = -1001234567890
LINK = "https://t.me/c/1234567890"
TOKEN = "123456:TEST-token_do-not-print"
TOPICS = {1: 101, 2: 102, 3: 103}


def utf16_len(s: str) -> int:
    return len(s.encode("utf-16-le")) // 2


def tg_message(message_id, text, topic=TOPICS[1], entities=()):
    """What sendMessage returns: ``entities`` are (type, substring) pairs found in ``text``."""
    message = {
        "message_id": message_id,
        "date": 1_800_000_000,
        "chat": {"id": CHAT_ID, "type": "supergroup", "title": "g", "is_forum": True},
        "text": text,
        "entities": [
            {"type": kind, "offset": utf16_len(text[: text.index(chunk)]), "length": utf16_len(chunk)}
            for kind, chunk in entities
        ],
    }
    if topic is not None:
        message.update(message_thread_id=topic, is_topic_message=True)
    return message


def ok(message):
    return 200, {"ok": True, "result": message}


def flood(retry_after):
    return 429, {
        "ok": False,
        "error_code": 429,
        "description": f"Too Many Requests: retry after {retry_after}",
        "parameters": {"retry_after": retry_after},
    }


class FakeResponse:
    def __init__(self, status, body):
        self.status, self.body = status, body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return self.body


class FakeTelegram:
    """Stands in for urlopen: answers from a script and keeps every request it was sent."""

    def __init__(self):
        self.script: list = []  # (status, json) pairs, or exceptions to raise
        self.requests: list[dict] = []
        self.urls: list[str] = []
        self.sleeps: list[float] = []

    def urlopen(self, request, timeout=None):
        assert timeout, "a request without a timeout could hang the caller forever"
        self.urls.append(request.full_url)
        self.requests.append(json.loads(request.data))
        assert self.script, "unexpected Telegram call"
        answer = self.script.pop(0)
        if isinstance(answer, Exception):
            raise answer
        status, body = answer
        raw = json.dumps(body).encode()
        if status >= 400:  # urllib raises for these, with the body readable from the error
            raise HTTPError(request.full_url, status, "error", {}, io.BytesIO(raw))
        return FakeResponse(status, raw)


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "data" / "links_watcher.db"
    Store(str(path)).close()
    return str(path)


@pytest.fixture
def store(db_path):
    s = Store(db_path)
    yield s
    s.close()


@pytest.fixture(autouse=True)
def tg(monkeypatch, tmp_path, db_path):
    """Every test gets the fake HTTP layer, a clean environment and an empty working folder."""
    fake = FakeTelegram()
    monkeypatch.setattr(post, "urlopen", fake.urlopen)
    monkeypatch.setattr(post.time, "sleep", fake.sleeps.append)
    monkeypatch.chdir(tmp_path)  # no stray .env
    monkeypatch.setenv("BOT_TOKEN", TOKEN)
    monkeypatch.setenv("ALLOWED_CHAT_IDS", str(CHAT_ID))
    monkeypatch.setenv("TIER_TOPICS", ",".join(f"{tier}={topic}" for tier, topic in TOPICS.items()))
    monkeypatch.setenv("DB_PATH", db_path)
    monkeypatch.delenv("IGNORED_TOPIC_IDS", raising=False)  # whatever the developer's shell holds
    return fake


@pytest.fixture
def run(tmp_path, capsys):
    """run(text, *args) -> (exit code, stdout, stderr). The token must never show up in either."""

    def _run(text, *args, tier="1"):
        path = tmp_path / "text.txt"
        path.write_text(text, encoding="utf-8")
        where = [] if tier is None else ["--tier", tier]
        code = post.main([*where, "--text-file", str(path), *args])
        out, err = capsys.readouterr()
        assert TOKEN not in out + err
        return code, out, err

    return _run


# --- configuration -------------------------------------------------------


def test_parse_tier_topics():
    assert post.parse_tier_topics("1=101, 2=102,3=103") == {1: 101, 2: 102, 3: 103}
    assert post.parse_tier_topics("") == {}


@pytest.mark.parametrize("raw", ["1:101", "1=", "x=5", "1=abc", "4=101", "101"])
def test_parse_tier_topics_rejects_bad_entries(raw):
    with pytest.raises(post.PostError):
        post.parse_tier_topics(raw)


def test_single_chat_id():
    assert post.single_chat_id(f" {CHAT_ID} ,") == CHAT_ID
    for raw in ("", f"{CHAT_ID},-1009", "abc"):
        with pytest.raises(post.PostError):
            post.single_chat_id(raw)


def test_read_env_file(tmp_path):
    path = tmp_path / ".env"
    path.write_text(
        "# comment\n\nBOT_TOKEN=1:abc\nexport ALLOWED_CHAT_IDS='-1001'\n"
        'DB_PATH="data/my db.db"\nTIER_TOPICS=1=101,2=102  # tiers\nnot a pair\n'
    )
    assert post.read_env_file(path) == {
        "BOT_TOKEN": "1:abc",
        "ALLOWED_CHAT_IDS": "-1001",
        "DB_PATH": "data/my db.db",
        "TIER_TOPICS": "1=101,2=102",
    }
    assert post.read_env_file(tmp_path / "missing") == {}


def test_environment_wins_over_env_file(tmp_path):
    path = tmp_path / ".env"
    path.write_text("BOT_TOKEN=1:file\nTIER_TOPICS=1=5\n")
    assert post.load_config({"BOT_TOKEN": "1:env"}, path) == {"BOT_TOKEN": "1:env", "TIER_TOPICS": "1=5"}


def test_env_file_in_the_working_folder_is_used(run, tg, monkeypatch, tmp_path, db_path):
    for name in ("BOT_TOKEN", "ALLOWED_CHAT_IDS", "TIER_TOPICS", "DB_PATH"):
        monkeypatch.delenv(name)
    (tmp_path / ".env").write_text(
        f"BOT_TOKEN={TOKEN}\nALLOWED_CHAT_IDS={CHAT_ID}\nTIER_TOPICS=2=55\nDB_PATH={db_path}\n"
    )
    tg.script.append(ok(tg_message(7, "hello", topic=55)))
    code, out, _ = run("hello", tier="2")
    assert code == 0 and out == f"{LINK}/55/7\n"
    assert tg.requests[0]["message_thread_id"] == 55


@pytest.mark.parametrize(
    "name, value",
    [
        ("BOT_TOKEN", ""),
        ("BOT_TOKEN", "not a token"),
        ("ALLOWED_CHAT_IDS", ""),
        ("ALLOWED_CHAT_IDS", f"{CHAT_ID},-1009876543210"),
        ("TIER_TOPICS", ""),
        ("TIER_TOPICS", "2=102,3=103"),
        ("TIER_TOPICS", "1=one"),
    ],
)
def test_bad_configuration_sends_nothing(run, tg, monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    code, out, err = run("hello https://example.com/a")
    assert code == 1 and out == "" and name in err
    assert tg.requests == []


def test_missing_database_is_an_error_and_is_not_created(run, tg, monkeypatch, tmp_path):
    missing = tmp_path / "elsewhere" / "links_watcher.db"
    monkeypatch.setenv("DB_PATH", str(missing))
    code, out, err = run("hello")
    assert code == 1 and out == "" and "no database" in err
    assert not missing.exists() and tg.requests == []


def test_tier_or_topic_is_required(run):
    with pytest.raises(SystemExit) as exit_info:
        run("hello", tier=None)
    assert exit_info.value.code == 2


def test_unknown_tier_is_a_usage_error(run):
    with pytest.raises(SystemExit) as exit_info:
        run("hello", tier="4")
    assert exit_info.value.code == 2


# --- extraction ----------------------------------------------------------


def test_extract_from_text():
    text = (
        "Read https://example.com/a?x=1#frag, then www.site.org/b. Also bare.io/path "
        "and (see https://en.wikipedia.org/wiki/Foo_(bar)). Mail me@host.com #Tag #два #123 a#no"
    )
    urls, tags = post.extract_from_text(text)
    assert urls == [
        "https://example.com/a?x=1#frag",
        "www.site.org/b",
        "bare.io/path",
        "https://en.wikipedia.org/wiki/Foo_(bar)",
    ]
    assert tags == ["#Tag", "#два"]


def test_extract_from_message_uses_utf16_offsets():
    text = "🎉 héllo example.com/a and #Tag 👍 https://x.com/b"
    message = tg_message(1, text, entities=[("url", "example.com/a"), ("hashtag", "#Tag"), ("url", "https://x.com/b")])
    message["entities"].append({"type": "text_link", "offset": 0, "length": 2, "url": "https://hidden.com/c"})
    assert post.extract_from_message(message) == (
        ["https://hidden.com/c", "example.com/a", "https://x.com/b"],
        ["#Tag"],
    )


# --- dry run -------------------------------------------------------------


def test_dry_run_sends_and_records_nothing(run, tg, store):
    code, out, err = run("New https://example.com/a #first", "--dry-run")
    assert code == 0 and out == ""
    assert "dry run" in err and "topic 101" in err and "new hashtags: #first" in err
    assert tg.requests == []
    assert store.is_empty()


def test_dry_run_still_refuses_a_duplicate(run, tg, store):
    store.save_message(CHAT_ID, 10, 7, {"example.com/a": "https://example.com/a"}, [], 1)
    code, out, err = run("again http://www.example.com/a/", "--dry-run")
    assert code == 3 and out == ""
    assert f"{LINK}/7/10" in err
    assert tg.requests == []


# --- sending -------------------------------------------------------------


def test_send_posts_plain_text_into_the_tier_topic_and_prints_the_link(run, tg, store):
    text = "Look: https://example.com/a #News"
    tg.script.append(ok(tg_message(555, text, entities=[("url", "https://example.com/a"), ("hashtag", "#News")])))
    code, out, err = run(text + "\n")
    assert code == 0
    assert out == f"{LINK}/101/555\n"  # exactly one line, for the caller to capture
    assert tg.urls == [f"https://api.telegram.org/bot{TOKEN}/sendMessage"]
    assert tg.requests == [
        {
            "chat_id": CHAT_ID,
            "text": text,
            "message_thread_id": 101,
            "link_preview_options": {"is_disabled": True},
        }
    ]  # in particular: no parse_mode


def test_sent_message_is_recorded_as_if_the_bot_had_seen_it(run, tg, store):
    text = "Look: https://example.com/a #News"
    tg.script.append(ok(tg_message(555, text, entities=[("url", "https://example.com/a"), ("hashtag", "#News")])))
    assert run(text)[0] == 0
    assert store.message_links(CHAT_ID, 555) == ["example.com/a"]
    assert store.message_hashtags(CHAT_ID, 555) == ["#news"]
    assert store.all_hashtags(CHAT_ID, topics_only=True) == [("#news", [MessageRef(555, 101)])]
    row = store.db.execute("SELECT raw_url, thread_id, created_at FROM links").fetchone()
    assert row == ("https://example.com/a", 101, 1_800_000_000)

    # A person reposting that link later gets the bot's usual warning, pointing at our message.
    replies = []

    class Responder:
        async def message_exists(self, chat_id, message_id):
            return True

        async def reply(self, text):
            replies.append(text)
            return 9000

    later = Incoming(CHAT_ID, None, 600, 7, 1_800_000_100, urls=["example.com/a/"], hashtags=["#news"], forum=True)
    asyncio.run(handle(store, Responder(), later))
    assert replies == [f"{REPEATED_TEXT}\n{LINK}/101/555"]  # and #news is no longer a new hashtag


def test_recording_follows_telegrams_entities_not_the_local_guess(run, tg, store):
    # Telegram linked nothing here (and "file.txt" was only our regex's guess).
    tg.script.append(ok(tg_message(556, "see file.txt")))
    assert run("see file.txt")[0] == 0
    assert not store.has_message(CHAT_ID, 556)


def test_topic_overrides_the_tier_and_needs_no_tier_topics(run, tg, monkeypatch):
    monkeypatch.delenv("TIER_TOPICS")
    tg.script.append(ok(tg_message(8, "hi", topic=42)))
    code, out, _ = run("hi", "--topic", "42")
    assert code == 0 and out == f"{LINK}/42/8\n"
    assert tg.requests[0]["message_thread_id"] == 42

    tg.script.append(ok(tg_message(9, "hi", topic=43)))
    assert run("hi", "--topic", "43", tier=None)[1] == f"{LINK}/43/9\n"


def test_general_topic_is_sent_without_a_thread_id(run, tg, store):
    tg.script.append(ok(tg_message(9, "hi #tag", topic=None, entities=[("hashtag", "#tag")])))
    code, out, _ = run("hi #tag", "--topic", "1", tier=None)
    assert code == 0 and out == f"{LINK}/9\n"
    assert "message_thread_id" not in tg.requests[0]
    assert store.all_hashtags(CHAT_ID, topics_only=True) == []  # General tags don't count, as for the bot


def test_text_from_stdin(tg, monkeypatch, capsys):
    stdin = io.TextIOWrapper(io.BytesIO("héllo 🎉 stdin\n".encode()), encoding="ascii")  # locale must not matter
    monkeypatch.setattr(post.sys, "stdin", stdin)
    tg.script.append(ok(tg_message(12, "héllo 🎉 stdin", topic=103)))
    assert post.main(["--tier", "3", "--text-file", "-"]) == 0
    assert capsys.readouterr().out == f"{LINK}/103/12\n"
    assert tg.requests[0]["text"] == "héllo 🎉 stdin" and tg.requests[0]["message_thread_id"] == 103


# --- duplicates and hashtags ---------------------------------------------


def test_duplicate_link_is_refused_with_the_earlier_posts(run, tg, store):
    store.save_message(CHAT_ID, 10, 7, {"example.com/a": "https://example.com/a"}, [], 1)
    store.save_message(CHAT_ID, 20, 8, {"example.com/a": "example.com/a"}, [], 2)
    code, out, err = run("fresh https://new.com/x and old https://www.example.com/a/?utm=1")
    assert code == 3 and out == ""
    assert f"{LINK}/7/10" in err and f"{LINK}/8/20" in err
    assert "new.com" not in err.split("links:")[0]  # only the repeated link is reported
    assert tg.requests == []
    assert not store.has_message(CHAT_ID, 21)


def test_allow_duplicate_sends_anyway(run, tg, store):
    store.save_message(CHAT_ID, 10, 7, {"example.com/a": "https://example.com/a"}, [], 1)
    text = "again https://example.com/a"
    tg.script.append(ok(tg_message(30, text, entities=[("url", "https://example.com/a")])))
    code, out, err = run(text, "--allow-duplicate")
    assert code == 0 and out == f"{LINK}/101/30\n"
    assert f"{LINK}/7/10" in err  # still reported
    assert [(raw, [r.message_id for r in refs]) for raw, refs in store.repeated_links(CHAT_ID)] == [
        ("https://example.com/a", [10, 30])
    ]


def test_new_and_known_hashtags_are_reported(run, tg, store):
    store.save_message(CHAT_ID, 10, 7, {}, ["#known"], 1)
    store.save_message(CHAT_ID, 11, None, {}, ["#general"], 1)  # used in General only: still new
    _, _, err = run("#Known #General #Brand_New", "--dry-run")
    assert "hashtags: #known #general #brand_new" in err
    assert "new hashtags: #general #brand_new" in err


def test_repeat_only_telegram_noticed_is_flagged_after_sending(run, tg, store):
    store.save_message(CHAT_ID, 10, 7, {normalize_url("пример.example/a"): "пример.example/a"}, [], 1)
    text = "see пример.example/a"  # our regex does not link bare non-ASCII domains, Telegram does
    tg.script.append(ok(tg_message(31, text, entities=[("url", "пример.example/a")])))
    code, out, err = run(text)
    assert code == 0 and out == f"{LINK}/101/31\n"
    assert "repeats a link not spotted before sending" in err


# --- General, ignored topics, design references --------------------------


def test_copy_in_general_does_not_count(run, tg, store):
    store.save_message(CHAT_ID, 10, None, {"example.com/a": "https://example.com/a"}, [], 1)  # General
    store.save_message(CHAT_ID, 11, 1, {"example.com/a": "https://example.com/a"}, [], 1)  # General, by id
    code, _, err = run("https://example.com/a", "--dry-run")
    assert code == 0 and "links: 1 (0 of them #-marked design references, 0 already posted)" in err


def test_copy_in_an_ignored_topic_does_not_count(run, tg, store, monkeypatch):
    store.save_message(CHAT_ID, 10, 301, {"example.com/a": "https://example.com/a"}, ["#hidden"], 1)
    assert run("https://example.com/a", "--dry-run")[0] == 3
    monkeypatch.setenv("IGNORED_TOPIC_IDS", "301, 302")
    code, _, err = run("https://example.com/a #hidden", "--dry-run")
    assert code == 0 and "new hashtags: #hidden" in err
    assert "(0 posts tracked" in err


def test_posting_into_an_ignored_topic_checks_nothing(run, tg, store, monkeypatch):
    monkeypatch.setenv("IGNORED_TOPIC_IDS", "55")
    store.save_message(CHAT_ID, 10, 7, {"example.com/a": "https://example.com/a"}, [], 1)
    text = "https://example.com/a #tag"
    tg.script.append(ok(tg_message(60, text, topic=55, entities=[("url", "https://example.com/a"), ("hashtag", "#tag")])))
    code, out, err = run(text, "--topic", "55", tier=None)
    assert code == 0 and out == f"{LINK}/55/60\n"
    assert "ignored topic" in err and "new hashtags: none" in err
    assert store.message_links(CHAT_ID, 60) == ["example.com/a"]  # kept, but invisible...
    store.ignored_topics = frozenset({55})  # ...to anything that honours the list, as the bot does
    assert store.link_candidates(CHAT_ID, "example.com/a", 99) == [MessageRef(10, 7)]
    assert store.all_message_ids(CHAT_ID) == [10]


def test_posting_into_general_checks_nothing(run, tg, store):
    store.save_message(CHAT_ID, 10, 7, {"example.com/a": "https://example.com/a"}, [], 1)
    code, _, err = run("https://example.com/a", "--topic", "1", "--dry-run", tier=None)
    assert code == 0 and "General: links and hashtags are not checked" in err


def test_bad_ignored_topic_ids_send_nothing(run, tg, monkeypatch):
    monkeypatch.setenv("IGNORED_TOPIC_IDS", "nine")
    code, out, err = run("hello")
    assert code == 1 and out == "" and "IGNORED_TOPIC_IDS" in err
    assert tg.requests == []


def test_extract_from_text_keeps_design_marks():
    text = "Refs: https://example.com/# and https://b.com#, then c.io#. Not d.com/#top or e.com #tag"
    urls, tags = post.extract_from_text(text)
    assert urls == ["https://example.com/#", "https://b.com#", "c.io#", "d.com/#top", "e.com"]
    assert tags == ["#tag"]


def test_design_reference_is_only_a_duplicate_of_another_one(run, tg, store):
    store.save_message(CHAT_ID, 10, 7, {"example.com": "https://example.com/"}, [], 1)
    design = ("--topic", "42", "--dry-run")  # not a tier topic: design references are welcome
    code, _, err = run("ref https://example.com/#", *design, tier=None)
    assert code == 0 and "links: 1 (1 of them #-marked design references, 0 already posted)" in err

    store.save_message(CHAT_ID, 11, 7, {"example.com#": "https://example.com/#"}, [], 1)
    code, out, err = run("ref https://example.com#", *design, tier=None)
    assert code == 3 and out == ""
    assert "design reference already posted" in err and f"{LINK}/7/11" in err and f"{LINK}/7/10" not in err
    assert run("plain https://example.com", *design, tier=None)[0] == 3  # the plain link still repeats message 10


def test_sent_design_reference_is_recorded_with_its_mark(run, tg, store):
    # Telegram ends the link before the "#": the entity is "https://example.com", the mark is plain text.
    text = "ref https://example.com# and https://b.com/#"
    entities = [("url", "https://example.com"), ("url", "https://b.com/#")]
    tg.script.append(ok(tg_message(70, text, topic=42, entities=entities)))
    assert run(text, "--topic", "42", tier=None)[0] == 0
    assert store.message_links(CHAT_ID, 70) == ["example.com#", "b.com#"]
    assert [row[0] for row in store.db.execute("SELECT raw_url FROM links ORDER BY rowid")] == [
        "https://example.com#",
        "https://b.com/#",
    ]


# --- "#"-marked links don't belong in a tier topic ------------------------


def test_marked_link_for_a_tier_topic_is_refused(run, tg, store):
    code, out, err = run("New: https://example.com/# and https://plain.com/x")
    assert code == 6 and out == ""
    assert 'link ending in "#" (a design reference) in a post for a tier topic: https://example.com/#' in err
    assert "plain.com" not in err and "--allow-design-reference" in err
    assert tg.requests == [] and store.is_empty()


def test_marked_link_is_refused_in_a_dry_run_too(run, tg):
    code, out, _ = run("https://example.com#", "--dry-run", tier="3")
    assert code == 6 and out == "" and tg.requests == []


def test_allow_design_reference_sends_it_anyway(run, tg, store):
    text = "New: https://example.com/#"
    tg.script.append(ok(tg_message(80, text, entities=[("url", "https://example.com/#")])))
    code, out, err = run(text, "--allow-design-reference")
    assert code == 0 and out == f"{LINK}/101/80\n"
    assert 'link ending in "#"' in err  # still pointed out
    assert store.message_links(CHAT_ID, 80) == ["example.com#"]


def test_topic_given_by_id_is_still_recognised_as_a_tier_topic(run, tg):
    code, _, err = run("https://example.com#", "--topic", "102", "--dry-run", tier=None)
    assert code == 6 and "tier topic" in err
    assert run("https://example.com#", "--topic", "42", "--dry-run", tier=None)[0] == 0


def test_real_fragments_and_hashtags_are_fine_in_a_tier_topic(run, tg):
    code, _, err = run("https://example.com/#pricing https://b.com/#/route c.com #design", "--dry-run")
    assert code == 0 and "tier topic" not in err


def test_without_tier_topics_nothing_is_a_tier_topic(run, tg, monkeypatch):
    monkeypatch.delenv("TIER_TOPICS")
    assert run("https://example.com#", "--topic", "101", "--dry-run", tier=None)[0] == 0


def test_malformed_tier_topics_does_not_block_an_explicit_topic(run, tg, monkeypatch):
    monkeypatch.setenv("TIER_TOPICS", "1=one")
    code, _, err = run("https://example.com#", "--topic", "101", "--dry-run", tier=None)
    assert code == 0 and "cannot tell whether topic 101 is a tier topic" in err


def test_marked_link_into_an_ignored_tier_topic_is_not_checked(run, tg, monkeypatch):
    monkeypatch.setenv("IGNORED_TOPIC_IDS", "101")  # the bot wouldn't answer there either
    assert run("https://example.com#", "--dry-run")[0] == 0


def test_marked_and_repeated_reports_both_and_refuses_for_the_mark(run, tg, store):
    store.save_message(CHAT_ID, 11, 7, {"example.com#": "https://example.com/#"}, [], 1)
    code, out, err = run("https://example.com#")
    assert code == 6 and out == ""
    assert "design reference already posted" in err and f"{LINK}/7/11" in err
    assert run("https://example.com#", "--allow-design-reference")[0] == 3  # the repeat is still refused
    assert tg.requests == []


def test_mark_only_telegram_noticed_is_flagged_after_sending(run, tg):
    text = "see пример.example#"  # our regex does not link bare non-ASCII domains, Telegram does
    tg.script.append(ok(tg_message(81, text, entities=[("url", "пример.example")])))
    code, out, err = run(text)
    assert code == 0 and out == f"{LINK}/101/81\n"
    assert 'holds a link ending in "#" not spotted before sending' in err


# --- links an admin archived with /archive -------------------------------

ARCHIVED_AT = 1_797_000_000  # 2026-12-11 UTC


@pytest.fixture
def archive(store):
    def _archive(url="https://example.com/tool", reason="out of date,\nsee the wiki", message_id=5):
        key = normalize_url(url)
        store.archive_message(CHAT_ID, message_id, 7, {key: url}, reason, ARCHIVED_AT, 1, "the old post")
        return key

    return _archive


def test_archived_link_is_refused_with_its_date_and_reason(run, tg, store, archive):
    archive()
    code, out, err = run("Back again: http://www.example.com/tool/?ref=1 and https://fine.com")
    assert code == 7 and out == "" and tg.requests == []
    assert "archived link: http://www.example.com/tool/?ref=1 (archived on 2026-12-11: out of date, see the wiki)" in err
    assert "fine.com" not in err and "--allow-archived" in err
    assert store.all_message_ids(CHAT_ID) == []


def test_archived_link_is_refused_in_a_dry_run_too(run, tg, archive):
    archive(reason="")
    code, out, err = run("example.com/tool", "--dry-run", tier="2")
    assert code == 7 and out == "" and tg.requests == []
    assert "(archived on 2026-12-11: no reason given)" in err


def test_allow_archived_sends_it_anyway(run, tg, store, archive):
    key = archive()
    text = "Back: https://example.com/tool"
    tg.script.append(ok(tg_message(82, text, entities=[("url", "https://example.com/tool")])))
    code, out, err = run(text, "--allow-archived")
    assert code == 0 and out == f"{LINK}/101/82\n"
    assert "archived link: https://example.com/tool" in err  # still pointed out
    assert store.message_links(CHAT_ID, 82) == [key]
    assert list(store.archived_links(CHAT_ID)) == [key]  # posting it does not unarchive it


def test_unarchived_link_can_be_posted_again(run, tg, store, archive):
    store.unarchive(CHAT_ID, archive(), ARCHIVED_AT + 1)
    code, _, err = run("https://example.com/tool", "--dry-run")
    assert code == 0 and "archived link" not in err


def test_archived_check_respects_the_design_reference_namespace(run, tg, archive):
    archive("https://example.com/#")
    assert run("https://example.com/", "--dry-run", "--topic", "42", tier=None)[0] == 0
    assert run("https://example.com#", "--dry-run", "--topic", "42", tier=None)[0] == 7


def test_archived_link_into_general_or_an_ignored_topic_is_not_checked(run, tg, monkeypatch, archive):
    archive()
    assert run("https://example.com/tool", "--dry-run", "--topic", "1", tier=None)[0] == 0  # General
    monkeypatch.setenv("IGNORED_TOPIC_IDS", "101")
    assert run("https://example.com/tool", "--dry-run")[0] == 0


def test_archived_and_repeated_reports_both_and_refuses_for_the_archive(run, tg, store, archive):
    key = archive()
    store.save_message(CHAT_ID, 11, 7, {key: "https://example.com/tool"}, [], 1)  # another live copy
    code, out, err = run("https://example.com/tool")
    assert code == 7 and out == "" and "archived link:" in err
    assert run("https://example.com/tool", "--allow-archived")[0] == 3  # the repeat is still refused
    assert tg.requests == []


def test_archived_link_only_telegram_noticed_is_flagged_after_sending(run, tg, archive):
    archive("https://пример.example/x")
    text = "see пример.example/x"  # our regex does not link bare non-ASCII domains, Telegram does
    tg.script.append(ok(tg_message(83, text, entities=[("url", "пример.example/x")])))
    code, out, err = run(text)
    assert code == 0 and out == f"{LINK}/101/83\n"
    assert "holds an archived link not spotted before sending" in err


# --- "Note:" lines (and the older "Watch out:") go out in bold -----------


def bold(text, line):
    """The bold entity Telegram expects for ``line`` of ``text`` (UTF-16 offsets)."""
    return {"type": "bold", "offset": utf16_len(text[: text.index(line)]), "length": utf16_len(line)}


def test_bold_entities_cover_each_watch_out_line():
    text = "Intro 🎉 line\nWatch out: breaking change 👀\nmore text\nWatch out: second one"
    entities = post.bold_entities(text)
    assert entities == [bold(text, "Watch out: breaking change 👀"), bold(text, "Watch out: second one")]
    assert entities[0] == {"type": "bold", "offset": 14, "length": 29}  # the emoji count as 2 units each
    assert [post.entity_text(text, e) for e in entities] == ["Watch out: breaking change 👀", "Watch out: second one"]


def test_bold_entities_cover_each_note_line():
    text = "Intro 🎉 line\nNote: breaking change 👀\nmore text\n  Note: second one \nWatch out: older wording"
    entities = post.bold_entities(text)
    lines = ["Note: breaking change 👀", "Note: second one", "Watch out: older wording"]
    assert entities == [bold(text, line) for line in lines]
    assert entities[0] == {"type": "bold", "offset": 14, "length": 24}  # the emoji count as 2 units each
    assert [post.entity_text(text, e) for e in entities] == lines
    assert post.bold_entities("Note:") == [{"type": "bold", "offset": 0, "length": 5}]


def test_bold_entity_leaves_out_the_whitespace_around_the_line():
    text = "first\n  Watch out: indented  \nlast"
    assert post.bold_entities(text) == [bold(text, "Watch out: indented")]


def test_whole_message_can_be_one_bold_line():
    assert post.bold_entities("Watch out: only this") == [{"type": "bold", "offset": 0, "length": 20}]
    assert post.bold_entities("Watch out:") == [{"type": "bold", "offset": 0, "length": 10}]


@pytest.mark.parametrize(
    "text",
    ["", "nothing special", "Please Watch out: mid-line", "watch out: lower case", "Watch out - no colon", "Watchout: x"]
    + ["Please Note: mid-line", "note: lower case", "Note - no colon", "Notes: x", "Footnote: x", "NOTE: x"],
)
def test_other_lines_are_not_bold(text):
    assert post.bold_entities(text) == []


def test_watch_out_line_is_sent_bold_as_an_entity_in_plain_text(run, tg):
    text = "Release 2.0 *is* <out> & _ready_ 🎉\nWatch out: config.yml moved, see https://example.com/a #Breaking\nEnjoy"
    line = "Watch out: config.yml moved, see https://example.com/a #Breaking"
    entities = [("bold", line), ("url", "https://example.com/a"), ("hashtag", "#Breaking")]
    tg.script.append(ok(tg_message(90, text, entities=entities)))
    code, out, err = run(text)
    assert code == 0 and out == f"{LINK}/101/90\n"
    assert tg.requests == [
        {
            "chat_id": CHAT_ID,
            "text": text,  # untouched: markup characters are just characters
            "message_thread_id": 101,
            "link_preview_options": {"is_disabled": True},
            "entities": [bold(text, line)],
        }
    ]  # and still no parse_mode
    assert f"bold line: {line}" in err


def test_note_line_is_sent_bold_as_an_entity_in_plain_text(run, tg):
    text = "Release 2.0 🎉\nNote: config.yml moved, see https://example.com/a #Breaking\nEnjoy"
    line = "Note: config.yml moved, see https://example.com/a #Breaking"
    entities = [("bold", line), ("url", "https://example.com/a"), ("hashtag", "#Breaking")]
    tg.script.append(ok(tg_message(94, text, entities=entities)))
    code, out, err = run(text)
    assert code == 0 and out == f"{LINK}/101/94\n"
    assert tg.requests[0]["entities"] == [bold(text, line)] and "parse_mode" not in tg.requests[0]
    assert f"bold line: {line}" in err


def test_links_and_hashtags_on_a_bold_line_are_recorded_as_usual(run, tg, store):
    text = "Watch out: https://example.com/a is gone, use b.com# #Moved"
    entities = [("bold", text), ("url", "https://example.com/a"), ("url", "b.com"), ("hashtag", "#Moved")]
    tg.script.append(ok(tg_message(91, text, topic=42, entities=entities)))
    assert run(text, "--topic", "42", tier=None)[0] == 0
    assert store.message_links(CHAT_ID, 91) == ["example.com/a", "b.com#"]
    assert store.message_hashtags(CHAT_ID, 91) == ["#moved"]


def test_duplicate_check_still_sees_a_link_on_a_bold_line(run, tg, store):
    store.save_message(CHAT_ID, 10, 7, {"example.com/a": "https://example.com/a"}, [], 1)
    code, out, err = run("Watch out: again https://example.com/a")
    assert code == 3 and out == "" and f"{LINK}/7/10" in err
    assert tg.requests == []


def test_message_without_a_watch_out_line_carries_no_entities(run, tg):
    tg.script.append(ok(tg_message(92, "nothing to watch out: for")))
    assert run("nothing to watch out: for")[0] == 0
    assert "entities" not in tg.requests[0]


def test_dry_run_says_which_lines_will_be_bold(run, tg, store):
    code, out, err = run("Hello\r\nNote: one\r\nplain\r\nWatch out: two 🎉\r\nNote: three\r\n", "--dry-run")
    assert code == 0 and out == ""
    assert "bold line: Note: one\n" in err and "bold line: Watch out: two 🎉\n" in err
    assert "bold line: Note: three\n" in err and "3 line(s) in bold" in err
    assert tg.requests == [] and store.is_empty()

    _, _, err = run("Hello", "--dry-run")
    assert 'bold lines: none (no line starts with "Note:")' in err and "0 line(s) in bold" in err


def test_bold_that_telegram_dropped_is_pointed_out(run, tg):
    tg.script.append(ok(tg_message(93, "Watch out: x")))  # no bold entity came back
    code, out, err = run("Watch out: x")
    assert code == 0 and out == f"{LINK}/101/93\n"
    assert "did not keep the bold formatting" in err


# --- limits and failures -------------------------------------------------


def test_text_length_limit_is_4096_utf16_units(run, tg):
    tg.script.append(ok(tg_message(1, "x" * 4096)))
    assert run("x" * 4096)[0] == 0
    code, out, err = run("x" * 4097)
    assert code == 1 and out == "" and "4097" in err and "4096" in err
    code, _, err = run("🎉" * 2049)  # 2 UTF-16 units each
    assert code == 1 and "4098" in err
    assert len(tg.requests) == 1


def test_empty_text_is_an_error(run, tg):
    code, out, err = run(" \n\n")
    assert code == 1 and out == "" and "empty" in err
    assert tg.requests == []


def test_rate_limit_is_waited_out(run, tg, store):
    tg.script += [flood(7), flood(2), ok(tg_message(40, "hi https://example.com/a", entities=[("url", "https://example.com/a")]))]
    code, out, err = run("hi https://example.com/a")
    assert code == 0 and out == f"{LINK}/101/40\n"
    assert tg.sleeps == [8, 3]  # retry_after, plus a second of margin
    assert len(tg.requests) == 3 and "rate limited" in err
    assert store.message_links(CHAT_ID, 40) == ["example.com/a"]


def test_rate_limit_gives_up_eventually(run, tg, store):
    tg.script += [flood(1)] * post.MAX_ATTEMPTS
    code, out, err = run("hi https://example.com/a")
    assert code == 1 and out == "" and "not sent" in err
    assert len(tg.requests) == post.MAX_ATTEMPTS and store.is_empty()


def test_very_long_flood_wait_is_reported_not_slept(run, tg):
    tg.script.append(flood(post.MAX_RETRY_WAIT + 1))
    code, _, err = run("hi")
    assert code == 1 and "retry after" in err and tg.sleeps == []


def test_telegram_refusal_is_not_sent_and_not_recorded(run, tg, store):
    tg.script.append((400, {"ok": False, "error_code": 400, "description": "Bad Request: message thread not found"}))
    code, out, err = run("hi https://example.com/a")
    assert code == 1 and out == ""
    assert "message thread not found" in err
    assert store.is_empty()


def test_connection_failure_is_not_retried_and_hides_the_token(run, tg, store):
    tg.script.append(URLError(f"timed out talking to https://api.telegram.org/bot{TOKEN}/sendMessage"))
    code, out, err = run("hi https://example.com/a")
    assert code == 5 and out == ""
    assert "may or may not" in err and "<token>" in err
    assert len(tg.requests) == 1  # a retry could post the message twice
    assert store.is_empty()


def test_server_error_leaves_the_outcome_unknown(run, tg):
    tg.script.append((502, {}))
    code, out, err = run("hi")
    assert code == 5 and out == "" and "may or may not" in err
    assert len(tg.requests) == 1


def test_sent_but_not_recorded_still_prints_the_link(run, tg, monkeypatch):
    def broken(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(Store, "save_message", broken)
    text = "hi https://example.com/a"
    tg.script.append(ok(tg_message(77, text, entities=[("url", "https://example.com/a")])))
    code, out, err = run(text)
    assert code == 4
    assert out == f"{LINK}/101/77\n"
    assert "SENT" in err and "do not send it again" in err


# --- the links-watcher command -------------------------------------------


def test_cli_dispatches_post(tg, tmp_path, capsys):
    path = tmp_path / "t.txt"
    path.write_text("hello")
    tg.script.append(ok(tg_message(3, "hello")))
    with pytest.raises(SystemExit) as exit_info:
        cli.main(["post", "--tier", "1", "--text-file", str(path)])
    assert exit_info.value.code == 0
    assert capsys.readouterr().out == f"{LINK}/101/3\n"


def test_cli_without_arguments_runs_the_bot(monkeypatch):
    import links_watcher.bot

    started = []
    monkeypatch.setattr(links_watcher.bot, "main", lambda: started.append(True))
    cli.main([])
    assert started == [True]


def test_cli_rejects_unknown_commands(capsys):
    with pytest.raises(SystemExit) as exit_info:
        cli.main(["psot"])
    assert exit_info.value.code == 2
    assert "unknown command" in capsys.readouterr().err


# --- kept texts ----------------------------------------------------------


def test_the_text_of_a_sent_message_is_kept_even_without_links(run, tg, store):
    tg.script.append(ok(tg_message(40, "just words")))
    assert run("just words")[0] == 0
    kept = store.post(CHAT_ID, 40)
    assert kept.text == "just words" and kept.thread_id == 101 and kept.posted_at == 1_800_000_000
    assert not store.has_message(CHAT_ID, 40)  # still nothing among the links and hashtags


def test_the_same_text_is_not_posted_twice_to_one_topic(run, tg):
    tg.script.append(ok(tg_message(40, "just words")))
    assert run("just words")[0] == 0
    code, out, err = run("just words")
    assert code == 3 and out == "" and f"{LINK}/101/40" in err
    assert len(tg.requests) == 1
    tg.script.append(ok(tg_message(41, "just words", topic=102)))
    assert run("just words", tier="2")[0] == 0  # another topic is another matter
    tg.script.append(ok(tg_message(42, "just words")))
    assert run("just words", "--allow-duplicate")[0] == 0


def test_a_database_from_before_kept_texts_is_upgraded_in_place(tmp_path):
    path = str(tmp_path / "old.db")
    old = Store(path)
    old.save_message(CHAT_ID, 5, 101, {"example.com/a": "https://example.com/a"}, ["#news"], 1)
    old.db.execute("DROP TABLE posts")  # what a database written by an older version looks like
    old.db.commit()
    old.close()
    upgraded = Store(path)
    assert upgraded.post(CHAT_ID, 5) is None and upgraded.message_links(CHAT_ID, 5) == ["example.com/a"]
    upgraded.save_text(CHAT_ID, 5, 101, "words", 1)
    assert upgraded.post(CHAT_ID, 5).text == "words"
    upgraded.close()


def test_forgetting_a_message_drops_its_kept_text(store):
    store.save_text(CHAT_ID, 5, 101, "words", 1)
    store.purge_message(CHAT_ID, 5)
    assert store.post(CHAT_ID, 5) is None


# --- batches -------------------------------------------------------------


def refused(description):
    return 400, {"ok": False, "error_code": 400, "description": f"Bad Request: {description}"}


@pytest.fixture
def batch(tmp_path, capsys):
    """batch(items, *args) -> (exit code, stdout, stderr); ``items`` is a list, or the raw file text."""

    def _batch(items, *args):
        path = tmp_path / "batch.json"
        path.write_text(items if isinstance(items, str) else json.dumps(items), encoding="utf-8")
        code = post.main(["--batch", str(path), *args])
        out, err = capsys.readouterr()
        assert TOKEN not in out + err
        return code, out, err

    return _batch


THREE = [
    {"tier": 1, "text": "one https://example.com/1"},
    {"tier": 2, "text": "two, no link"},
    {"topic": 555, "text": "Watch out: three"},
]


def three_answers():
    return [
        ok(tg_message(51, THREE[0]["text"], entities=[("url", "https://example.com/1")])),
        ok(tg_message(52, THREE[1]["text"], topic=102)),
        ok(tg_message(53, THREE[2]["text"], topic=555)),
    ]


def test_batch_sends_every_item_paced_and_prints_each_link(batch, tg, store):
    tg.script += three_answers()
    code, out, err = batch(THREE)
    assert code == 0
    assert out.splitlines() == [f"{LINK}/101/51", f"{LINK}/102/52", f"{LINK}/555/53"]
    assert [r.get("message_thread_id") for r in tg.requests] == [101, 102, 555]
    assert tg.requests[2]["entities"] == [{"type": "bold", "offset": 0, "length": 16}]
    assert tg.sleeps == [post.BATCH_PAUSE, post.BATCH_PAUSE]  # between sends: about 20 a minute
    assert store.message_links(CHAT_ID, 51) == ["example.com/1"]
    assert [store.post(CHAT_ID, mid).text for mid in (51, 52, 53)] == [item["text"] for item in THREE]


def test_batch_accepts_one_json_object_per_line_and_stdin(tg, monkeypatch, capsys):
    lines = "\n".join(json.dumps(item) for item in THREE) + "\n\n"
    monkeypatch.setattr(post.sys, "stdin", io.TextIOWrapper(io.BytesIO(lines.encode())))
    tg.script += three_answers()
    assert post.main(["--batch", "-"]) == 0
    assert len(capsys.readouterr().out.splitlines()) == 3


def test_batch_sends_nothing_if_any_item_fails_the_checks(batch, tg, store):
    store.save_message(CHAT_ID, 5, 101, {"example.com/taken": "https://example.com/taken"}, [], 1)
    items = [THREE[0], {"tier": 1, "text": "x https://example.com/taken"}, {"tier": 1, "text": "y" * 5000}]
    code, out, err = batch(items)
    assert code == 3 and out == "" and tg.requests == []  # the first failing item's code
    assert "item 2: error: refused, 1 link(s) already posted" in err
    assert "item 3: error: the text is 5000 characters" in err
    assert "2 of 3 item(s) failed the checks (item 2, 3); nothing sent" in err


@pytest.mark.parametrize(
    "items, code, words",
    [
        ([{"tier": 1, "text": "a example.com/x"}, {"tier": 2, "text": "b example.com/x"}], 3, "already in item 1"),
        ([{"tier": 1, "text": "same"}, {"tier": 1, "text": "same"}], 3, "same text and topic as item 1"),
        ([{"tier": 1, "text": "a https://example.com/#"}], 6, 'ending in "#"'),
        ([{"tier": 1, "text": " "}], 1, "the text is empty"),
        ([{"tier": 1, "text": "a", "allow-duplicate": True}], 1, "unknown key(s) allow-duplicate"),
        ([{"text": "a"}], 1, "needs 'tier' or 'topic'"),
        ([{"tier": "1", "text": "a"}], 1, "must be a whole number"),
        ([{"tier": 1, "text": "a", "allow_duplicate": "yes"}], 1, "must be true or false"),
        ([{"tier": 9, "text": "a"}], 1, "no topic for tier 9"),
        (["a"], 1, "not a JSON object"),
        ("[{", 1, "not valid JSON"),
        ("[]", 1, "holds no items"),
    ],
)
def test_batch_refuses_bad_items_before_sending_anything(batch, tg, items, code, words):
    got, out, err = batch(items)
    assert got == code and out == "" and tg.requests == []
    assert words in err


def test_batch_allow_flags_work_per_item_and_for_the_whole_run(batch, tg):
    items = [{"tier": 1, "text": "a example.com/x"}, {"tier": 2, "text": "b example.com/x", "allow_duplicate": True}]
    assert batch(items, "--dry-run")[0] == 0
    items[1].pop("allow_duplicate")
    assert batch(items, "--dry-run")[0] == 3
    assert batch(items, "--dry-run", "--allow-duplicate")[0] == 0
    assert tg.requests == []


def test_batch_stops_at_the_first_failure_and_says_what_went_out(batch, tg, store):
    tg.script += [three_answers()[0], refused("message thread not found")]
    code, out, err = batch(THREE)
    assert code == 1
    assert out == f"{LINK}/101/51\n" and len(tg.requests) == 2  # item 3 was never tried
    assert "batch stopped at item 2 of 3" in err
    assert "sent: item 1 (their links are on stdout)" in err
    assert "item 2: not sent" in err and "not attempted: item 3" in err
    assert "rerun with --start 2" in err


def test_rerunning_a_stopped_batch_does_not_post_twice(batch, tg):
    tg.script += [*three_answers()[:2], URLError("reset")]
    code, out, err = batch(THREE)
    assert code == 5 and len(out.splitlines()) == 2
    assert "item 3: UNKNOWN" in err and "--start 3 if it is not there" in err
    # The same command again: what already went out is recognised, and nothing is sent.
    code, out, err = batch(THREE)
    assert code == 3 and out == "" and len(tg.requests) == 3
    assert "item 1: error: refused, 1 link(s) already posted" in err
    assert "item 2: error: refused, this exact text was already posted" in err
    # --start picks up where it stopped.
    tg.script.append(three_answers()[2])
    code, out, err = batch(THREE, "--start", "3")
    assert code == 0 and out == f"{LINK}/555/53\n"


def test_batch_sent_but_not_recorded_stops_and_points_past_the_item(batch, tg, monkeypatch):
    monkeypatch.setattr(Store, "save_text", lambda *a, **k: (_ for _ in ()).throw(sqlite3.OperationalError("locked")))
    tg.script += three_answers()
    code, out, err = batch(THREE)
    assert code == 4 and out == f"{LINK}/101/51\n" and len(tg.requests) == 1
    assert "item 1: SENT as well" in err and "rerun with --start 2" in err


def test_batch_waits_out_a_rate_limit(batch, tg):
    tg.script += [three_answers()[0], flood(7), *three_answers()[1:]]
    code, out, err = batch(THREE)
    assert code == 0 and len(out.splitlines()) == 3
    assert tg.sleeps == [post.BATCH_PAUSE, 8, post.BATCH_PAUSE]


def test_batch_dry_run_and_start_bounds(batch, tg):
    code, out, err = batch(THREE, "--dry-run")
    assert code == 0 and out == "" and "would send 3 message(s)" in err
    assert batch(THREE, "--start", "4")[0] == 1
    assert tg.requests == []


@pytest.mark.parametrize(
    "argv",
    [["--batch", "b.json", "--tier", "1"], ["--batch", "b.json", "--text-file", "t"], ["--tier", "1"],
     ["--tier", "1", "--text-file", "t", "--start", "2"]],
)
def test_batch_usage_errors(argv):
    with pytest.raises(SystemExit) as exit_info:
        post.main(argv)
    assert exit_info.value.code == 2
