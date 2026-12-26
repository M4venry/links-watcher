"""Links that point to each other: relate, unrelate, relations, relations-write, relations-check.

A temp database and a fake HTTP layer, as in test_manage, test_move and test_dead. The posts are
invented, in the form the other tests know: a title with a score, the address, a description, a
Note, hashtags.
"""

import asyncio
import hashlib
import json
import sqlite3
from datetime import date
from pathlib import Path
from urllib.error import URLError

import pytest
from telegram.error import BadRequest

from links_watcher import deadmark, manage, post, relations, relcheck, relmark
from links_watcher.bot import TelegramResponder, extract
from links_watcher.checker import Checker, Incoming, archive_post, handle
from links_watcher.import_export import import_export
from links_watcher.relmark import Name
from links_watcher.store import Dead, Relation, Store
from test_bot import make_message
from test_manage import CHAT, DONE, methods, posted, run  # noqa: F401
from test_post import CHAT_ID, LINK, db_path, ok, refused, store, tg, tg_message  # noqa: F401

# name -> (message id, topic, address, description, hashtag)
POSTS = {
    "Paddle": (11, 101, "https://paddle.com", "Merchant of record for software.", "#payments"),
    "Polar": (12, 101, "https://polar.sh", "Payments for developers.", "#payments"),
    "IINA": (13, 102, "https://iina.io", "The modern video player for macOS.", "#video"),
    "VLC": (14, 102, "https://www.videolan.org/vlc/", "Plays everything.", "#video"),
    "yabai": (15, 101, "https://github.com/koekeishiya/yabai", "A tiling window manager for macOS.", "#macos"),
    "SketchyBar": (16, 101, "https://github.com/FelixKratz/SketchyBar", "A custom status bar.", "#macos"),
    "Rust": (17, 103, "https://www.rust-lang.org", "A language empowering everyone.", "#dev"),
    "Tauri": (18, 103, "https://tauri.app", "Build small desktop apps.", "#dev"),
    "Vite": (19, 103, "https://vite.dev", "Next generation frontend tooling.", "#dev"),
    "FFmpeg": (20, 102, "https://ffmpeg.org", "Record, convert and stream audio and video.", "#video"),
    "HandBrake": (21, 102, "https://handbrake.fr", "The open source video transcoder.", "#video"),
    "Homebrew": (22, 101, "https://brew.sh", "The missing package manager for macOS.", "#macos"),
    "mise": (23, 101, "https://mise.jdx.dev", "Dev tools, env vars, tasks.", "#dev"),
}
KEYS = {
    "Paddle": "paddle.com", "Polar": "polar.sh", "IINA": "iina.io", "VLC": "videolan.org/vlc",
    "yabai": "github.com/koekeishiya/yabai", "SketchyBar": "github.com/FelixKratz/SketchyBar",
    "Rust": "rust-lang.org", "Tauri": "tauri.app", "Vite": "vite.dev", "FFmpeg": "ffmpeg.org",
    "HandBrake": "handbrake.fr", "Homebrew": "brew.sh", "mise": "mise.jdx.dev",
}
PAIRS = [
    ("alternative", "Paddle", "Polar"),
    ("alternative", "IINA", "VLC"),
    ("complement", "yabai", "SketchyBar"),
    ("complement", "Rust", "Tauri"),
    ("complement", "Tauri", "Vite"),
    ("related", "FFmpeg", "HandBrake"),
    ("related", "Homebrew", "mise"),
]
EDITED = ok(True)  # what the commands need to know of an edit that went through


def text_of(name):
    _mid, _topic, address, words, tag = POSTS[name]
    return f"{name} — 4/5\n{address}\n\n{words}\n\nNote: checked in December\n{tag}"


def mid(name):
    return POSTS[name][0]


def link(name):
    return f"{LINK}/{POSTS[name][1]}/{POSTS[name][0]}"


@pytest.fixture
def dictionary(posted):
    """The thirteen posts, as the command line sent them."""
    for name, (message_id, topic, *_rest) in POSTS.items():
        posted(message_id, text_of(name), topic=topic)


@pytest.fixture
def related(store, dictionary):
    """related(kind, a, b): a relation already recorded and written on both posts."""

    def _related(kind, a, b):
        store.set_relations(CHAT_ID, [(KEYS[a], KEYS[b], kind)], 1_000)
        graph = relations.Graph.load(store, CHAT_ID)
        for name in (a, b):
            lines = relations.outgoing(store, CHAT_ID, mid(name), text_of(name), graph)[1]
            store.save_relation_lines(CHAT_ID, mid(name), lines.signature)

    return _related


def rows(store):
    return [(r.a, r.b, r.kind) for r in store.relations(CHAT_ID)]


def shown(request):
    return [(e["type"], post.entity_text(request["text"], e), e.get("url")) for e in request.get("entities", [])]


def lines_of(request, name):
    """What an edit put under the post's own text."""
    assert request["text"].startswith(text_of(name)), "the post itself must be there to the letter"
    return request["text"][len(text_of(name)):]


# --- the lines -----------------------------------------------------------------


def test_one_line_for_each_kind_that_has_any_each_name_a_link_to_that_post():
    names = {
        "alternative": [Name("Polar", f"{LINK}/101/12")],
        "complement": [Name("Stripe Tax", f"{LINK}/101/30"), Name("Zed", f"{LINK}/102/31")],
    }
    lines = relmark.block(names, 4000)
    assert lines.text == "⚖️ Alternative: Polar\n🧩 Works with: Stripe Tax · Zed" and lines.cut == 0
    assert [(e["type"], post.entity_text(lines.text, e), e["url"]) for e in lines.entities] == [
        ("text_link", "Polar", f"{LINK}/101/12"),
        ("text_link", "Stripe Tax", f"{LINK}/101/30"),
        ("text_link", "Zed", f"{LINK}/102/31"),
    ]


def test_the_lines_go_under_the_post_after_an_empty_line_and_the_post_stays_to_the_letter():
    body = text_of("Paddle")
    bold = post.bold_entities(body)
    lines = relmark.block({"related": [Name("Polar", f"{LINK}/101/12")]}, 4000)
    text, entities = relmark.append(body, bold, lines)
    assert text == body + "\n\n📎 Related: Polar"
    assert entities[: len(bold)] == bold and post.entity_text(text, entities[-1]) == "Polar"
    # A post with no relations has no such line: it is the same text and the same formatting.
    assert relmark.append(body, bold, relmark.Block()) == (body, bold)


def test_the_words_and_marks_hold_no_link_no_hashtag_and_no_forbidden_icon():
    for look in relmark.LOOKS.values():
        words = [*[label for pair in look.labels.values() for label in pair], look.after_label, look.between, look.more.format(3)]
        assert post.extract_from_text(" ".join(words)) == ([], [])
        assert not set("".join(words)) & set("+✚➕✕✖❌×†✝☩🧍🧑👤👥🤝")
    assert set(relmark.LOOK.labels) == set(relmark.KINDS) == {"alternative", "complement", "related"}


def test_the_other_look_is_words_alone_with_the_label_in_italics():
    lines = relmark.block({"alternative": [Name("Polar", "https://t.me/c/1/2"), Name("VLC", "https://t.me/c/1/3")]}, 4000, relmark.LOOKS["words"])
    assert lines.text == "Instead: Polar, VLC"
    assert lines.entities[0] == {"type": "italic", "offset": 0, "length": 7}


def test_a_dead_post_is_named_struck_through():
    lines = relmark.block({"related": [Name("HandBrake", f"{LINK}/102/21", dead=True)]}, 4000)
    assert [(e["type"], post.entity_text(lines.text, e)) for e in lines.entities] == [
        ("strikethrough", "HandBrake"), ("text_link", "HandBrake"),
    ]


def test_a_name_never_makes_a_hashtag_and_stays_on_one_line():
    assert relmark.clean_name("C# and #rust\ntools") == "C# and rust tools"
    assert len(relmark.clean_name("x" * 200)) == relmark.MAX_NAME_LEN


def test_names_that_do_not_fit_are_left_out_never_the_post():
    names = {"alternative": [Name(n, f"{LINK}/101/{i}") for i, n in enumerate(["Aaaa", "Bbbb", "Cccc"])], "related": [Name("Zzzz", f"{LINK}/101/9")]}
    whole = relmark.block(names, 4000)
    assert whole.text == "⚖️ Alternatives: Aaaa · Bbbb · Cccc\n📎 Related: Zzzz"
    room = post.utf16_len("⚖️ Alternatives: Aaaa · and 2 more")
    tight = relmark.block(names, room)
    assert tight.text == "⚖️ Alternatives: Aaaa · and 2 more" and tight.cut == 3  # two names, and the Related line
    assert post.utf16_len(tight.text) <= room
    assert relmark.block(names, 5) == relmark.Block("", [], 4)


def test_lines_are_told_apart_from_what_somebody_typed():
    body = "Tool — 4/5\nhttps://example.com\n\nRelated: example.org is close\n#tools"
    lines = relmark.block({"related": [Name("Polar", f"{LINK}/101/12")]}, 4000)
    text, entities = relmark.append(body, [], lines)
    typed = {"type": "url", "offset": text.index("example.org"), "length": 11}
    spans = relmark.own_spans(text, [*entities, typed])
    assert len(spans) == 1 and text[spans[0][0] :].startswith("📎 Related: Polar")
    assert relmark.foreign(text, [*entities, typed]) == [typed]
    assert relmark.without_lines(text, entities) == body
    # A line that only looks like one (no link to a message in it) is the post's own.
    assert relmark.own_spans("📎 Related: example.org", [{"type": "url", "offset": 12, "length": 11}]) == []


def test_lines_of_any_look_ever_used_are_recognised(monkeypatch):
    lines = relmark.block({"alternative": [Name("Polar", f"{LINK}/101/12")]}, 4000, relmark.LOOKS["words"])
    text, entities = relmark.append("Tool", [], lines)
    assert relmark.without_lines(text, entities) == "Tool"
    monkeypatch.setattr(relmark, "PAST_LABELS", ("Rival: ",))
    assert relmark.own_spans("Rival: Polar", [{"type": "text_link", "offset": 7, "length": 5, "url": f"{LINK}/101/12"}])


# --- the database ----------------------------------------------------------------


def test_a_relation_is_one_row_that_holds_in_both_directions(store):
    store.set_relations(CHAT_ID, [("polar.sh", "paddle.com", "alternative")], 5)
    assert store.relations(CHAT_ID) == [Relation("paddle.com", "polar.sh", "alternative", 5)]
    graph = relations.Graph.load(store, CHAT_ID)
    assert graph.kind("paddle.com", "polar.sh") == graph.kind("polar.sh", "paddle.com") == "alternative"
    # Two links have at most one: the other way round is the same row.
    store.set_relations(CHAT_ID, [("paddle.com", "polar.sh", "related")], 6)
    assert [(r.a, r.b, r.kind) for r in store.relations(CHAT_ID)] == [("paddle.com", "polar.sh", "related")]
    assert store.delete_relation(CHAT_ID, "polar.sh", "paddle.com") and store.relations(CHAT_ID) == []


def test_many_pairs_are_written_together_or_not_at_all(store):
    with pytest.raises(sqlite3.IntegrityError):
        store.set_relations(CHAT_ID, [("a.com", "b.com", "related"), ("c.com", "c.com", "related")], 5)
    assert store.relations(CHAT_ID) == []


def test_the_new_tables_are_added_to_a_live_database_and_nothing_else_changes(tmp_path):
    path = str(tmp_path / "live.db")
    old = Store(path)
    old.db.executescript("DROP TABLE relations; DROP TABLE relation_lines;")  # as the version before left it
    old.save_message(CHAT_ID, 5, 101, {"example.com/a": "https://example.com/a"}, ["#tools"], 1_000)
    old.save_text(CHAT_ID, 5, 101, "Tool\nhttps://example.com/a\n#tools", 1_000)
    old.save_dead(CHAT_ID, 5, "2026-12-01")
    old.archive_message(CHAT_ID, 6, 101, {"gone.com": "gone.com"}, "old", 2_000, 1_000, "text")
    old.db.execute("PRAGMA user_version = 1")
    old.db.commit()
    before = "\n".join(old.db.iterdump())
    tables = {row[0] for row in old.db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    old.close()

    new = Store(path)  # the next start
    assert new.upgrade() == 0 and new.db.execute("PRAGMA user_version").fetchone()[0] == 1
    now = {row[0] for row in new.db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert now - tables == {"relations", "relation_lines"} and tables <= now
    assert new.relations(CHAT_ID) == [] and new.relation_line_posts(CHAT_ID) == []
    kept = "\n".join(line for line in new.db.iterdump() if "relation" not in line)
    assert kept == before
    new.close()


# --- relate ----------------------------------------------------------------------


def test_relate_records_the_pair_once_and_edits_both_posts(run, tg, store, dictionary):
    tg.script += [EDITED, EDITED]
    code, out, err = run("relate", "paddle.com", "https://polar.sh/", "--kind", "alternative")
    assert code == 0
    assert out == f"related\talternative\tpaddle.com\tpolar.sh\nwritten\t{link('Paddle')}\nwritten\t{link('Polar')}\n"
    assert rows(store) == [("paddle.com", "polar.sh", "alternative")]
    assert methods(tg) == ["editMessageText", "editMessageText"]
    paddle, polar = tg.requests
    assert paddle["message_id"] == 11 and paddle["text"] == text_of("Paddle") + "\n\n⚖️ Alternative: Polar"
    assert polar["message_id"] == 12 and polar["text"] == text_of("Polar") + "\n\n⚖️ Alternative: Paddle"
    assert paddle["link_preview_options"] == {"is_disabled": True} and "parse_mode" not in paddle
    assert shown(paddle) == [("bold", "Note: checked in December", None), ("text_link", "Polar", link("Polar"))]
    assert shown(polar) == [("bold", "Note: checked in December", None), ("text_link", "Paddle", link("Paddle"))]
    # The kept text, the links and the hashtags are what they were.
    assert store.post(CHAT_ID, 11).text == text_of("Paddle")
    assert store.message_links(CHAT_ID, 11) == ["paddle.com"] and store.message_hashtags(CHAT_ID, 11) == ["#payments"]
    assert run("show", "11")[1] == text_of("Paddle") + "\n"


def test_the_other_way_round_is_the_same_relation_and_changes_nothing(run, tg, store, related):
    related("alternative", "Paddle", "Polar")
    code, out, err = run("relate", "polar.sh", "paddle.com", "--kind", "alternative")
    assert code == 0 and tg.requests == [] and len(store.relations(CHAT_ID)) == 1
    assert out == f"unchanged\talternative\tpolar.sh\tpaddle.com\nunchanged\t{link('Paddle')}\nunchanged\t{link('Polar')}\n"


def test_a_post_can_be_named_instead_of_its_address(run, tg, store, dictionary):
    tg.script += [EDITED, EDITED]
    code, out, err = run("relate", "15", link("SketchyBar"), "--kind", "complement")
    assert code == 0 and out.startswith("related\tcomplement\tgithub.com/koekeishiya/yabai\tgithub.com/FelixKratz/SketchyBar\n")
    assert lines_of(tg.requests[0], "yabai") == "\n\n🧩 Works with: SketchyBar"


def test_a_second_kind_on_a_pair_is_refused_naming_the_one_that_stands(run, tg, store, related):
    related("alternative", "Paddle", "Polar")
    code, out, err = run("relate", "polar.sh", "paddle.com", "--kind", "related")
    assert code == 1 and out == "" and tg.requests == []
    assert "already related as alternative" in err and "--change" in err and "nothing changed" in err
    assert store.relations(CHAT_ID)[0].kind == "alternative"


def test_change_makes_it_the_other_kind_on_both_posts(run, tg, store, related):
    related("alternative", "Paddle", "Polar")
    tg.script += [EDITED, EDITED]
    code, out, err = run("relate", "polar.sh", "paddle.com", "--kind", "related", "--change")
    assert code == 0 and out.startswith("changed\trelated\tpolar.sh\tpaddle.com\twas:alternative\n")
    assert [r.kind for r in store.relations(CHAT_ID)] == ["related"]
    assert lines_of(tg.requests[0], "Paddle") == "\n\n📎 Related: Polar"
    assert lines_of(tg.requests[1], "Polar") == "\n\n📎 Related: Paddle"


@pytest.mark.parametrize(
    "a, b, said",
    [
        ("paddle.com", "nowhere.example", "nowhere.example is not a kept link: no post holds it"),
        ("nowhere.example", "paddle.com", "nowhere.example is not a kept link"),
        ("paddle.com", "https://www.paddle.com/", "cannot be related to itself: paddle.com"),
        ("paddle.com", "11", "cannot be related to itself: paddle.com"),
        ("paddle.com", "not a link", "'not a link' is neither a link nor a post"),
        ("paddle.com", "999", "holds no stored link"),
        ("paddle.com", "talk.example", "only a post in General or in an ignored topic holds it"),
        ("paddle.com", "old.example", "old.example is not a kept link: it is archived"),
    ],
)
def test_an_unknown_end_or_a_link_with_itself_is_refused_saying_which(run, tg, store, dictionary, a, b, said):
    store.save_message(CHAT_ID, 40, None, {"talk.example": "talk.example"}, [], 1_000)  # in General
    store.archive_message(CHAT_ID, 41, 101, {"old.example": "old.example"}, "", 2_000, 1_000, "")
    code, out, err = run("relate", a, b, "--kind", "related")
    assert code == 1 and out == "" and said in err and tg.requests == [] and store.relations(CHAT_ID) == []


def test_nothing_is_worked_out_from_other_relations_or_from_shared_hashtags(run, tg, store, dictionary):
    tg.script += [EDITED] * 4
    assert run("relate", "rust-lang.org", "tauri.app", "--kind", "complement")[0] == 0
    assert run("relate", "tauri.app", "vite.dev", "--kind", "complement")[0] == 0
    graph = relations.Graph.load(store, CHAT_ID)
    assert graph.kind("rust-lang.org", "vite.dev") is None and len(store.relations(CHAT_ID)) == 2
    by_post = {request["message_id"]: request["text"] for request in tg.requests}  # the last edit of each
    assert by_post[17].endswith("\n\n🧩 Works with: Tauri") and by_post[19].endswith("\n\n🧩 Works with: Tauri")
    assert by_post[18].endswith("\n\n🧩 Works with: Rust · Vite")
    # mise shares #dev with all three, and FFmpeg #video with IINA: no line comes of that.
    assert {23, 20, 13}.isdisjoint(by_post)
    assert relations.names_for(store, CHAT_ID, 23, graph) == {}


def test_dry_run_checks_shows_the_lines_and_changes_nothing(run, tg, store, dictionary):
    code, out, err = run("relate", "paddle.com", "polar.sh", "--kind", "alternative", "--dry-run")
    assert code == 0 and out == "" and tg.requests == [] and store.relations(CHAT_ID) == []
    assert "would be related as alternative" in err and f"{link('Paddle')} would carry:" in err
    assert "  | ⚖️ Alternative: Polar" in err and "  | ⚖️ Alternative: Paddle" in err and "nothing changed, nothing sent" in err
    assert run("relate", "paddle.com", "nowhere.example", "--kind", "related", "--dry-run")[0] == 1  # checked all the same


def test_bad_usage_is_exit_2(run, capsys):
    for args in (["paddle.com", "--kind", "related"], ["paddle.com", "polar.sh"], ["a.com", "b.com", "--kind", "rival"], ["--batch", "x", "a.com", "b.com"]):
        with pytest.raises(SystemExit) as stop:
            manage.main("relate", args)
        assert stop.value.code == 2
    capsys.readouterr()


# --- the two sides ---------------------------------------------------------------


def test_a_post_the_owner_wrote_by_hand_keeps_the_relation_and_shows_on_the_other_end(run, tg, store, dictionary):
    store.save_message(CHAT_ID, 30, 101, {"lemonsqueezy.com": "https://lemonsqueezy.com"}, [], 1_000)  # no kept text
    tg.script += [EDITED]
    code, out, err = run("relate", "paddle.com", "lemonsqueezy.com", "--kind", "alternative")
    assert code == 0
    assert out == f"related\talternative\tpaddle.com\tlemonsqueezy.com\nwritten\t{link('Paddle')}\nnot-editable\t{LINK}/101/30\n"
    assert f"{LINK}/101/30 was not sent by the bot, so it cannot be edited" in err and "shows on the other end" in err
    assert [request["message_id"] for request in tg.requests] == [11]  # nothing is tried on the other
    assert lines_of(tg.requests[0], "Paddle") == "\n\n⚖️ Alternative: lemonsqueezy.com"
    assert shown(tg.requests[0])[-1] == ("text_link", "lemonsqueezy.com", f"{LINK}/101/30")
    assert len(store.relations(CHAT_ID)) == 1


def test_telegram_refusing_one_side_is_said_and_put_right_later(run, tg, store, dictionary):
    tg.script += [refused("message can't be edited"), EDITED]
    code, out, err = run("relate", "paddle.com", "polar.sh", "--kind", "alternative")
    assert code == 9
    assert out == f"related\talternative\tpaddle.com\tpolar.sh\nrefused\t{link('Paddle')}\nwritten\t{link('Polar')}\n"
    assert f"{link('Paddle')}: Telegram refused the edit: Bad Request: message can't be edited" in err and "relations-write" in err
    assert len(store.relations(CHAT_ID)) == 1  # the database is what counts
    assert store.relation_lines(CHAT_ID, 11) is None and store.relation_lines(CHAT_ID, 12)
    # The command that writes the lines anew does the one post that is behind, and only that one.
    tg.script += [EDITED]
    code, out, err = run("relations-write", "--all")
    assert code == 0 and out == f"written\t{link('Paddle')}\nunchanged\t{link('Polar')}\n"
    assert [request["message_id"] for request in tg.requests] == [11, 12, 11]


def test_a_dropped_connection_stops_and_the_same_command_finishes(run, tg, store, dictionary):
    tg.script += [EDITED, URLError("reset")]
    code, out, err = run("relate", "paddle.com", "polar.sh", "--kind", "alternative")
    assert code == 5 and out == f"related\talternative\tpaddle.com\tpolar.sh\nwritten\t{link('Paddle')}\n"
    assert "may or may not have been edited" in err and "Run the same command again" in err
    tg.script += [refused("message is not modified")]  # it did arrive
    code, out, err = run("relate", "paddle.com", "polar.sh", "--kind", "alternative")
    assert code == 0 and out == f"unchanged\talternative\tpaddle.com\tpolar.sh\nunchanged\t{link('Paddle')}\nwritten\t{link('Polar')}\n"
    assert [request["message_id"] for request in tg.requests] == [11, 12, 12]


def test_a_failure_writing_the_database_leaves_both_posts_untouched(run, tg, store, dictionary, monkeypatch):
    monkeypatch.setattr(Store, "set_relations", lambda *a, **k: (_ for _ in ()).throw(sqlite3.OperationalError("locked")))
    code, out, err = run("relate", "paddle.com", "polar.sh", "--kind", "alternative")
    assert code == 1 and out == "" and tg.requests == [] and "database problem" in err


# --- unrelate, the list ----------------------------------------------------------


def test_unrelate_takes_the_line_off_both_posts_which_read_as_before_to_the_letter(run, tg, store, related):
    related("alternative", "Paddle", "Polar")
    tg.script += [EDITED, EDITED]
    code, out, err = run("unrelate", "polar.sh", "paddle.com")
    assert code == 0 and out == f"unrelated\talternative\tpolar.sh\tpaddle.com\ncleared\t{link('Paddle')}\ncleared\t{link('Polar')}\n"
    assert store.relations(CHAT_ID) == [] and store.relation_line_posts(CHAT_ID) == []
    for request, name in zip(tg.requests, ("Paddle", "Polar")):
        assert request["text"] == text_of(name) and request["entities"] == post.bold_entities(text_of(name))


def test_unrelate_keeps_the_other_names_of_a_line(run, tg, store, related):
    related("complement", "Rust", "Tauri")
    related("complement", "Tauri", "Vite")
    tg.script += [EDITED, EDITED]
    assert run("unrelate", "rust-lang.org", "tauri.app")[0] == 0
    assert tg.requests[0]["text"] == text_of("Rust") and lines_of(tg.requests[1], "Tauri") == "\n\n🧩 Works with: Vite"


def test_unrelate_of_links_that_are_not_related_says_so(run, tg, store, dictionary):
    code, out, err = run("unrelate", "paddle.com", "polar.sh")
    assert code == 0 and out == "not-related\t-\tpaddle.com\tpolar.sh\n" and tg.requests == []
    code, out, err = run("unrelate", "paddle.com", "polar.sh", "--dry-run")
    assert code == 0 and tg.requests == []


def test_unrelate_dry_run_changes_nothing(run, tg, store, related):
    related("alternative", "Paddle", "Polar")
    code, out, err = run("unrelate", "paddle.com", "polar.sh", "--dry-run")
    assert code == 0 and out == "" and tg.requests == [] and len(store.relations(CHAT_ID)) == 1
    assert "would lose its lines of relations" in err


def test_relations_lists_every_pair_for_a_program_to_read(run, tg, store, related, monkeypatch):
    for kind, a, b in PAIRS:
        related(kind, a, b)
    monkeypatch.delenv("BOT_TOKEN")  # it only reads
    code, out, err = run("relations")
    rows = [line.split("\t") for line in out.splitlines()]
    assert code == 0 and len(rows) == 7 and tg.requests == []
    assert rows[0] == ["alternative", "iina.io", "videolan.org/vlc", link("IINA"), link("VLC"), "shown"]
    assert [row[0] for row in rows] == ["alternative"] * 2 + ["complement"] * 3 + ["related"] * 2
    code, out, err = run("relations", "tauri.app")
    assert [line.split("\t")[1:3] for line in out.splitlines()] == [
        ["rust-lang.org", "tauri.app"], ["tauri.app", "vite.dev"],
    ]
    assert run("relations", "18")[1] == out  # the post instead of its address
    code, out, err = run("relations", "brew.sh", "paddle.com")
    assert len(out.splitlines()) == 2
    assert run("relations", "nothing.example")[1:] == ("", "relations: database " + err.split("database ", 1)[1].split("\n")[0] + "\nrelations: no relation for nothing.example\n")


# --- many pairs at once -----------------------------------------------------------


def batch_file(tmp_path, pairs, **extra):
    path = tmp_path / "pairs.jsonl"
    path.write_text("\n".join(json.dumps({"kind": kind, "a": KEYS[a], "b": KEYS[b], **extra}) for kind, a, b in pairs), encoding="utf-8")
    return str(path)


def test_a_file_of_pairs_is_recorded_and_each_post_is_edited_once(run, tg, store, dictionary, tmp_path):
    tg.script += [EDITED] * 13
    code, out, err = run("relate", "--batch", batch_file(tmp_path, PAIRS))
    assert code == 0 and len(store.relations(CHAT_ID)) == 7
    rows = out.splitlines()
    assert rows[:7] == [f"related\t{kind}\t{KEYS[a]}\t{KEYS[b]}" for kind, a, b in PAIRS]
    assert rows[7:] == [f"written\t{link(name)}" for name in POSTS]  # oldest first
    # Tauri is in two pairs and is still edited once, with both names.
    assert [request["message_id"] for request in tg.requests] == list(range(11, 24))
    assert lines_of(tg.requests[7], "Tauri") == "\n\n🧩 Works with: Rust · Vite"
    assert lines_of(tg.requests[2], "IINA") == "\n\n⚖️ Alternative: VLC"
    assert lines_of(tg.requests[10], "HandBrake") == "\n\n📎 Related: FFmpeg"
    # Paced to what Telegram allows a bot in one group: a pause between two edits.
    assert tg.sleeps == [post.BATCH_PAUSE] * 12
    assert "7 relation(s) recorded, 0 already there; 13 post(s) to look at" in err


def test_a_json_array_and_posts_named_by_id_work_too(run, tg, store, dictionary, tmp_path):
    path = tmp_path / "pairs.json"
    path.write_text(json.dumps([{"a": 11, "b": link("Polar"), "kind": "alternative"}]), encoding="utf-8")
    tg.script += [EDITED, EDITED]
    assert run("relate", "--batch", str(path))[0] == 0
    assert rows(store) == [("paddle.com", "polar.sh", "alternative")]


def test_one_bad_pair_refuses_the_whole_file_and_is_named(run, tg, store, dictionary, tmp_path):
    path = batch_file(tmp_path, PAIRS)
    Path(path).write_text(
        Path(path).read_text(encoding="utf-8") + "\n" + json.dumps({"a": "brew.sh", "b": "nowhere.example", "kind": "related"}),
        encoding="utf-8",
    )
    code, out, err = run("relate", "--batch", path)
    assert code == 1 and out == "" and tg.requests == [] and store.relations(CHAT_ID) == []
    assert "item 8: error: nowhere.example is not a kept link" in err
    assert "1 of 8 pair(s) failed the checks (item 8); nothing changed" in err


def test_every_bad_pair_is_listed_before_anything_is_written(run, tg, store, related, tmp_path):
    related("alternative", "Paddle", "Polar")
    pairs = [("related", "Paddle", "Polar"), ("related", "IINA", "VLC"), ("alternative", "VLC", "IINA"), ("related", "Rust", "Rust")]
    code, out, err = run("relate", "--batch", batch_file(tmp_path, pairs))
    assert code == 1 and out == "" and tg.requests == [] and len(store.relations(CHAT_ID)) == 1
    assert "item 1: error: paddle.com and polar.sh are already related as alternative" in err
    assert "item 3: error: videolan.org/vlc and iina.io are also the pair of item 2" in err
    assert "item 4: error: a link cannot be related to itself: rust-lang.org" in err
    assert "3 of 4 pair(s) failed the checks (item 1, 3, 4); nothing changed" in err


@pytest.mark.parametrize(
    "content, said",
    [
        ("", "holds no pairs"),
        ("{not json", "not valid JSON"),
        ('{"a": "a.com", "b": "b.com"}', '"kind" must be one of alternative, complement, related'),
        ('{"a": "a.com", "kind": "related"}', 'needs "b"'),
        ('{"a": "a.com", "b": "b.com", "kind": "related", "type": 1}', "unknown key(s) type"),
        ('{"a": "a.com", "b": "b.com", "kind": "related", "change": "yes"}', '"change" must be true or false'),
        ("[3]", "is not a JSON object"),
    ],
)
def test_a_file_that_is_not_pairs_is_refused(run, tg, store, dictionary, tmp_path, content, said):
    path = tmp_path / "pairs.jsonl"
    path.write_text(content, encoding="utf-8")
    code, out, err = run("relate", "--batch", str(path))
    assert code == 1 and out == "" and said in err and tg.requests == []


def test_a_pair_in_the_file_can_say_that_it_is_to_be_changed(run, tg, store, related, tmp_path):
    related("alternative", "Paddle", "Polar")
    tg.script += [EDITED, EDITED]
    code, out, err = run("relate", "--batch", batch_file(tmp_path, [("complement", "Paddle", "Polar")], change=True))
    assert code == 0 and out.startswith("changed\tcomplement\tpaddle.com\tpolar.sh\twas:alternative\n")


def test_a_file_run_again_does_nothing_twice(run, tg, store, dictionary, tmp_path):
    path = batch_file(tmp_path, PAIRS)
    tg.script += [EDITED] * 13
    assert run("relate", "--batch", path)[0] == 0
    del tg.requests[:], tg.sleeps[:]
    code, out, err = run("relate", "--batch", path)
    assert code == 0 and tg.requests == [] and tg.sleeps == []
    assert out.splitlines()[:7] == [f"unchanged\t{kind}\t{KEYS[a]}\t{KEYS[b]}" for kind, a, b in PAIRS]
    assert out.splitlines()[7:] == [f"unchanged\t{link(name)}" for name in POSTS]


def test_a_file_broken_off_half_way_is_finished_by_running_it_again(run, tg, store, dictionary, tmp_path):
    path = batch_file(tmp_path, PAIRS)
    tg.script += [EDITED] * 5 + [URLError("reset")]
    code, out, err = run("relate", "--batch", path)
    assert code == 5 and len(store.relations(CHAT_ID)) == 7  # the relations are all there
    assert "8 post(s) were not looked at" in err
    del tg.requests[:]
    tg.script += [EDITED] * 8
    code, out, err = run("relate", "--batch", path)
    assert code == 0 and [request["message_id"] for request in tg.requests] == list(range(16, 24))  # only the rest
    assert sorted(store.relation_line_posts(CHAT_ID)) == list(range(11, 24))


def test_a_rate_limit_is_waited_out(run, tg, store, dictionary):
    flood = (429, {"ok": False, "error_code": 429, "description": "Too Many Requests", "parameters": {"retry_after": 7}})
    tg.script += [flood, EDITED, EDITED]
    assert run("relate", "paddle.com", "polar.sh", "--kind", "alternative")[0] == 0
    assert tg.sleeps == [8, post.BATCH_PAUSE]


# --- writing the lines anew --------------------------------------------------------


def test_relations_write_names_posts_or_takes_all(run, tg, store, related):
    related("alternative", "Paddle", "Polar")
    related("related", "FFmpeg", "HandBrake")
    code, out, err = run("relations-write", "11", "13")
    assert code == 0 and out == f"unchanged\t{link('Paddle')}\nnone\t{link('IINA')}\n" and tg.requests == []
    store.save_relation_lines(CHAT_ID, 20, None)  # as after an edit that failed on the way
    tg.script += [EDITED]
    code, out, err = run("relations-write", "--all")
    assert code == 0 and [request["message_id"] for request in tg.requests] == [20]
    assert out == f"unchanged\t{link('Paddle')}\nunchanged\t{link('Polar')}\nwritten\t{link('FFmpeg')}\nunchanged\t{link('HandBrake')}\n"
    assert "4 post(s) keep a related link or carry lines" in err


def test_relations_write_force_edits_a_post_the_database_believes_right(run, tg, store, related):
    related("alternative", "Paddle", "Polar")
    tg.script += [EDITED]
    code, out, err = run("relations-write", "11", "--force")
    assert code == 0 and out == f"written\t{link('Paddle')}\n"
    assert lines_of(tg.requests[0], "Paddle") == "\n\n⚖️ Alternative: Polar"
    # A post with no relation is never touched, forced or not.
    assert run("relations-write", "13", "--force")[1] == f"none\t{link('IINA')}\n" and len(tg.requests) == 1


def test_relations_write_dry_run_and_bad_usage(run, tg, store, related, capsys):
    related("alternative", "Paddle", "Polar")
    store.save_relation_lines(CHAT_ID, 11, None)
    code, out, err = run("relations-write", "--all", "--dry-run")
    assert code == 0 and out == "" and tg.requests == []
    assert f"{link('Paddle')} would carry:" in err and f"{link('Polar')} would stay as it is" in err
    for args in ([], ["11", "--all"]):
        with pytest.raises(SystemExit) as stop:
            manage.main("relations-write", args)
        assert stop.value.code == 2
    capsys.readouterr()


def test_a_new_look_is_written_on_every_post_by_one_command(run, tg, store, related, monkeypatch):
    related("alternative", "Paddle", "Polar")
    monkeypatch.setattr(relmark, "LOOK", relmark.LOOKS["words"])
    tg.script += [EDITED, EDITED]
    code, out, err = run("relations-write", "--all")
    assert code == 0 and out == f"written\t{link('Paddle')}\nwritten\t{link('Polar')}\n"
    assert lines_of(tg.requests[0], "Paddle") == "\n\nInstead: Polar"
    assert ("italic", "Instead", None) in shown(tg.requests[0])


# --- a post near Telegram's limit ---------------------------------------------------


def test_a_post_near_the_limit_keeps_every_word_and_says_what_was_left_out(run, tg, store, posted, dictionary):
    long = "Big — 5/5\nhttps://big.example\n\n" + "x" * 4009 + "\n\nNote: long"
    posted(50, long)
    assert 4096 - post.utf16_len(long) - 2 == 42  # the room under the post
    store.set_relations(CHAT_ID, [("big.example", KEYS[name], "alternative") for name in ("Paddle", "Polar", "SketchyBar", "yabai")], 1_000)
    tg.script += [EDITED] * 5
    code, out, err = run("relations-write", "--all")
    assert code == 0 and f"warning: {LINK}/101/50 is too near Telegram's limit: 3 name(s) are left out of its lines" in err
    sent = next(request for request in tg.requests if request["message_id"] == 50)
    assert sent["text"] == long + "\n\n⚖️ Alternatives: Paddle · and 3 more"  # not a letter of the post is gone
    assert post.utf16_len(sent["text"]) <= 4096 and ("bold", "Note: long", None) in shown(sent)
    # The other ends show the relation in full, and the database holds all four.
    assert lines_of(tg.requests[1], "Polar") == "\n\n⚖️ Alternative: Big" and len(store.relations(CHAT_ID)) == 4
    assert f"written\t{LINK}/101/50\n" in out


def test_a_post_with_no_room_at_all_gets_no_line_and_is_not_touched(run, tg, store, posted, dictionary):
    full = "Full — 5/5\nhttps://full.example\n\n" + "x" * (4096 - len("Full — 5/5\nhttps://full.example\n\n"))
    posted(51, full)
    tg.script += [EDITED]
    code, out, err = run("relate", "full.example", "paddle.com", "--kind", "related")
    assert code == 0 and [request["message_id"] for request in tg.requests] == [11]
    assert "1 name(s) are left out" in err and lines_of(tg.requests[0], "Paddle") == "\n\n📎 Related: Full"


# --- what else the commands do -------------------------------------------------------


def test_moving_a_post_carries_its_lines_and_corrects_the_lines_that_point_at_it(run, tg, store, related):
    related("alternative", "Paddle", "Polar")
    copy = lined("Paddle", "Polar")  # what Telegram returns: the post, its line, and the entities it found
    copy.update(message_id=60, message_thread_id=102)
    tg.script += [CHAT, ok(copy), DONE, EDITED]
    code, out, err = run("move", "11", "--tier", "2")
    assert code == 0 and out == f"moved\t{link('Paddle')}\t{LINK}/102/60\tdeleted\n"
    assert methods(tg) == ["getChat", "sendMessage", "deleteMessage", "editMessageText"]
    assert lines_of(tg.requests[1], "Paddle") == "\n\n⚖️ Alternative: Polar"  # the copy has its line
    assert store.post(CHAT_ID, 60).text == text_of("Paddle") and store.relation_lines(CHAT_ID, 60)
    # The line is not taken for a link of the copy.
    assert store.message_links(CHAT_ID, 60) == ["paddle.com"] and store.message_hashtags(CHAT_ID, 60) == ["#payments"]
    # Polar pointed at message 11, which is gone: it now points at the copy.
    fixed = tg.requests[3]
    assert fixed["message_id"] == 12 and shown(fixed)[-1] == ("text_link", "Paddle", f"{LINK}/102/60")
    assert rows(store) == [("paddle.com", "polar.sh", "alternative")]  # kept, by address
    assert store.relation_lines(CHAT_ID, 11) is None


def test_editing_a_post_keeps_its_lines_and_renames_it_on_the_other_end(run, tg, store, related):
    related("alternative", "Paddle", "Polar")
    new = text_of("Paddle").replace("Paddle — 4/5", "Paddle Billing — 5/5")
    tg.script += [EDITED, EDITED]
    code, out, err = run("edit", "11", text=new)
    assert code == 0 and out == f"{link('Paddle')}\n"
    assert tg.requests[0]["text"] == new + "\n\n⚖️ Alternative: Polar" and "its 1 line(s) go under the new text" in err
    assert store.post(CHAT_ID, 11).text == new  # the kept text is the text without the lines
    renamed = tg.requests[1]
    assert renamed["message_id"] == 12 and lines_of(renamed, "Polar") == "\n\n⚖️ Alternative: Paddle Billing"


def test_replacing_a_links_address_keeps_its_relations(run, tg, store, related):
    related("alternative", "Paddle", "Polar")
    new = text_of("Paddle").replace("https://paddle.com", "https://paddle.dev")
    tg.script += [EDITED]
    code, out, err = run("edit", "11", text=new)
    assert code == 0 and "1 relation(s) of paddle.com now belong to paddle.dev" in err
    assert [(r.a, r.b, r.kind) for r in store.relations(CHAT_ID)] == [("paddle.dev", "polar.sh", "alternative")]
    assert tg.requests[0]["text"] == new + "\n\n⚖️ Alternative: Polar"
    assert len(tg.requests) == 1  # Polar's line names the same post under the same title: untouched
    assert run("relations", "paddle.dev")[1].split("\t")[-1] == "shown\n"


def test_an_edit_that_drops_a_related_link_among_others_says_so_and_keeps_the_relation(run, tg, store, posted, dictionary):
    posted(52, "Two — 4/5\nhttps://one.example\nhttps://two.example\n\nwords")
    store.set_relations(CHAT_ID, [("one.example", "paddle.com", "related")], 1_000)
    tg.script += [EDITED]
    code, out, err = run("edit", "52", text="Two — 4/5\nhttps://three.example\nhttps://four.example\n\nwords")
    assert code == 0 and "one.example has 1 relation(s) and is in no post now; they are kept" in err
    assert rows(store) == [("one.example", "paddle.com", "related")]


def test_a_deleted_link_stops_showing_and_returns_when_it_is_posted_again(run, tg, store, related, tmp_path):
    related("alternative", "Paddle", "Polar")
    tg.script += [CHAT, DONE, EDITED]
    code, out, err = run("delete", "12")
    assert code == 0 and out == f"deleted\t{link('Polar')}\n"
    assert methods(tg) == ["getChat", "deleteMessage", "editMessageText"]
    assert tg.requests[2]["message_id"] == 11 and tg.requests[2]["text"] == text_of("Paddle")  # to the letter
    assert len(store.relations(CHAT_ID)) == 1 and run("relations")[1].endswith("\t-\thidden\n")
    # Posted again, under a new number: the relation is back on both ends.
    path = tmp_path / "polar.txt"
    path.write_text(text_of("Polar"), encoding="utf-8")
    again = tg_message(70, text_of("Polar"), topic=101, entities=[("url", "https://polar.sh"), ("hashtag", "#payments")])
    tg.script += [ok(again), EDITED, EDITED]
    del tg.requests[:], tg.urls[:]
    assert post.main(["--tier", "1", "--text-file", str(path)]) == 0
    assert methods(tg) == ["sendMessage", "editMessageText", "editMessageText"]
    assert tg.requests[1]["message_id"] == 70 and tg.requests[1]["text"].endswith("\n\n⚖️ Alternative: Paddle")
    assert tg.requests[2]["message_id"] == 11 and shown(tg.requests[2])[-1] == ("text_link", "Polar", f"{LINK}/101/70")


def test_an_archived_link_stops_showing_on_the_other_end(run, tg, store, related):
    related("related", "FFmpeg", "HandBrake")
    tg.script += [CHAT, EDITED, DONE]
    code, out, err = run("archive", "21", "--reason", "gone")
    assert code == 0 and out == f"archived\t{link('HandBrake')}\n"
    edit = next(request for url, request in zip(tg.urls, tg.requests) if url.endswith("editMessageText"))
    assert edit["message_id"] == 20 and edit["text"] == text_of("FFmpeg")
    assert len(store.relations(CHAT_ID)) == 1  # kept for the day it comes back


def test_check_finding_a_post_gone_takes_it_off_the_other_end(run, tg, store, related):
    related("related", "Homebrew", "mise")
    tg.script += [CHAT, refused("message to react not found"), EDITED]
    code, out, err = run("check", "23")
    assert code == 0 and out == f"gone\t{link('mise')}\n"
    assert tg.requests[2]["message_id"] == 22 and tg.requests[2]["text"] == text_of("Homebrew")


def test_a_dead_link_stays_shown_with_its_mark(run, tg, store, related, monkeypatch):
    monkeypatch.setattr(deadmark, "today", lambda: date(2026, 12, 30))
    related("related", "FFmpeg", "HandBrake")
    tg.script += [EDITED, EDITED]
    code, out, err = run("dead", "21", "--since", "2026-12-27")
    assert code == 0 and out == f"marked\t{link('HandBrake')}\t2026-12-27\tedited\n"
    marked, other = tg.requests
    # The dead post keeps its line under its marked text.
    assert marked["message_id"] == 21 and "Dead link since 27 December 2026." in marked["text"]
    assert marked["text"].endswith("\n\n📎 Related: FFmpeg") and ("text_link", "FFmpeg", link("FFmpeg")) in shown(marked)
    # The other end still names it, struck through.
    assert other["message_id"] == 20 and lines_of(other, "FFmpeg") == "\n\n📎 Related: HandBrake"
    assert shown(other)[-2:] == [("strikethrough", "HandBrake", None), ("text_link", "HandBrake", link("HandBrake"))]
    assert store.dead(CHAT_ID, 21) == Dead("2026-12-27")
    # Alive again: both go back.
    tg.script += [EDITED, EDITED]
    assert run("alive", "21")[0] == 0
    assert tg.requests[2]["text"] == text_of("HandBrake") + "\n\n📎 Related: FFmpeg"
    assert shown(tg.requests[3])[-1] == ("text_link", "HandBrake", link("HandBrake")) and len(shown(tg.requests[3])) == 2


def test_a_command_that_cannot_rewrite_another_post_says_so_and_still_does_its_own_work(run, tg, store, related):
    related("alternative", "Paddle", "Polar")
    tg.script += [CHAT, DONE, refused("message can't be edited")]
    code, out, err = run("delete", "12")
    assert code == 0 and out == f"deleted\t{link('Polar')}\n"
    assert f"warning: the lines of relations of {link('Paddle')} were not rewritten" in err
    assert "links-watcher relations-write 11" in err and store.relation_lines(CHAT_ID, 11)  # still known to be behind


def test_show_says_that_a_post_carries_lines(run, tg, store, related):
    related("alternative", "Paddle", "Polar")
    code, out, err = run("show", "11")
    assert out == text_of("Paddle") + "\n" and "carries lines of relations" in err


def test_commands_touch_nothing_else_when_there_are_no_relations(run, tg, store, dictionary):
    tg.script += [CHAT, DONE]
    assert run("delete", "12")[0] == 0 and methods(tg) == ["getChat", "deleteMessage"]


# --- the bot never takes its lines for links somebody posted ------------------------


def lined(name, other):
    """A message as Telegram holds it: the post, its line, and every entity Telegram adds."""
    body = text_of(name) + f"\n\n⚖️ Alternative: {other}"
    address = POSTS[name][2]
    message = tg_message(mid(name), body, topic=POSTS[name][1], entities=[("url", address), ("hashtag", POSTS[name][4])])
    message["entities"].append({"type": "text_link", "offset": post.utf16_len(body) - len(other), "length": len(other), "url": link(other)})
    return message


def test_a_message_read_back_from_telegram_has_the_posts_links_only():
    message = lined("Paddle", "Polar")
    assert post.extract_from_message(message) == (["https://paddle.com"], ["#payments"])
    # Even if Telegram took a name that looks like a domain for a link, or found a hashtag in one.
    body = message["text"] + " · Example.io · #nine"
    extra = [
        {"type": "url", "offset": post.utf16_len(body) - 20, "length": 10},
        {"type": "hashtag", "offset": post.utf16_len(body) - 5, "length": 5},
    ]
    assert post.extract_from_message({"text": body, "entities": message["entities"] + extra}) == (["https://paddle.com"], ["#payments"])


def test_an_edit_that_adds_lines_records_no_new_link(run, tg, store, related):
    related("alternative", "Paddle", "Polar")
    new = text_of("Paddle").replace("Merchant of record", "The merchant of record")
    answer = lined("Paddle", "Polar")
    answer["text"] = new + "\n\n⚖️ Alternative: Polar"
    answer["entities"] = [
        {"type": "url", "offset": answer["text"].index("https://paddle.com"), "length": len("https://paddle.com")},
        {"type": "hashtag", "offset": answer["text"].index("#payments"), "length": 9},
        {"type": "bold", "offset": answer["text"].index("Note:"), "length": 25},
        {"type": "text_link", "offset": post.utf16_len(answer["text"]) - 5, "length": 5, "url": link("Polar")},
    ]
    tg.script += [ok(answer)]
    code, out, err = run("edit", "11", text=new)
    assert code == 0 and "warning" not in err
    assert store.message_links(CHAT_ID, 11) == ["paddle.com"] and store.message_hashtags(CHAT_ID, 11) == ["#payments"]
    assert store.post(CHAT_ID, 11).text == new
    assert store.link_candidates(CHAT_ID, "t.me/c/1234567890/101/12", 10**9) == []


def test_the_live_bot_reads_a_copy_of_such_a_post_without_its_lines():
    message = make_message(
        900,
        ["Paddle — 4/5\n", ("url", "https://paddle.com"), "\n\nwords ", ("hashtag", "#payments"), "\n\n⚖️ Alternative: ",
         ("text_link", "Polar", f"{LINK}/101/12"), " · ", ("text_link", "Example.io", f"{LINK}/101/13")],
    )
    assert extract(message) == (["https://paddle.com"], ["#payments"])
    # A link to a message that somebody writes in a sentence is still a link they posted.
    typed = make_message(901, ["see ", ("text_link", "this", f"{LINK}/101/12")])
    assert extract(typed) == ([f"{LINK}/101/12"], [])


def test_a_chat_export_is_read_without_the_lines():
    data = {
        "id": 1234567890, "type": "private_supergroup",
        "messages": [{
            "id": 11, "type": "message", "date_unixtime": "1700000000",
            "text_entities": [
                {"type": "plain", "text": "Paddle — 4/5\n"}, {"type": "link", "text": "https://paddle.com"},
                {"type": "plain", "text": "\n\nwords\n"}, {"type": "hashtag", "text": "#payments"},
                {"type": "plain", "text": "\n\n⚖️ Alternative: "},
                {"type": "text_link", "text": "Polar", "href": f"{LINK}/101/12"},
                {"type": "plain", "text": "\n📎 Related: "},
                {"type": "text_link", "text": "Example.io", "href": f"{LINK}/101/13"},
            ],
        }],
    }
    fresh = Store(":memory:")
    import_export(fresh, data)
    assert fresh.message_links(CHAT_ID, 11) == ["paddle.com"] and fresh.message_hashtags(CHAT_ID, 11) == ["#payments"]


# --- the check that only reads -------------------------------------------------------


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def test_the_parts_of_a_post():
    assert relcheck.parts(text_of("Paddle")) == {
        "title": "Paddle", "score": "4/5", "addresses": ["https://paddle.com"],
        "description": "Merchant of record for software.", "note": ["Note: checked in December"], "tags": ["#payments"],
    }
    assert relcheck.parts("Just a title")["description"] == ""


def test_the_check_reads_every_kept_post_and_changes_nothing(run, tg, store, dictionary, db_path, monkeypatch):
    store.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    before = digest(db_path)
    monkeypatch.delenv("BOT_TOKEN")  # it needs none
    code, out, err = run("relations-check")
    rows = [line.split("\t") for line in out.splitlines()]
    assert code == 0 and tg.requests == [] and len(rows) == 13
    assert rows[0] == ["ok", link("Paddle"), "tier=1", "lines=3"] and all(row[0] == "ok" for row in rows)
    assert "13 kept post(s) read with lines of relations added: 0 failed" in err
    assert "opened read-only" in err and "nothing was sent and nothing was written" in err
    assert digest(db_path) == before


def test_the_check_runs_on_a_database_of_the_version_before_and_adds_no_table(run, tg, store, dictionary, db_path, tmp_path):
    store.db.executescript("DROP TABLE relations; DROP TABLE relation_lines;")
    store.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    copy = tmp_path / "copy.db"
    copy.write_bytes(Path(db_path).read_bytes())
    copy.chmod(0o444)
    before = digest(copy)
    code, out, err = run("relations-check", "--db", str(copy))
    assert code == 0 and out.count("ok\t") == 13 and digest(copy) == before
    tables = {row[0] for row in sqlite3.connect(copy).execute("SELECT name FROM sqlite_master")}
    assert "relations" not in tables and "relation_lines" not in tables


def test_the_connection_of_the_check_cannot_write(db_path):
    reader = Store(db_path, read_only=True)
    with pytest.raises(sqlite3.OperationalError):
        reader.save_text(CHAT_ID, 1, 101, "x", 1)
    with pytest.raises(sqlite3.OperationalError):
        reader.db.execute("CREATE TABLE x (y)")
    reader.close()


def test_the_check_covers_the_awkward_posts(run, tg, store, posted, dictionary):
    posted(60, "Example.io — 5/5\nhttps://example.io/\n\nA title that looks like an address.\n#dev")
    posted(61, "C# and #net tips\nhttps://csharp.example\n\nA title with a hashtag in it.")
    posted(62, "Café 🚀 — 4/5\nhttps://cafe.example/#\n\nA design reference, and letters beyond ASCII.\n\nWatch out: old wording\n#dev #café")
    posted(63, "https://bare.example — 3/5\n\nThe title is the address.")
    posted(64, "Long — 5/5\nhttps://long.example\n\n" + "y" * 4030)
    posted(65, "Talk\nhttps://talk.example", topic=None)  # General: out of the dictionary
    posted(66, "A note with no link in it")
    store.save_dead(CHAT_ID, 60, "2026-12-01")
    store.set_relations(CHAT_ID, [("example.io", "paddle.com", "related")], 1_000)
    code, out, err = run("relations-check")
    rows = {line.split("\t")[1]: line.split("\t") for line in out.splitlines()}
    assert code == 0, out
    assert rows[f"{LINK}/101/64"][0] == "ok" and rows[f"{LINK}/101/64"][-1].startswith("left-out=")
    assert rows[f"{LINK}/65"] == ["skipped", f"{LINK}/65", "in General or an ignored topic: it gets no lines"]
    assert rows[f"{LINK}/101/66"][0] == "skipped" and "holds no link" in rows[f"{LINK}/101/66"][2]
    assert "18 kept post(s) read" in err and "1 too near Telegram's limit" in err and "2 skipped" in err


def test_the_check_fails_when_a_line_would_be_taken_for_a_link(run, tg, store, dictionary, monkeypatch):
    monkeypatch.setattr(relmark, "foreign", lambda text, entities: list(entities))  # as if the bot did not know its lines
    code, out, err = run("relations-check")
    assert code == 1 and out.startswith(f"FAIL\t{link('Paddle')}\ttier=1\t")
    assert "the links read from the post changed" in out and "t.me/c/1234567890/101/12 would be new" in out
    assert "13 failed" in err


def test_the_check_says_when_it_found_nothing_to_read(run, tg, store, monkeypatch):
    monkeypatch.delenv("ALLOWED_CHAT_IDS")
    code, out, err = run("relations-check")
    assert code == 0 and out == "" and "no kept post was found" in err
    assert run("relations-check", "--db", "/nowhere/x.db")[0] == 1


# --- what the live bot does on its own ------------------------------------------------


class Rewriter:
    """A responder as the bot's: it can replace the text of the bot's posts."""

    def __init__(self, refuse=()):
        self.rewrites, self.refuse = [], set(refuse)

    async def message_exists(self, chat_id, message_id):
        return True

    async def reply(self, text):
        return 9_000

    async def edit(self, chat_id, message_id, text):
        return True

    async def delete(self, chat_id, message_id):
        return True

    async def rewrite(self, chat_id, message_id, text, entities):
        self.rewrites.append((message_id, text, entities))
        return message_id not in self.refuse


def test_the_bot_takes_a_post_it_archives_or_finds_deleted_off_the_other_end(store, related):
    related("alternative", "Paddle", "Polar")
    responder = Rewriter()
    incoming = Incoming(CHAT_ID, None, 12, 101, 1_000, urls=["https://polar.sh"], forum=True)
    assert asyncio.run(archive_post(store, responder, incoming, text_of("Polar"), "gone", 2_000)) is not None
    (message_id, text, entities), = responder.rewrites
    assert message_id == 11 and text == text_of("Paddle") and entities == post.bold_entities(text_of("Paddle"))
    assert store.relation_lines(CHAT_ID, 11) is None and rows(store) == [("paddle.com", "polar.sh", "alternative")]
    # Found deleted (a scan, a listing): the same.
    related("related", "FFmpeg", "HandBrake")
    asyncio.run(Checker(store, responder, CHAT_ID, None, forum=True).forget(21))
    assert responder.rewrites[-1][:2] == (20, text_of("FFmpeg"))


def test_a_link_somebody_posts_again_shows_on_the_other_end_again(store, related):
    related("alternative", "Paddle", "Polar")
    responder = Rewriter()
    asyncio.run(Checker(store, responder, CHAT_ID, None, forum=True).forget(12))
    del responder.rewrites[:]
    again = Incoming(CHAT_ID, None, 80, 101, 2_000, urls=["polar.sh"], forum=True)  # written by hand
    asyncio.run(handle(store, responder, again))
    (message_id, text, entities), = responder.rewrites
    assert message_id == 11 and text == text_of("Paddle") + "\n\n⚖️ Alternative: polar.sh"
    assert entities[-1] == {"type": "text_link", "offset": post.utf16_len(text) - 8, "length": 8, "url": f"{LINK}/101/80"}
    # A message with nothing to do with any relation rewrites nothing.
    asyncio.run(handle(store, responder, Incoming(CHAT_ID, None, 81, 101, 2_000, urls=["other.example"], forum=True)))
    assert len(responder.rewrites) == 1


def test_a_post_the_bot_could_not_rewrite_stays_known_as_behind(store, related):
    related("alternative", "Paddle", "Polar")
    asyncio.run(Checker(store, Rewriter(refuse=[11]), CHAT_ID, None, forum=True).forget(12))
    assert store.relation_lines(CHAT_ID, 11)  # relations-write --all will see it


def test_the_bots_responder_rewrites_with_the_formatting():
    calls = []

    class FakeBot:
        async def edit_message_text(self, text, chat_id, message_id, **kwargs):
            calls.append((text, chat_id, message_id, kwargs))
            if message_id == 6:
                raise BadRequest("Message is not modified")
            if message_id == 7:
                raise BadRequest("Message can't be edited")

    entity = {"type": "text_link", "offset": 0, "length": 1, "url": f"{LINK}/101/12"}
    responder = TelegramResponder(FakeBot())
    assert asyncio.run(responder.rewrite(CHAT_ID, 5, "x", [entity])) is True
    sent = calls[0][3]["entities"][0]
    assert (sent.type, sent.offset, sent.length, sent.url) == ("text_link", 0, 1, f"{LINK}/101/12")
    assert calls[0][3]["link_preview_options"].is_disabled
    assert asyncio.run(responder.rewrite(CHAT_ID, 6, "x", [])) is True  # it already reads like this
    assert asyncio.run(responder.rewrite(CHAT_ID, 7, "x", [])) is False
