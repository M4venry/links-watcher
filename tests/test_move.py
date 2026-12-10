"""links-watcher move: a temp database and a fake HTTP layer, as in test_post and test_manage."""

import sqlite3
from urllib.error import URLError

import pytest

from links_watcher import manage, post
from links_watcher.store import Move, Store, Warning
from test_manage import CHAT, DONE, TOO_OLD, methods, posted, run  # noqa: F401
from test_post import CHAT_ID, LINK, db_path, flood, ok, refused, store, tg, tg_message  # noqa: F401

A, B = "https://example.com/a", "https://example.com/b"
TEXT = f"Tool {A} #tools\nWatch out: beta"
OLD, NEW = f"{LINK}/101/5", f"{LINK}/102/60"  # tier 1 is topic 101, tier 2 is topic 102
NOTE = f"Moved to tier 2: {NEW}"


def copy(message_id=60, text=TEXT, topic=102):
    return ok(tg_message(message_id, text, topic=topic, entities=[("url", A), ("hashtag", "#tools")]))


# --- the three steps -----------------------------------------------------


def test_move_sends_the_copy_records_it_then_deletes_the_original(run, tg, store, posted):
    posted(5, TEXT)
    tg.script += [CHAT, copy(), DONE]
    code, out, err = run("move", OLD, "--tier", "2")
    assert code == 0 and out == f"moved\t{OLD}\t{NEW}\tdeleted\n"
    assert methods(tg) == ["getChat", "sendMessage", "deleteMessage"]  # the copy first, the removal after
    sent = tg.requests[1]
    assert sent["text"] == TEXT and sent["message_thread_id"] == 102 and "parse_mode" not in sent
    assert sent["entities"] == [{"type": "bold", "offset": TEXT.index("Watch"), "length": 15}]  # as post formats it
    assert tg.requests[2]["message_id"] == 5
    # The copy is the post now; the original is forgotten.
    assert store.message_links(CHAT_ID, 60) == ["example.com/a"] and store.message_topic(CHAT_ID, 60) == 102
    assert store.post(CHAT_ID, 60).text == TEXT
    assert not store.has_message(CHAT_ID, 5) and store.post(CHAT_ID, 5) is None
    assert store.move(CHAT_ID, 5) == Move(102, 60, "deleted", 101)


def test_move_turns_the_original_into_a_note_when_telegram_refuses_the_deletion(run, tg, store, posted):
    posted(5, TEXT)
    tg.script += [CHAT, copy(), TOO_OLD, ok(tg_message(5, NOTE))]
    code, out, err = run("move", "5", "--tier", "2")
    assert code == 0 and out == f"moved\t{OLD}\t{NEW}\tnote\n"
    assert methods(tg) == ["getChat", "sendMessage", "deleteMessage", "editMessageText"]
    note = tg.requests[3]
    assert note["message_id"] == 5 and note["text"] == NOTE and "entities" not in note
    assert "#" not in note["text"] and "example.com" not in note["text"]  # no hashtag, none of the post's links
    assert "older than 48 hours" in err and f"now reads: {NOTE}" in err
    # Forgotten as delete forgets a post: it is no duplicate and counts under no tag.
    assert not store.has_message(CHAT_ID, 5) and store.post(CHAT_ID, 5) is None
    assert [ref.message_id for ref in store.link_candidates(CHAT_ID, "example.com/a", 10**9)] == [60]
    assert [(tag, len(refs)) for tag, refs in store.all_hashtags(CHAT_ID)] == [("#tools", 1)]
    assert store.move(CHAT_ID, 5).outcome == "note"


def test_the_note_names_the_target_in_words(run, tg, posted, monkeypatch):
    posted(5, "words")
    tg.script += [CHAT, ok(tg_message(60, "words", topic=777)), TOO_OLD, DONE]
    assert run("move", "5", "--topic", "777")[0] == 0
    assert tg.requests[3]["text"] == f"Moved to another topic: {LINK}/777/60"
    posted(6, "more words")
    tg.script += [CHAT, ok(tg_message(61, "more words", topic=None)), TOO_OLD, DONE]
    assert run("move", "6", "--topic", "1")[0] == 0
    assert "message_thread_id" not in tg.requests[5] and tg.requests[7]["text"] == f"Moved to General: {LINK}/61"


def test_move_reports_a_post_it_can_neither_delete_nor_edit(run, tg, store, posted):
    posted(5, TEXT)
    tg.script += [CHAT, copy(), TOO_OLD, refused("message can't be edited")]
    code, out, err = run("move", "5", "--tier", "2")
    assert code == 8 and out == f"copied\t{OLD}\t{NEW}\toriginal-remains\n"
    assert f"delete {OLD} by hand" in err
    assert store.has_message(CHAT_ID, 5) and store.move(CHAT_ID, 5) == Move(102, 60, None, 101)
    # Deleted by hand since: the same command finishes, and sends nothing.
    tg.script += [CHAT, refused("message to delete not found")]
    code, out, err = run("move", "5", "--tier", "2")
    assert code == 0 and out == f"moved\t{OLD}\t{NEW}\tdeleted\n"
    assert methods(tg).count("sendMessage") == 1 and not store.has_message(CHAT_ID, 5)


def test_move_takes_the_reply_on_a_later_copy_with_it(run, tg, store, posted):
    posted(5, TEXT)
    store.save_message(CHAT_ID, 9, 103, {"example.com/a": A}, [], 2_000)  # a person's repeat of the link
    store.set_warning(CHAT_ID, 9, "link", Warning(10, f"Repeated link found!\n{OLD}"))
    tg.script += [CHAT, copy(), DONE, DONE]
    assert run("move", "5", "--tier", "2", "--allow-duplicate")[0] == 0
    # The link's first post is now the later one, so its reply no longer applies and is removed.
    assert tg.requests[3]["message_id"] == 10 and store.get_warnings(CHAT_ID, 9) == {}


# --- what is refused, with nothing changed --------------------------------


def unchanged(tg, store):
    return tg.requests == [] and store.post(CHAT_ID, 5) is not None and store.move(CHAT_ID, 5) is None


def test_move_refuses_a_post_without_kept_text(run, tg, store):
    store.save_message(CHAT_ID, 5, 101, {"example.com/a": A}, [], 1)  # written by hand: links known, words not
    code, out, err = run("move", "5", "--tier", "2")
    assert code == 1 and out == "" and "no text is kept" in err
    assert tg.requests == [] and store.has_message(CHAT_ID, 5)


def test_move_refuses_a_post_already_in_the_target_topic(run, tg, store, posted):
    posted(5, TEXT)
    code, out, err = run("move", "5", "--tier", "1")
    assert code == 1 and out == "" and "already in that topic" in err and unchanged(tg, store)
    assert run("move", "5", "--topic", "101")[0] == 1


def test_the_post_being_moved_is_not_its_own_duplicate_but_another_post_is(run, tg, store, posted):
    posted(5, TEXT)
    assert run("move", "5", "--tier", "2", "--dry-run")[0] == 0
    posted(6, f"same link {A}", topic=103)
    code, out, err = run("move", "5", "--tier", "2")
    assert code == 3 and out == "" and f"{LINK}/103/6" in err and OLD not in err.split("earlier post:")[1]
    assert unchanged(tg, store)
    assert run("move", "5", "--tier", "2", "--dry-run", "--allow-duplicate")[0] == 0


def test_move_keeps_the_archived_and_design_reference_checks(run, tg, store, posted):
    posted(5, TEXT)
    store.archive_message(CHAT_ID, 3, 101, {"example.com/a": A}, "out of date", 1, 1, "")
    code, out, err = run("move", "5", "--tier", "2")
    assert code == 7 and "archived on" in err and unchanged(tg, store)
    assert run("move", "5", "--tier", "2", "--dry-run", "--allow-archived")[0] == 0
    posted(7, "a design reference https://example.org/#", topic=555)  # fine where it is
    code, out, err = run("move", "7", "--tier", "2")
    assert code == 6 and tg.requests == []
    assert run("move", "7", "--tier", "2", "--dry-run", "--allow-design-reference")[0] == 0
    assert run("move", "7", "--topic", "556", "--dry-run")[0] == 0  # no tier topic, no objection


def test_move_of_several_posts_changes_nothing_if_one_cannot_be_moved(run, tg, store, posted):
    posted(5, TEXT)
    posted(6, "in tier 2 already", topic=102)
    code, out, err = run("move", "5", "6", "--tier", "2")
    assert code == 1 and out == "" and "1 of 2 post(s) cannot be moved; nothing changed" in err
    assert unchanged(tg, store)


def test_move_dry_run_changes_nothing(run, tg, store, posted):
    posted(5, TEXT)
    code, out, err = run("move", "5", "--tier", "2", "--dry-run")
    assert code == 0 and out == "" and "would send a copy, then remove the original" in err
    assert "bold line: Watch out: beta" in err and unchanged(tg, store)


def test_move_sends_nothing_if_telegram_refuses_the_copy(run, tg, store, posted):
    posted(5, TEXT)
    tg.script += [CHAT, refused("message thread not found")]
    code, out, err = run("move", "5", "--tier", "2")
    assert code == 1 and out == "" and methods(tg) == ["getChat", "sendMessage"]
    assert store.has_message(CHAT_ID, 5) and store.move(CHAT_ID, 5) is None  # known not sent: a clean slate


@pytest.mark.parametrize("argv", [["5"], ["--tier", "2"], ["5", "--tier", "9"], ["5", "--tier", "2", "--copy-at", "6", "--resend"]])
def test_move_usage_errors(argv):
    with pytest.raises(SystemExit) as exit_info:
        manage.main("move", argv)
    assert exit_info.value.code == 2


# --- running it again -----------------------------------------------------


def test_rerun_after_the_connection_dropped_during_the_deletion_sends_no_second_copy(run, tg, store, posted):
    posted(5, TEXT)
    tg.script += [CHAT, copy(), URLError("connection reset")]
    code, out, err = run("move", "5", "--tier", "2")
    assert code == 5 and out == f"copied\t{OLD}\t{NEW}\toriginal-remains\n" and "run the same command again" in err
    assert store.move(CHAT_ID, 5) == Move(102, 60, None, 101) and store.post(CHAT_ID, 60).text == TEXT
    # Whether or not the deletion went through, the rerun only finishes the removal.
    tg.script += [CHAT, refused("message to delete not found")]
    code, out, err = run("move", "5", "--tier", "2")
    assert code == 0 and out == f"moved\t{OLD}\t{NEW}\tdeleted\n"
    assert methods(tg).count("sendMessage") == 1 and not store.has_message(CHAT_ID, 5)


def test_rerun_after_the_connection_dropped_while_writing_the_note(run, tg, store, posted):
    posted(5, TEXT)
    tg.script += [CHAT, copy(), TOO_OLD, URLError("connection reset")]
    assert run("move", "5", "--tier", "2")[0] == 5
    tg.script += [CHAT, TOO_OLD, refused("message is not modified")]  # the note had gone through
    code, out, err = run("move", "5", "--tier", "2")
    assert code == 0 and out == f"moved\t{OLD}\t{NEW}\tnote\n"
    assert methods(tg).count("sendMessage") == 1 and not store.has_message(CHAT_ID, 5)


def test_rerun_of_a_finished_move_reports_it_again_and_touches_nothing(run, tg, store, posted):
    posted(5, TEXT)
    tg.script += [CHAT, copy(), DONE]
    assert run("move", "5", "--tier", "2")[0] == 0
    tg.script.append(CHAT)
    code, out, err = run("move", "5", "--tier", "2")
    assert code == 0 and out == f"moved\t{OLD}\t{NEW}\tdeleted\n" and "already moved" in err
    assert methods(tg) == ["getChat", "sendMessage", "deleteMessage", "getChat"]
    code, out, err = run("move", "5", "--tier", "3")  # it lives elsewhere now
    assert code == 1 and "move that message instead" in err


def test_connection_dropped_while_sending_the_copy_is_never_resent_blindly(run, tg, store, posted):
    posted(5, TEXT)
    tg.script += [CHAT, URLError("connection reset")]
    code, out, err = run("move", "5", "--tier", "2")
    assert code == 5 and out == "" and "may or may not have been posted" in err
    assert store.has_message(CHAT_ID, 5)  # the original is untouched
    # Nobody knows whether the copy went out, so the rerun asks instead of sending.
    for _ in range(2):
        code, out, err = run("move", "5", "--tier", "2")
        assert code == 5 and out == "" and "--copy-at" in err and "--resend" in err
    assert methods(tg) == ["getChat", "sendMessage"]
    assert run("move", "5", "--tier", "3")[0] == 1  # nor to another topic meanwhile


def test_copy_at_takes_the_copy_that_did_go_out_and_finishes(run, tg, store, posted):
    posted(5, TEXT)
    tg.script += [CHAT, URLError("connection reset")]
    assert run("move", "5", "--tier", "2")[0] == 5
    tg.script += [CHAT, DONE, DONE]  # the copy exists; the original is deleted
    code, out, err = run("move", "5", "--tier", "2", "--copy-at", NEW)
    assert code == 0 and out == f"moved\t{OLD}\t{NEW}\tdeleted\n"
    assert methods(tg)[2:] == ["getChat", "setMessageReaction", "deleteMessage"]  # no second sendMessage
    assert store.message_links(CHAT_ID, 60) == ["example.com/a"] and store.message_hashtags(CHAT_ID, 60) == ["#tools"]
    assert store.post(CHAT_ID, 60).text == TEXT and store.message_topic(CHAT_ID, 60) == 102
    assert not store.has_message(CHAT_ID, 5)


def test_copy_at_is_checked_before_anything_is_removed(run, tg, store, posted):
    posted(5, TEXT)
    posted(6, "something else", topic=102)
    assert run("move", "5", "--tier", "2", "--copy-at", "60")[0] == 1  # no interrupted move to settle
    tg.script += [CHAT, URLError("connection reset")]
    assert run("move", "5", "--tier", "2")[0] == 5
    assert run("move", "5", "--tier", "2", "--copy-at", "5")[0] == 1  # the original itself
    assert run("move", "5", "--tier", "2", "--copy-at", "6")[0] == 1  # a post with another text
    tg.script += [CHAT, refused("message to react not found")]
    code, out, err = run("move", "5", "--tier", "2", "--copy-at", "60")
    assert code == 1 and out == "" and "does not exist" in err
    assert store.has_message(CHAT_ID, 5) and "deleteMessage" not in methods(tg)


def test_resend_sends_the_copy_that_never_arrived(run, tg, store, posted):
    posted(5, TEXT)
    tg.script += [CHAT, URLError("connection reset")]
    assert run("move", "5", "--tier", "2")[0] == 5
    tg.script += [CHAT, copy(), DONE]
    code, out, err = run("move", "5", "--tier", "2", "--resend")
    assert code == 0 and out == f"moved\t{OLD}\t{NEW}\tdeleted\n"
    assert store.move(CHAT_ID, 5) == Move(102, 60, "deleted", 101)


def test_copy_sent_but_not_recorded_prints_its_link_and_the_rerun_finishes(run, tg, store, posted, monkeypatch):
    posted(5, TEXT)
    real = Store.save_text
    monkeypatch.setattr(Store, "save_text", lambda *a, **k: (_ for _ in ()).throw(sqlite3.OperationalError("locked")))
    tg.script += [CHAT, copy()]
    code, out, err = run("move", "5", "--tier", "2")
    assert code == 4 and out == f"copied\t{OLD}\t{NEW}\toriginal-remains\n" and "SENT" in err
    assert methods(tg) == ["getChat", "sendMessage"]  # the original is not removed before the copy is recorded
    monkeypatch.setattr(Store, "save_text", real)
    tg.script += [CHAT, DONE]
    code, out, err = run("move", "5", "--tier", "2")
    assert code == 0 and out == f"moved\t{OLD}\t{NEW}\tdeleted\n"
    assert methods(tg).count("sendMessage") == 1 and store.post(CHAT_ID, 60).text == TEXT


# --- several posts ---------------------------------------------------------


def test_move_of_several_posts_is_paced_and_can_be_rerun_after_a_stop(run, tg, store, posted):
    posted(5, "five")
    posted(6, "six")
    posted(7, "seven", topic=103)
    answers = [ok(tg_message(60 + n, text, topic=102)) for n, text in enumerate(("five", "six", "seven"))]
    tg.script += [CHAT, answers[0], DONE, answers[1], URLError("connection reset")]
    code, out, err = run("move", "5", "6", "7", "--tier", "2")
    assert code == 5 and "1 more post(s) were not attempted" in err
    assert out.splitlines() == [
        f"moved\t{LINK}/101/5\t{LINK}/102/60\tdeleted", f"copied\t{LINK}/101/6\t{LINK}/102/61\toriginal-remains"
    ]
    assert tg.sleeps == [post.BATCH_PAUSE]
    tg.script += [CHAT, DONE, answers[2], DONE]
    code, out, err = run("move", "5", "6", "7", "--tier", "2")
    assert code == 0 and [line.split("\t")[0] for line in out.splitlines()] == ["moved"] * 3
    assert methods(tg).count("sendMessage") == 3
    assert [store.post(CHAT_ID, n).text for n in (60, 61, 62)] == ["five", "six", "seven"]
    assert store.post_ids(CHAT_ID) == [60, 61, 62]


def test_move_waits_out_a_rate_limit(run, tg, posted):
    posted(5, "five")
    tg.script += [CHAT, flood(4), ok(tg_message(60, "five", topic=102)), DONE]
    assert run("move", "5", "--tier", "2")[0] == 0
    assert tg.sleeps == [5]


def test_a_database_from_before_moves_is_upgraded_in_place(tmp_path):
    path = str(tmp_path / "old.db")
    old = Store(path)
    old.save_text(CHAT_ID, 5, 101, "words", 1)
    old.db.execute("DROP TABLE moves")  # what a database written by an older version looks like
    old.db.commit()
    old.close()
    upgraded = Store(path)
    assert upgraded.move(CHAT_ID, 5) is None and upgraded.post(CHAT_ID, 5).text == "words"
    upgraded.close()
