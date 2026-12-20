"""links-watcher dead / alive: a temp database and a fake HTTP layer, as in test_manage and test_move."""

import sqlite3
from datetime import date
from urllib.error import URLError

import pytest

from links_watcher import cli, deadmark, manage, post
from links_watcher.checker import Checker
from links_watcher.deadmark import mark_text
from links_watcher.store import Dead, Store, Warning
from test_manage import CHAT, DONE, TOO_OLD, methods, posted, run  # noqa: F401
from test_post import CHAT_ID, LINK, db_path, ok, refused, store, tg, tg_message  # noqa: F401

A, B = "https://example.com/a", "https://example.com/b"
TEXT = f"Tool — 4/5\n{A}\n\nA fine tool.\n\nNote: beta\n#tools"
MARKED = f"Tool — 4/5\n{A}\nDead link since 27 December 2026.\n\nA fine tool.\n\nNote: beta\n#tools"
DAY = "2026-12-27"
LINE = "Dead link since 27 December 2026."
POST_LINK = f"{LINK}/101/5"
HAND_LINK = f"{LINK}/101/9"


@pytest.fixture(autouse=True)
def calendar(monkeypatch):
    """Today is 30 December 2026 for every test."""
    monkeypatch.setattr(deadmark, "today", lambda: date(2026, 12, 30))


@pytest.fixture
def hand(store):
    """hand(message_id): a message somebody wrote by hand: the database holds only its links."""

    def _hand(message_id=9, topic=101, links=(A,)):
        keys, _tags = post.normalize_all(links, [])
        store.save_message(CHAT_ID, message_id, topic, keys, [], 1_000)

    return _hand


def shown(text, entities):
    return [(entity["type"], post.entity_text(text, entity)) for entity in entities]


def reply_message(message_id=70, topic=101, text=LINE):
    return ok(tg_message(message_id, text, topic=topic))


# --- the text -----------------------------------------------------------------


def test_a_marked_post_has_the_title_and_the_first_address_struck_and_the_line_under_the_address():
    marked = mark_text(TEXT, date(2026, 12, 27))
    assert marked.text == MARKED
    assert shown(marked.text, marked.entities) == [
        ("strikethrough", "Tool"),
        ("strikethrough", A),
        ("bold", "Dead link"),
        ("bold", "Note: beta"),
    ]


def test_the_entities_are_offsets_into_the_exact_text_sent():
    marked = mark_text(TEXT, date(2026, 12, 27))
    assert marked.entities == [
        {"type": "strikethrough", "offset": 0, "length": 4},
        {"type": "strikethrough", "offset": 11, "length": len(A)},
        {"type": "bold", "offset": 11 + len(A) + 1, "length": 9},
        {"type": "bold", "offset": MARKED.index("Note:"), "length": 10},
    ]


def test_only_the_first_address_is_struck_and_the_line_goes_under_the_last():
    text = f"Tool — 3/5\n{A}\n{B}\n\nwords"
    marked = mark_text(text, date(2026, 1, 5))
    assert marked.text == f"Tool — 3/5\n{A}\n{B}\nDead link since 5 January 2026.\n\nwords"
    assert shown(marked.text, marked.entities) == [("strikethrough", "Tool"), ("strikethrough", A), ("bold", "Dead link")]


def test_a_post_without_a_score_is_struck_on_its_first_line():
    marked = mark_text(f"Some tool\n{A}\n\nwords", date(2026, 12, 27))
    assert marked.text == f"Some tool\n{A}\n{LINE}\n\nwords"
    assert shown(marked.text, marked.entities)[:2] == [("strikethrough", "Some tool"), ("strikethrough", A)]


@pytest.mark.parametrize("score", ["4/5", "4.5/5", "8 / 10"])
def test_scores_of_other_shapes_stay_out_of_the_strike(score):
    marked = mark_text(f"Tool — {score}\n{A}", date(2026, 12, 27))
    assert shown(marked.text, marked.entities)[0] == ("strikethrough", "Tool")
    assert marked.text.startswith(f"Tool — {score}\n")


def test_a_title_that_is_the_address_is_struck_once_and_the_line_goes_under_it():
    marked = mark_text(f"{A} — 4/5\n\nwords\n#tools", date(2026, 12, 27))
    assert marked.text == f"{A} — 4/5\n{LINE}\n\nwords\n#tools"
    assert shown(marked.text, marked.entities) == [("strikethrough", A), ("bold", "Dead link")]


def test_an_address_as_title_without_a_score():
    marked = mark_text(f"{A}\n\nwords", date(2026, 12, 27))
    assert marked.text == f"{A}\n{LINE}\n\nwords"
    assert shown(marked.text, marked.entities) == [("strikethrough", A), ("bold", "Dead link")]


def test_an_address_as_title_followed_by_a_real_address_strikes_both():
    marked = mark_text(f"{A} — 2/5\n{B}\n\nwords", date(2026, 12, 27))
    assert marked.text == f"{A} — 2/5\n{B}\n{LINE}\n\nwords"
    assert shown(marked.text, marked.entities) == [("strikethrough", A), ("strikethrough", B), ("bold", "Dead link")]


@pytest.mark.parametrize(
    "title, address", [("Example.io", "https://example.io/"), ("Example.com", "https://www.example.com/")]
)
def test_a_title_that_looks_like_an_address_over_the_real_one_strikes_both(title, address):
    marked = mark_text(f"{title} — 5/5\n{address}\n\nwords", date(2026, 12, 27))
    assert marked.text == f"{title} — 5/5\n{address}\n{LINE}\n\nwords"
    assert shown(marked.text, marked.entities) == [
        ("strikethrough", title), ("strikethrough", address), ("bold", "Dead link"),
    ]
    assert deadmark.first_address(f"{title} — 5/5\n{address}\n\nwords") == address


def test_a_title_that_looks_like_an_address_with_nothing_under_it_is_struck_alone():
    marked = mark_text("Example.io — 5/5\n\nwords", date(2026, 12, 27))
    assert shown(marked.text, marked.entities) == [("strikethrough", "Example.io"), ("bold", "Dead link")]
    assert deadmark.first_address("Example.io — 5/5\n\nwords") == "Example.io"


def test_offsets_count_utf16_units():
    marked = mark_text(f"Café 🚀 — 4/5\n{A}\n\nNote: 🎉", date(2026, 12, 27))
    assert shown(marked.text, marked.entities) == [
        ("strikethrough", "Café 🚀"),
        ("strikethrough", A),
        ("bold", "Dead link"),
        ("bold", "Note: 🎉"),
    ]


def test_the_line_has_neither_a_link_nor_a_hashtag():
    assert post.extract_from_text(deadmark.dead_line(date(2026, 12, 27))) == ([], [])
    assert deadmark.WORKS_AGAIN_TEXT and post.extract_from_text(deadmark.WORKS_AGAIN_TEXT) == ([], [])


def test_the_day_is_written_in_english_whatever_the_locale():
    assert deadmark.day_text(date(2026, 5, 3)) == "3 May 2026"


def test_a_post_that_would_pass_the_limit_with_the_line_is_refused():
    fits = "x" * (4096 - len(f"T\n{A}\n\n") - len(LINE) - 1)
    text = f"T\n{A}\n\n{fits}"
    assert post.utf16_len(text) == 4096 - len(LINE) - 1
    assert mark_text(text, date(2026, 12, 27)).text.endswith(fits)  # exactly 4096 with the line
    with pytest.raises(post.PostError, match="4097 characters"):
        mark_text(text + "x", date(2026, 12, 27))


# --- marking a post the bot sent ------------------------------------------------


def test_dead_edits_the_post_and_records_the_mark_beside_the_unchanged_text(run, tg, store, posted):
    posted(5, TEXT)
    tg.script += [ok(tg_message(5, MARKED))]
    code, out, err = run("dead", "5", "--since", DAY)
    assert code == 0 and out == f"marked\t{POST_LINK}\t{DAY}\tedited\n"
    assert methods(tg) == ["editMessageText"]
    sent = tg.requests[0]
    assert sent["chat_id"] == CHAT_ID and sent["message_id"] == 5 and sent["text"] == MARKED
    assert sent["link_preview_options"] == {"is_disabled": True} and "parse_mode" not in sent
    assert shown(sent["text"], sent["entities"]) == [
        ("strikethrough", "Tool"), ("strikethrough", A), ("bold", "Dead link"), ("bold", "Note: beta"),
    ]
    assert store.dead(CHAT_ID, 5) == Dead(DAY)
    # Everything else keeps working on the unmarked text.
    assert store.post(CHAT_ID, 5).text == TEXT
    assert store.message_links(CHAT_ID, 5) == ["example.com/a"] and store.message_hashtags(CHAT_ID, 5) == ["#tools"]
    assert run("show", "5")[1] == TEXT + "\n"


def test_dead_takes_a_link_to_the_message_as_well(run, tg, store, posted):
    posted(5, TEXT)
    tg.script += [ok(tg_message(5, MARKED))]
    assert run("dead", POST_LINK, "--since", DAY)[0] == 0 and store.dead(CHAT_ID, 5) == Dead(DAY)


def test_marking_again_with_the_same_day_changes_nothing_and_says_so(run, tg, store, posted):
    posted(5, TEXT)
    store.save_dead(CHAT_ID, 5, DAY)
    code, out, err = run("dead", "5", "--since", DAY)
    assert code == 0 and out == f"unchanged\t{POST_LINK}\t{DAY}\n" and tg.requests == []
    assert "already marked dead since 27 December 2026; nothing changed" in err


def test_marking_with_another_day_updates_the_line(run, tg, store, posted):
    posted(5, TEXT)
    store.save_dead(CHAT_ID, 5, DAY)
    tg.script += [ok(tg_message(5, "x"))]
    code, out, err = run("dead", "5", "--since", "2026-12-02")
    assert code == 0 and out == f"updated\t{POST_LINK}\t2026-12-02\tedited\n"
    assert "Dead link since 2 December 2026." in tg.requests[0]["text"] and tg.requests[0]["text"].count("Dead link") == 1
    assert store.dead(CHAT_ID, 5) == Dead("2026-12-02") and store.post(CHAT_ID, 5).text == TEXT


@pytest.mark.parametrize("day", ["2026-02-30", "2026-13-01", "27/12/2026", "2026-1-5", "20261227", "yesterday", "", "2026-12-27T10:00"])
def test_a_date_that_is_not_a_real_day_is_refused(run, tg, store, posted, day):
    posted(5, TEXT)
    code, out, err = run("dead", "5", "--since", day)
    assert code == 1 and out == "" and "not a day" in err and "YYYY-MM-DD" in err
    assert tg.requests == [] and store.dead(CHAT_ID, 5) is None


def test_a_day_in_the_future_is_refused_but_today_is_fine(run, tg, store, posted):
    posted(5, TEXT)
    code, out, err = run("dead", "5", "--since", "2026-12-31")
    assert code == 1 and out == "" and "in the future" in err and tg.requests == []
    tg.script += [ok(tg_message(5, MARKED))]
    assert run("dead", "5", "--since", "2026-12-30")[0] == 0


def test_a_message_the_database_does_not_know_is_refused(run, tg, store):
    code, out, err = run("dead", "77", "--since", DAY)
    assert code == 1 and out == "" and "not tracked" in err and tg.requests == [] and store.dead(CHAT_ID, 77) is None


def test_an_archived_post_is_not_tracked_any_more(run, tg, store, posted):
    store.archive_message(CHAT_ID, 5, 101, {"example.com/a": A}, "", 2_000, 1_000, TEXT)
    assert run("dead", "5", "--since", DAY)[0] == 1 and tg.requests == []


def test_dry_run_checks_everything_shows_the_text_and_changes_nothing(run, tg, store, posted):
    posted(5, TEXT)
    code, out, err = run("dead", "5", "--since", DAY, "--dry-run")
    assert code == 0 and out == "" and tg.requests == [] and store.dead(CHAT_ID, 5) is None
    assert "dry run" in err and "  | ~" not in err
    for line in MARKED.split("\n"):
        assert f"  | {line}" in err
    assert "strikethrough: Tool" in err and f"strikethrough: {A}" in err and "bold: Dead link" in err
    # The checks are made all the same.
    assert run("dead", "5", "--since", "2027-01-01", "--dry-run")[0] == 1
    assert run("dead", "99", "--since", DAY, "--dry-run")[0] == 1


def test_a_post_that_would_pass_the_limit_is_refused_before_anything_is_sent(run, tg, store, posted):
    posted(5, "T\n" + A + "\n\n" + "x" * (4096 - len(f"T\n{A}\n\n") - len(LINE)))  # 4096 without the line
    code, out, err = run("dead", "5", "--since", DAY)
    assert code == 1 and out == "" and "characters" in err and "4096" in err and tg.requests == []


def test_telegram_refusing_the_edit_leaves_no_mark(run, tg, store, posted):
    posted(5, TEXT)
    tg.script += [refused("message can't be edited")]
    code, out, err = run("dead", "5", "--since", DAY)
    assert code == 1 and out == "" and "nothing changed" in err and store.dead(CHAT_ID, 5) is None


def test_not_modified_means_it_is_already_there_and_is_recorded(run, tg, store, posted):
    posted(5, TEXT)
    tg.script += [refused("message is not modified")]
    code, out, err = run("dead", "5", "--since", DAY)
    assert code == 0 and out == f"marked\t{POST_LINK}\t{DAY}\tedited\n" and store.dead(CHAT_ID, 5) == Dead(DAY)


def test_edited_but_not_recorded_exits_4_and_the_same_command_puts_it_right(run, tg, store, posted, monkeypatch):
    posted(5, TEXT)
    real = Store.save_dead
    monkeypatch.setattr(Store, "save_dead", lambda *a, **k: (_ for _ in ()).throw(sqlite3.OperationalError("locked")))
    tg.script += [ok(tg_message(5, MARKED))]
    code, out, err = run("dead", "5", "--since", DAY)
    assert code == 4 and "EDITED" in err and "run the same command again" in err and store.dead(CHAT_ID, 5) is None
    monkeypatch.setattr(Store, "save_dead", real)
    tg.script += [refused("message is not modified")]  # Telegram already holds it
    code, out, err = run("dead", "5", "--since", DAY)
    assert code == 0 and out == f"marked\t{POST_LINK}\t{DAY}\tedited\n" and store.dead(CHAT_ID, 5) == Dead(DAY)


def test_a_dropped_connection_while_editing_exits_5_and_the_rerun_settles_it(run, tg, store, posted):
    posted(5, TEXT)
    tg.script += [URLError("reset")]
    code, out, err = run("dead", "5", "--since", DAY)
    assert code == 5 and out == "" and "may or may not" in err and store.dead(CHAT_ID, 5) is None
    tg.script += [ok(tg_message(5, MARKED))]
    assert run("dead", "5", "--since", DAY)[0] == 0 and store.dead(CHAT_ID, 5) == Dead(DAY)


def test_a_rate_limit_is_waited_out(run, tg, posted):
    posted(5, TEXT)
    tg.script += [(429, {"ok": False, "error_code": 429, "description": "Too Many Requests", "parameters": {"retry_after": 2}}), ok(tg_message(5, MARKED))]
    assert run("dead", "5", "--since", DAY)[0] == 0 and tg.sleeps == [3]


# --- marking a message the bot did not send ----------------------------------------


def test_a_hand_written_message_gets_a_silent_reply_in_its_topic(run, tg, store, hand):
    hand(9)
    tg.script += [reply_message(70)]
    code, out, err = run("dead", "9", "--since", DAY)
    assert code == 0 and out == f"marked\t{HAND_LINK}\t{DAY}\treply\t70\n"
    assert methods(tg) == ["sendMessage"]
    assert tg.requests[0] == {
        "chat_id": CHAT_ID,
        "text": LINE,
        "link_preview_options": {"is_disabled": True},
        "reply_parameters": {"message_id": 9},
        "disable_notification": True,
        "message_thread_id": 101,
    }
    assert store.dead(CHAT_ID, 9) == Dead(DAY, 70)
    # The reply is nobody's post: it is not stored as one, and holds no link or hashtag.
    assert not store.has_message(CHAT_ID, 70) and store.post(CHAT_ID, 70) is None
    assert post.extract_from_text(tg.requests[0]["text"]) == ([], [])


def test_a_reply_in_general_leaves_the_thread_out(run, tg, store, hand):
    hand(9, topic=None)
    tg.script += [reply_message(70, topic=None)]
    assert run("dead", "9", "--since", DAY)[0] == 0
    assert "message_thread_id" not in tg.requests[0] and tg.requests[0]["reply_parameters"] == {"message_id": 9}


def test_marking_a_hand_written_message_again_with_the_same_day_changes_nothing(run, tg, store, hand):
    hand(9)
    store.save_dead(CHAT_ID, 9, DAY, 70)
    code, out, err = run("dead", "9", "--since", DAY)
    assert code == 0 and out == f"unchanged\t{HAND_LINK}\t{DAY}\n" and tg.requests == [] and "nothing changed" in err


def test_another_day_edits_the_reply(run, tg, store, hand):
    hand(9)
    store.save_dead(CHAT_ID, 9, DAY, 70)
    tg.script += [reply_message(70, text="x")]
    code, out, err = run("dead", "9", "--since", "2026-12-01")
    assert code == 0 and out == f"updated\t{HAND_LINK}\t2026-12-01\treply\t70\n"
    assert methods(tg) == ["editMessageText"]
    assert tg.requests[0]["message_id"] == 70 and tg.requests[0]["text"] == "Dead link since 1 December 2026."
    assert store.dead(CHAT_ID, 9) == Dead("2026-12-01", 70)


def test_a_reply_somebody_deleted_is_sent_again_on_a_new_day(run, tg, store, hand):
    hand(9)
    store.save_dead(CHAT_ID, 9, DAY, 70)
    tg.script += [refused("message to edit not found"), reply_message(71, text="x")]
    code, out, err = run("dead", "9", "--since", "2026-12-01")
    assert code == 0 and out.endswith("\treply\t71\n") and store.dead(CHAT_ID, 9) == Dead("2026-12-01", 71)
    assert methods(tg) == ["editMessageText", "sendMessage"]


def test_a_refused_reply_leaves_no_trace(run, tg, store, hand):
    hand(9)
    tg.script += [refused("message to be replied not found")]
    code, out, err = run("dead", "9", "--since", DAY)
    assert code == 1 and out == "" and store.dead(CHAT_ID, 9) is None and "check 9" in err


def test_dry_run_of_a_hand_written_message_sends_nothing(run, tg, store, hand):
    hand(9)
    code, out, err = run("dead", "9", "--since", DAY, "--dry-run")
    assert code == 0 and out == "" and tg.requests == [] and store.dead(CHAT_ID, 9) is None
    assert f"would send a silent reply under it, reading: {LINE}" in err


def test_the_reply_sent_but_not_recorded_exits_4_and_names_the_reply(run, tg, store, hand, monkeypatch):
    hand(9)
    real = Store.save_dead
    monkeypatch.setattr(
        Store, "save_dead", lambda self, c, m, s, reply=None, sending=False: real(self, c, m, s, reply, sending) if reply is None else (_ for _ in ()).throw(sqlite3.OperationalError("locked"))
    )
    tg.script += [reply_message(70)]
    code, out, err = run("dead", "9", "--since", DAY)
    assert code == 4 and out == f"marked\t{HAND_LINK}\t{DAY}\treply\t70\n" and "SENT as message 70" in err and "--reply-at 70" in err
    monkeypatch.setattr(Store, "save_dead", real)
    # Run again, no second reply goes out: the command asks where the reply is, and is told.
    code, out, err = run("dead", "9", "--since", DAY)
    assert code == 5 and tg.requests[1:] == [] and "--reply-at" in err and "--resend" in err
    tg.script += [ok(True)]  # the existence check
    code, out, err = run("dead", "9", "--since", DAY, "--reply-at", "70")
    assert code == 0 and store.dead(CHAT_ID, 9) == Dead(DAY, 70) and methods(tg).count("sendMessage") == 1


def test_a_dropped_connection_while_sending_the_reply_is_never_resent_blindly(run, tg, store, hand):
    hand(9)
    tg.script += [URLError("reset")]
    code, out, err = run("dead", "9", "--since", DAY)
    assert code == 5 and store.dead(CHAT_ID, 9) == Dead(DAY, None, True)
    assert run("dead", "--list")[1] == "" and "not listed" in run("dead", "--list")[2]
    code, out, err = run("dead", "9", "--since", DAY)
    assert code == 5 and len(tg.requests) == 1 and "may or may not be there" in err
    tg.script += [reply_message(71)]
    code, out, err = run("dead", "9", "--since", DAY, "--resend")
    assert code == 0 and store.dead(CHAT_ID, 9) == Dead(DAY, 71) and methods(tg) == ["sendMessage", "sendMessage"]


def test_settling_flags_need_something_to_settle(run, tg, store, hand, posted):
    hand(9)
    posted(5, TEXT)
    assert run("dead", "9", "--since", DAY, "--resend")[0] == 1
    assert run("dead", "5", "--since", DAY, "--reply-at", "70")[0] == 1
    assert run("dead", "5", "9", "--since", DAY, "--resend")[0] == 1
    assert tg.requests == []


def test_reply_at_checks_that_the_reply_exists(run, tg, store, hand):
    hand(9)
    store.save_dead(CHAT_ID, 9, DAY, None, True)
    tg.script += [refused("message to react not found")]
    code, out, err = run("dead", "9", "--since", DAY, "--reply-at", "70")
    assert code == 1 and "does not exist" in err and store.dead(CHAT_ID, 9) == Dead(DAY, None, True)


# --- several messages ---------------------------------------------------------------


def test_several_messages_are_checked_first_then_marked_one_by_one(run, tg, store, posted, hand):
    posted(5, TEXT)
    hand(9)
    tg.script += [ok(tg_message(5, MARKED)), reply_message(70)]
    code, out, err = run("dead", "5", "9", "--since", DAY)
    assert code == 0 and out == f"marked\t{POST_LINK}\t{DAY}\tedited\nmarked\t{HAND_LINK}\t{DAY}\treply\t70\n"
    assert tg.sleeps == [manage.CALL_PAUSE]


def test_nothing_is_marked_if_one_of_several_is_refused(run, tg, store, posted):
    posted(5, TEXT)
    code, out, err = run("dead", "5", "99", "--since", DAY)
    assert code == 1 and out == "" and tg.requests == [] and "1 of 2" in err and store.dead(CHAT_ID, 5) is None


def test_a_batch_that_stops_says_it_can_be_run_again(run, tg, store, posted):
    posted(5, TEXT)
    posted(6, f"Other — 1/5\n{B}")
    tg.script += [refused("message can't be edited")]
    code, out, err = run("dead", "5", "6", "--since", DAY)
    assert code == 1 and "1 more post(s) were not attempted" in err
    tg.script += [ok(tg_message(5, MARKED)), ok(tg_message(6, "x"))]
    assert run("dead", "5", "6", "--since", DAY)[0] == 0 and len(store.dead_posts(CHAT_ID)) == 2


# --- the list ---------------------------------------------------------------------


def test_the_list_has_one_line_per_marked_post_oldest_first(run, tg, store, posted, hand, monkeypatch):
    monkeypatch.delenv("BOT_TOKEN")  # read-only: no token, no Telegram
    posted(5, TEXT)
    posted(6, f"Other — 1/5\n{B}\n\nwords", topic=102)
    hand(9, topic=None)
    store.save_dead(CHAT_ID, 5, "2026-12-27")
    store.save_dead(CHAT_ID, 6, "2026-12-01")
    store.save_dead(CHAT_ID, 9, "2026-12-27", 70)
    code, out, err = run("dead", "--list")
    assert code == 0 and tg.requests == []
    assert out.splitlines() == [f"6\t102\t2026-12-01\t{B}", f"5\t101\t2026-12-27\t{A}", f"9\tgeneral\t2026-12-27\t{A}\t70"]
    assert [line.split("\t") for line in out.splitlines()][2][-1] == "70" and len(out.splitlines()[0].split("\t")) == 4


def test_the_list_prints_the_address_line_not_a_title_that_looks_like_one(run, store, posted):
    posted(5, "Example.com — 5/5\nhttps://www.example.com/\n\nwords")
    posted(6, "Example.io — 4/5\n\nwords")  # no address line: the title is the address
    store.save_dead(CHAT_ID, 5, DAY)
    store.save_dead(CHAT_ID, 6, DAY)
    assert run("dead", "--list")[1].splitlines() == [f"5\t101\t{DAY}\thttps://www.example.com/", f"6\t101\t{DAY}\tExample.io"]


def test_the_list_of_nothing_is_empty(run):
    assert run("dead", "--list")[:2] == (0, "")


@pytest.mark.parametrize(
    "argv",
    [["--list", "5"], ["--list", "--since", DAY], ["5"], ["--since", DAY], []],
)
def test_dead_usage_errors(argv):
    with pytest.raises(SystemExit) as exit_info:
        manage.main("dead", argv)
    assert exit_info.value.code == 2


# --- alive --------------------------------------------------------------------------


def test_alive_puts_a_post_back_exactly_as_it_was(run, tg, store, posted):
    posted(5, TEXT)
    store.save_dead(CHAT_ID, 5, DAY)
    tg.script += [ok(tg_message(5, TEXT))]
    code, out, err = run("alive", "5")
    assert code == 0 and out == f"alive\t{POST_LINK}\trestored\n"
    sent = tg.requests[0]
    assert sent["text"] == TEXT and sent["entities"] == post.bold_entities(TEXT)  # what post sends
    assert shown(sent["text"], sent["entities"]) == [("bold", "Note: beta")]
    assert store.dead(CHAT_ID, 5) is None and store.post(CHAT_ID, 5).text == TEXT


def test_dead_then_alive_leaves_the_post_as_it_was_sent(run, tg, store, posted):
    posted(5, TEXT)
    tg.script += [ok(tg_message(5, MARKED)), ok(tg_message(5, TEXT))]
    assert run("dead", "5", "--since", DAY)[0] == 0 and run("alive", "5")[0] == 0
    first = {k: v for k, v in tg.requests[1].items()}
    assert first["text"] == TEXT and "strikethrough" not in str(first["entities"])


def test_alive_on_a_post_that_is_not_marked_changes_nothing(run, tg, store, posted):
    posted(5, TEXT)
    code, out, err = run("alive", "5")
    assert code == 0 and out == f"not-marked\t{POST_LINK}\n" and tg.requests == [] and "not marked dead" in err


def test_alive_dry_run_shows_the_text_and_changes_nothing(run, tg, store, posted):
    posted(5, TEXT)
    store.save_dead(CHAT_ID, 5, DAY)
    code, out, err = run("alive", "5", "--dry-run")
    assert code == 0 and out == "" and tg.requests == [] and store.dead(CHAT_ID, 5) == Dead(DAY)
    assert "  | Tool — 4/5" in err and "bold: Note: beta" in err and "strikethrough" not in err


def test_alive_not_recorded_exits_4_and_the_same_command_puts_it_right(run, tg, store, posted, monkeypatch):
    posted(5, TEXT)
    store.save_dead(CHAT_ID, 5, DAY)
    real = Store.delete_dead
    monkeypatch.setattr(Store, "delete_dead", lambda *a: (_ for _ in ()).throw(sqlite3.OperationalError("locked")))
    tg.script += [ok(tg_message(5, TEXT))]
    assert run("alive", "5")[0] == 4
    monkeypatch.setattr(Store, "delete_dead", real)
    tg.script += [refused("message is not modified")]
    code, out, err = run("alive", "5")
    assert code == 0 and store.dead(CHAT_ID, 5) is None


def test_alive_deletes_the_reply_under_a_hand_written_message(run, tg, store, hand):
    hand(9)
    store.save_dead(CHAT_ID, 9, DAY, 70)
    tg.script += [DONE]
    code, out, err = run("alive", "9")
    assert code == 0 and out == f"alive\t{HAND_LINK}\treply-deleted\n"
    assert methods(tg) == ["deleteMessage"] and tg.requests[0] == {"chat_id": CHAT_ID, "message_id": 70}
    assert store.dead(CHAT_ID, 9) is None and store.has_message(CHAT_ID, 9)


def test_a_reply_too_old_to_delete_is_edited_the_mark_forgotten_and_the_exit_is_8(run, tg, store, hand):
    hand(9)
    store.save_dead(CHAT_ID, 9, DAY, 70)
    tg.script += [TOO_OLD, reply_message(70, text="x")]
    code, out, err = run("alive", "9")
    assert code == 8 and out == f"alive\t{HAND_LINK}\treply-edited\n"
    assert methods(tg) == ["deleteMessage", "editMessageText"]
    edit = tg.requests[1]
    assert edit["message_id"] == 70 and edit["text"] == "This link works again." and "entities" not in edit
    assert post.extract_from_text(edit["text"]) == ([], [])
    assert "48 hours" in err and "delete it by hand" in err and store.dead(CHAT_ID, 9) is None


def test_if_the_old_reply_cannot_be_edited_either_the_mark_stays(run, tg, store, hand):
    hand(9)
    store.save_dead(CHAT_ID, 9, DAY, 70)
    tg.script += [TOO_OLD, refused("message can't be edited")]
    code, out, err = run("alive", "9")
    assert code == 8 and out == f"refused\t{HAND_LINK}\n" and store.dead(CHAT_ID, 9) == Dead(DAY, 70)
    assert "the mark stays" in err


def test_a_reply_that_is_already_gone_is_forgotten_quietly(run, tg, store, hand):
    hand(9)
    store.save_dead(CHAT_ID, 9, DAY, 70)
    tg.script += [refused("message to delete not found")]
    code, out, err = run("alive", "9")
    assert code == 0 and out == f"alive\t{HAND_LINK}\treply-gone\n" and store.dead(CHAT_ID, 9) is None


def test_rerun_after_the_connection_dropped_while_deleting_the_reply(run, tg, store, hand):
    hand(9)
    store.save_dead(CHAT_ID, 9, DAY, 70)
    tg.script += [URLError("reset")]
    assert run("alive", "9")[0] == 5 and store.dead(CHAT_ID, 9) == Dead(DAY, 70)
    tg.script += [refused("message to delete not found")]
    assert run("alive", "9")[0] == 0 and store.dead(CHAT_ID, 9) is None


def test_rerun_after_the_old_reply_was_edited_but_the_answer_was_lost(run, tg, store, hand):
    hand(9)
    store.save_dead(CHAT_ID, 9, DAY, 70)
    tg.script += [TOO_OLD, URLError("reset")]
    assert run("alive", "9")[0] == 5 and store.dead(CHAT_ID, 9) == Dead(DAY, 70)
    tg.script += [TOO_OLD, refused("message is not modified")]
    assert run("alive", "9")[0] == 8 and store.dead(CHAT_ID, 9) is None


def test_alive_dry_run_of_a_reply(run, tg, store, hand):
    hand(9)
    store.save_dead(CHAT_ID, 9, DAY, 70)
    code, out, err = run("alive", "9", "--dry-run")
    assert code == 0 and out == "" and tg.requests == [] and "would delete the reply 70" in err
    assert store.dead(CHAT_ID, 9) == Dead(DAY, 70)


def test_alive_with_a_reply_that_may_not_be_there_asks_to_settle_it_first(run, tg, store, hand):
    hand(9)
    store.save_dead(CHAT_ID, 9, DAY, None, True)
    code, out, err = run("alive", "9")
    assert code == 5 and tg.requests == [] and "--reply-at" in err


def test_alive_of_several_messages_reports_each(run, tg, store, posted, hand):
    posted(5, TEXT)
    hand(9)
    store.save_dead(CHAT_ID, 5, DAY)
    store.save_dead(CHAT_ID, 9, DAY, 70)
    tg.script += [ok(tg_message(5, TEXT)), TOO_OLD, reply_message(70, text="x")]
    code, out, err = run("alive", "5", "9", "8")
    assert code == 8
    assert out == f"alive\t{POST_LINK}\trestored\nalive\t{HAND_LINK}\treply-edited\nnot-marked\t{LINK}/8\n"


# --- the mark survives what else the bot does ------------------------------------------


def test_edit_sends_the_new_text_with_the_mark_and_keeps_the_new_text_unmarked(run, tg, store, posted):
    posted(5, TEXT)
    store.save_dead(CHAT_ID, 5, DAY)
    new = f"Tool — 5/5\n{A}\n{B}\n\nBetter words.\n\n#tools #fresh"
    marked = f"Tool — 5/5\n{A}\n{B}\n{LINE}\n\nBetter words.\n\n#tools #fresh"
    tg.script += [ok(tg_message(5, marked, entities=[("url", A), ("url", B), ("hashtag", "#tools"), ("hashtag", "#fresh")]))]
    code, out, err = run("edit", "5", text=new)
    assert code == 0 and out == f"{POST_LINK}\n"
    sent = tg.requests[0]
    assert sent["text"] == marked
    assert shown(sent["text"], sent["entities"]) == [("strikethrough", "Tool"), ("strikethrough", A), ("bold", "Dead link")]
    assert store.post(CHAT_ID, 5).text == new  # the unmarked text
    assert store.message_links(CHAT_ID, 5) == ["example.com/a", "example.com/b"]
    assert store.message_hashtags(CHAT_ID, 5) == ["#tools", "#fresh"]
    assert store.dead(CHAT_ID, 5) == Dead(DAY)
    assert run("show", "5")[1] == new + "\n"


def test_edit_of_an_unmarked_post_is_unchanged(run, tg, store, posted):
    posted(5, TEXT)
    tg.script += [ok(tg_message(5, TEXT, entities=[("url", A), ("hashtag", "#tools")]))]
    assert run("edit", "5", text=TEXT)[0] == 0
    assert tg.requests[0]["text"] == TEXT and tg.requests[0]["entities"] == post.bold_entities(TEXT)


def test_edit_refuses_a_text_that_passes_the_limit_with_the_mark_line(run, tg, store, posted):
    posted(5, TEXT)
    store.save_dead(CHAT_ID, 5, DAY)
    big = "T\n" + A + "\n\n" + "x" * (4096 - len(f"T\n{A}\n\n"))
    code, out, err = run("edit", "5", text=big)
    assert code == 1 and "characters" in err and tg.requests == [] and store.post(CHAT_ID, 5).text == TEXT


def test_edit_dry_run_shows_the_marked_text(run, tg, store, posted):
    posted(5, TEXT)
    store.save_dead(CHAT_ID, 5, DAY)
    code, out, err = run("edit", "5", "--dry-run", text=TEXT.replace("fine", "good"))
    assert code == 0 and tg.requests == [] and "marked as a dead link" in err and f"  | {LINE}" in err


def test_edit_of_a_post_that_was_not_recorded_marked_keeps_the_unmarked_text_on_not_modified(run, tg, store, posted):
    posted(5, TEXT)
    store.save_dead(CHAT_ID, 5, DAY)
    tg.script += [refused("message is not modified")]
    assert run("edit", "5", text=TEXT)[0] == 0 and store.post(CHAT_ID, 5).text == TEXT


MOVED = f"Tool — 4/5\n{A}\n\nNote: beta"


def test_move_carries_the_mark_to_the_copy(run, tg, store, posted):
    posted(5, TEXT)
    store.save_dead(CHAT_ID, 5, DAY)
    sent = f"Tool — 4/5\n{A}\n{LINE}\n\nA fine tool.\n\nNote: beta\n#tools"
    tg.script += [CHAT, ok(tg_message(60, sent, topic=102, entities=[("url", A), ("hashtag", "#tools")])), DONE]
    code, out, err = run("move", "5", "--tier", "2")
    assert code == 0 and out == f"moved\t{POST_LINK}\t{LINK}/102/60\tdeleted\n"
    copy = tg.requests[1]
    assert copy["text"] == sent and copy["message_thread_id"] == 102
    assert shown(copy["text"], copy["entities"]) == [
        ("strikethrough", "Tool"), ("strikethrough", A), ("bold", "Dead link"), ("bold", "Note: beta"),
    ]
    assert store.dead(CHAT_ID, 60) == Dead(DAY) and store.dead(CHAT_ID, 5) is None
    assert store.post(CHAT_ID, 60).text == TEXT  # unmarked, as the original's was
    assert store.message_links(CHAT_ID, 60) == ["example.com/a"] and store.message_hashtags(CHAT_ID, 60) == ["#tools"]


def test_move_of_a_marked_post_that_was_turned_into_a_note_still_marks_the_copy(run, tg, store, posted):
    posted(5, TEXT)
    store.save_dead(CHAT_ID, 5, DAY)
    tg.script += [CHAT, ok(tg_message(60, "x", topic=102)), TOO_OLD, ok(tg_message(5, "x"))]
    assert run("move", "5", "--tier", "2")[0] == 0
    assert store.dead(CHAT_ID, 60) == Dead(DAY) and store.dead(CHAT_ID, 5) is None


def test_the_mark_reaches_the_copy_when_recording_failed_the_first_time(run, tg, store, posted, monkeypatch):
    posted(5, TEXT)
    store.save_dead(CHAT_ID, 5, DAY)
    real = Store.save_text
    monkeypatch.setattr(Store, "save_text", lambda *a, **k: (_ for _ in ()).throw(sqlite3.OperationalError("locked")))
    tg.script += [CHAT, ok(tg_message(60, "x", topic=102))]
    assert run("move", "5", "--tier", "2")[0] == 4
    monkeypatch.setattr(Store, "save_text", real)
    tg.script += [CHAT, DONE]
    assert run("move", "5", "--tier", "2")[0] == 0
    assert store.dead(CHAT_ID, 60) == Dead(DAY) and store.post(CHAT_ID, 60).text == TEXT and store.dead(CHAT_ID, 5) is None


def test_move_dry_run_refuses_a_text_too_long_for_the_mark(run, tg, store, posted):
    big = "T\n" + A + "\n\n" + "x" * (4096 - len(f"T\n{A}\n\n"))
    posted(5, big)
    store.save_dead(CHAT_ID, 5, DAY)
    code, out, err = run("move", "5", "--tier", "2", "--dry-run")
    assert code == 1 and "characters" in err and tg.requests == []


def test_delete_forgets_the_mark_and_the_reply_of_a_hand_written_message(run, tg, store, hand):
    hand(9)
    store.save_dead(CHAT_ID, 9, DAY, 70)
    tg.script += [CHAT, DONE, DONE]
    code, out, err = run("delete", "9")
    assert code == 0 and methods(tg) == ["getChat", "deleteMessage", "deleteMessage"]
    assert [r.get("message_id") for r in tg.requests[1:]] == [9, 70]
    assert store.dead(CHAT_ID, 9) is None and store.dead_posts(CHAT_ID) == []


def test_delete_forgets_the_mark_even_if_the_reply_is_too_old(run, tg, store, hand):
    hand(9)
    store.save_dead(CHAT_ID, 9, DAY, 70)
    tg.script += [CHAT, DONE, TOO_OLD]
    assert run("delete", "9")[0] == 0 and store.dead(CHAT_ID, 9) is None


def test_a_post_that_could_not_be_deleted_keeps_its_mark(run, tg, store, posted):
    posted(5, TEXT)
    store.save_dead(CHAT_ID, 5, DAY)
    tg.script += [CHAT, TOO_OLD]
    assert run("delete", "5")[0] == 8 and store.dead(CHAT_ID, 5) == Dead(DAY)


def test_delete_of_a_marked_post_forgets_the_mark(run, tg, store, posted):
    posted(5, TEXT)
    store.save_dead(CHAT_ID, 5, DAY)
    tg.script += [CHAT, DONE]
    assert run("delete", "5")[0] == 0 and store.dead(CHAT_ID, 5) is None


def test_archive_forgets_the_mark_and_the_reply(run, tg, store, hand):
    hand(9)
    store.save_dead(CHAT_ID, 9, DAY, 70)
    tg.script += [CHAT, DONE, DONE]  # forgotten first (its reply goes), then the post is deleted
    code, out, err = run("archive", "9", "--reason", "gone")
    assert code == 0 and [r.get("message_id") for r in tg.requests[1:]] == [70, 9]
    assert store.dead(CHAT_ID, 9) is None and store.is_archived_post(CHAT_ID, 9)


def test_archive_of_a_marked_post_keeps_the_unmarked_text_in_the_record(run, tg, store, posted):
    posted(5, TEXT)
    store.save_dead(CHAT_ID, 5, DAY)
    tg.script += [CHAT, DONE]
    assert run("archive", "5")[0] == 0
    assert store.dead(CHAT_ID, 5) is None
    assert store.db.execute("SELECT post_text FROM archived WHERE message_id = 5").fetchone()[0] == TEXT


def test_check_that_finds_a_marked_post_gone_forgets_the_mark_and_the_reply(run, tg, store, hand):
    hand(9)
    store.save_dead(CHAT_ID, 9, DAY, 70)
    tg.script += [CHAT, refused("message to react not found"), DONE]
    code, out, err = run("check", "9")
    assert code == 0 and out == f"gone\t{HAND_LINK}\n" and store.dead(CHAT_ID, 9) is None
    assert tg.requests[-1] == {"chat_id": CHAT_ID, "message_id": 70}


def test_check_that_finds_it_there_keeps_the_mark(run, tg, store, posted):
    posted(5, TEXT)
    store.save_dead(CHAT_ID, 5, DAY)
    tg.script += [CHAT, refused("Reaction_empty")]
    assert run("check", "5")[0] == 0 and store.dead(CHAT_ID, 5) == Dead(DAY)


def test_the_bots_own_forgetting_removes_the_reply_too(store, hand):
    """Checker.forget is also what the running bot uses when it finds a post deleted."""
    import asyncio

    class Responder:
        deleted: list = []

        async def delete(self, chat_id, message_id):
            self.deleted.append(message_id)
            return True

    hand(9)
    store.save_dead(CHAT_ID, 9, DAY, 70)
    responder = Responder()
    asyncio.run(Checker(store, responder, CHAT_ID, None).forget(9))
    assert responder.deleted == [70] and store.dead(CHAT_ID, 9) is None


# --- show and find say it ----------------------------------------------------------------


def test_show_says_a_post_is_marked_and_still_prints_only_its_text(run, store, posted):
    posted(5, TEXT)
    store.save_dead(CHAT_ID, 5, DAY)
    code, out, err = run("show", "5")
    assert code == 0 and out == TEXT + "\n"
    assert f"{POST_LINK} is marked as a dead link since 27 December 2026 ({DAY})" in err
    posted(6, "words")
    assert "dead" not in run("show", "6")[2]


def test_show_says_it_for_a_hand_written_message_too(run, store, hand):
    hand(9)
    store.save_dead(CHAT_ID, 9, DAY, 70)
    code, out, err = run("show", "9")
    assert code == 1 and "marked as a dead link since 27 December 2026" in err


def test_find_says_it_beside_a_marked_post(run, store, posted, hand):
    posted(5, TEXT)
    hand(9)
    store.save_dead(CHAT_ID, 5, DAY)
    store.save_dead(CHAT_ID, 9, DAY, 70)
    code, out, err = run("find", "--link", A)
    assert code == 0
    assert out.splitlines() == [
        f"{POST_LINK}\ttopic=101\ttags=#tools\tlive\tdead:{DAY}",
        f"{HAND_LINK}\ttopic=101\ttags=-\tlive\tdead:{DAY}",
    ]
    code, out, err = run("find", "--tag", "#tools")
    assert out == f"{POST_LINK}\ttopic=101\ttags=#tools\tlive\tdead:{DAY}\n"


def test_find_of_an_unmarked_post_is_unchanged(run, store, posted):
    posted(5, TEXT)
    assert run("find", "--link", A)[1] == f"{POST_LINK}\ttopic=101\ttags=#tools\tlive\n"


def test_duplicates_and_hashtags_ignore_the_mark(run, tg, store, posted, tmp_path):
    posted(5, TEXT)
    store.save_dead(CHAT_ID, 5, DAY)
    assert [r.message_id for r in store.link_candidates(CHAT_ID, "example.com/a", 10**9)] == [5]
    assert [(tag, len(refs)) for tag, refs in store.all_hashtags(CHAT_ID)] == [("#tools", 1)]
    (tmp_path / "text.txt").write_text(f"another {A}", encoding="utf-8")
    assert post.main(["--tier", "1", "--text-file", str(tmp_path / "text.txt"), "--dry-run"]) == 3  # still a duplicate


# --- an old database -----------------------------------------------------------------------


def test_an_old_database_gets_the_table_by_itself_and_loses_nothing(tmp_path):
    path = str(tmp_path / "old" / "links_watcher.db")
    first = Store(path)
    first.save_message(CHAT_ID, 5, 101, {"example.com/a": A}, ["#tools"], 1_000)
    first.save_text(CHAT_ID, 5, 101, TEXT, 1_000)
    first.set_warning(CHAT_ID, 5, "hashtag", Warning(6, "w"))
    first.archive_message(CHAT_ID, 7, 101, {"example.com/b": B}, "gone", 2_000, 1_500, "old text")
    first.db.execute("DROP TABLE dead_links")  # what a database written before this version looks like
    first.db.commit()
    first.close()
    old = sqlite3.connect(path)
    assert "dead_links" not in {row[0] for row in old.execute("SELECT name FROM sqlite_master")}
    before = {t: old.execute(f"SELECT * FROM {t} ORDER BY 1, 2").fetchall() for t in ("links", "hashtags", "posts", "warnings", "archived", "moves", "imports")}
    old.close()

    upgraded = Store(path)  # what the new version does when it starts
    assert upgraded.upgrade() == 0
    assert upgraded.dead_posts(CHAT_ID) == [] and upgraded.dead(CHAT_ID, 5) is None
    after = {t: upgraded.db.execute(f"SELECT * FROM {t} ORDER BY 1, 2").fetchall() for t in before}
    assert after == before
    upgraded.save_dead(CHAT_ID, 5, DAY)
    assert upgraded.dead_posts(CHAT_ID) == [(5, Dead(DAY))]
    upgraded.close()
    reopened = Store(path)  # and again: nothing is lost or doubled
    assert reopened.dead(CHAT_ID, 5) == Dead(DAY) and reopened.post(CHAT_ID, 5).text == TEXT
    reopened.close()


def test_the_commands_work_on_an_old_database(run, tg, store, posted):
    posted(5, TEXT)
    store.db.execute("DROP TABLE dead_links")
    store.db.commit()
    tg.script += [ok(tg_message(5, MARKED))]
    assert run("dead", "5", "--since", DAY)[0] == 0 and run("dead", "--list")[1] == f"5\t101\t{DAY}\t{A}\n"


# --- the command line -----------------------------------------------------------------------


def test_the_commands_are_reachable_from_the_cli(capsys):
    for command in ("dead", "alive"):
        with pytest.raises(SystemExit) as exit_info:
            cli.main([command, "-h"])
        assert exit_info.value.code == 0
        assert f"links-watcher {command}" in capsys.readouterr().out
    cli.main(["-h"])
    usage = capsys.readouterr().out
    assert "links-watcher dead" in usage and "links-watcher alive" in usage


def test_the_deleted_reply_of_a_dead_command_is_not_a_post(store, hand):
    hand(9)
    store.save_dead(CHAT_ID, 9, DAY, 70)
    assert store.all_message_ids(CHAT_ID) == [9] and store.chat_ids() == [CHAT_ID]
