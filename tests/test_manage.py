"""edit, show, delete, archive, unarchive, check, find: a temp database and a fake HTTP layer, as in test_post."""

import json
import sqlite3
from urllib.error import URLError

import pytest

from links_watcher import cli, manage, post
from links_watcher.store import Store, Warning
from test_post import CHAT_ID, LINK, TOKEN, db_path, flood, ok, refused, store, tg, tg_message  # noqa: F401

CHAT = ok({"id": CHAT_ID, "type": "supergroup", "title": "g", "is_forum": True})
DONE = ok(True)
TOO_OLD = refused("message can't be deleted")
A, B = "https://example.com/a", "https://example.com/b"


def methods(tg):
    return [url.rsplit("/", 1)[1] for url in tg.urls]


@pytest.fixture
def run(tmp_path, capsys):
    """run(command, *args, text=None) -> (exit code, stdout, stderr); ``text`` becomes --text-file."""

    def _run(command, *args, text=None):
        if text is not None:
            path = tmp_path / "text.txt"
            path.write_text(text, encoding="utf-8")
            args = (*args, "--text-file", str(path))
        code = manage.main(command, list(args))
        out, err = capsys.readouterr()
        assert TOKEN not in out + err
        return code, out, err

    return _run


@pytest.fixture
def posted(store):
    """posted(message_id, text, topic=101): a message the command line sent earlier."""

    def _posted(message_id, text, topic=101, at=1_000):
        urls, tags = post.extract_from_text(text)
        keys, tags = post.normalize_all(urls, tags)
        if keys or tags:
            store.save_message(CHAT_ID, message_id, topic, keys, tags, at)
        store.save_text(CHAT_ID, message_id, topic, text, at)

    return _posted


# --- naming a message ----------------------------------------------------


def test_a_message_is_named_by_id_or_by_link(run, posted):
    posted(7, "words")
    for name in ("7", f"{LINK}/101/7", "t.me/c/1234567890/7", f"{LINK}/101/7?single"):
        assert run("show", name)[:2] == (0, "words\n")


@pytest.mark.parametrize("name", ["https://t.me/c/999/101/7", "https://t.me/somegroup/7", "seven", "0", "example.com/7"])
def test_a_link_into_another_chat_or_a_non_message_is_refused(run, tg, posted, name):
    posted(7, "words")
    code, out, err = run("show", name)
    assert code == 1 and out == ""
    code, out, err = run("delete", name) if "somegroup" not in name else (1, "", "")
    assert code == 1 and out == "" and tg.requests == []


def test_a_public_groups_own_link_is_accepted_after_asking_telegram(run, tg, posted):
    posted(7, f"x {A}")
    tg.script += [ok({"id": CHAT_ID, "username": "SomeGroup", "is_forum": True}), DONE]
    code, out, err = run("delete", "https://t.me/somegroup/101/7")
    assert code == 0 and out == f"deleted\t{LINK}/101/7\n"
    tg.script.append(ok({"id": CHAT_ID, "username": "SomeGroup", "is_forum": True}))
    assert run("delete", "https://t.me/othergroup/101/7")[0] == 1


# --- edit ----------------------------------------------------------------


def test_edit_replaces_the_text_and_records_links_and_tags_again(run, tg, store, posted):
    posted(7, f"old {A} #old")
    new = f"new {B} #new\nWatch out: careful"
    tg.script.append(ok(tg_message(7, new, entities=[("url", B), ("hashtag", "#new"), ("bold", "Watch out: careful")])))
    code, out, err = run("edit", f"{LINK}/101/7", text=new)
    assert code == 0 and out == f"{LINK}/101/7\n"
    assert methods(tg) == ["editMessageText"]
    request = tg.requests[0]
    assert request["message_id"] == 7 and request["text"] == new and "parse_mode" not in request
    assert request["entities"] == [{"type": "bold", "offset": request["text"].index("Watch"), "length": 18}]
    assert request["link_preview_options"] == {"is_disabled": True}
    assert store.message_links(CHAT_ID, 7) == ["example.com/b"] and store.message_hashtags(CHAT_ID, 7) == ["#new"]
    assert store.message_created_at(CHAT_ID, 7) == 1_000  # still the day it was posted
    kept = store.post(CHAT_ID, 7)
    assert kept.text == new and kept.posted_at == 1_000 and kept.edited_at
    assert "hashtags added: #new" in err and "hashtags removed: #old" in err
    assert run("show", "7")[1] == new + "\n"


def test_edit_dry_run_shows_tags_added_and_removed_and_changes_nothing(run, tg, store, posted):
    posted(7, f"old {A} #old #kept")
    code, out, err = run("edit", "7", "--dry-run", text=f"new {A} #kept #new")
    assert code == 0 and out == "" and tg.requests == []
    assert "hashtags added: #new" in err and "hashtags removed: #old" in err
    assert "links added: none" in err and "links removed: none" in err
    assert "dry run" in err and store.post(CHAT_ID, 7).text == f"old {A} #old #kept"


def test_edit_not_modified_counts_as_done_and_still_records(run, tg, store):
    # An earlier edit that reached Telegram but not the database: the rerun must record it.
    store.save_message(CHAT_ID, 7, 101, {"example.com/a": A}, ["#old"], 1_000)
    tg.script.append(refused("message is not modified: specified new message content is exactly the same"))
    code, out, err = run("edit", "7", text=f"new {B} #new")
    assert code == 0 and out == f"{LINK}/101/7\n"
    assert store.message_links(CHAT_ID, 7) == ["example.com/b"] and store.message_hashtags(CHAT_ID, 7) == ["#new"]
    assert store.post(CHAT_ID, 7).text == f"new {B} #new"


def test_edit_refused_by_telegram_changes_nothing(run, tg, store, posted):
    posted(7, f"old {A}")
    tg.script.append(refused("message can't be edited"))
    code, out, err = run("edit", "7", text="new")
    assert code == 1 and out == "" and "message can't be edited" in err
    assert store.message_links(CHAT_ID, 7) == ["example.com/a"] and store.post(CHAT_ID, 7).text == f"old {A}"


def test_edit_checks_only_what_it_adds(run, tg, store, posted):
    posted(5, f"first {A}")
    posted(6, f"other {B}")
    posted(7, f"copy {A}")  # went out with --allow-duplicate at the time
    assert run("edit", "7", "--dry-run", text=f"copy, reworded {A}")[0] == 0  # its own old link is fine
    code, out, err = run("edit", "7", "--dry-run", text=f"copy {A} and {B}")
    assert code == 3 and f"{LINK}/101/6" in err and "nothing changed" in err
    assert run("edit", "7", "--dry-run", "--allow-duplicate", text=f"copy {A} and {B}")[0] == 0
    assert run("edit", "7", "--dry-run", text=f"copy {A} https://example.com/#")[0] == 6
    store.archive_message(CHAT_ID, 3, 101, {"example.com/gone": "example.com/gone"}, "old", 1, 1, "")
    assert run("edit", "7", "--dry-run", text=f"copy {A} example.com/gone")[0] == 7
    assert tg.requests == []


def test_edit_that_drops_a_link_updates_the_reply_on_a_later_copy(run, tg, store, posted):
    posted(7, f"first {A}")
    store.save_message(CHAT_ID, 9, 102, {"example.com/a": A}, [], 2_000)  # someone's repeat, warned about
    store.set_warning(CHAT_ID, 9, "link", Warning(10, "Repeated link found!\n..."))
    tg.script += [ok(tg_message(7, "first, link removed")), CHAT, DONE]
    assert run("edit", "7", text="first, link removed")[0] == 0
    assert methods(tg) == ["editMessageText", "getChat", "deleteMessage"]
    assert tg.requests[2]["message_id"] == 10 and store.get_warnings(CHAT_ID, 9) == {}


def test_edit_recorded_failure_prints_the_link_and_asks_for_a_rerun(run, tg, monkeypatch, posted):
    posted(7, "old")
    monkeypatch.setattr(Store, "save_text", lambda *a, **k: (_ for _ in ()).throw(sqlite3.OperationalError("locked")))
    tg.script.append(ok(tg_message(7, "new")))
    code, out, err = run("edit", "7", text="new")
    assert code == 4 and out == f"{LINK}/101/7\n" and "run the same edit again" in err


def test_edit_batch_checks_everything_first_then_edits_in_order(run, tg, store, posted, tmp_path):
    posted(7, "seven")
    posted(8, "eight", topic=102)
    posted(9, f"nine {A}")
    path = tmp_path / "edits.json"
    items = [{"message": 7, "text": "seven!"}, {"message": f"{LINK}/102/8", "text": f"eight {A}"}]
    path.write_text(json.dumps(items))
    code, out, err = run("edit", "--batch", str(path))
    assert code == 3 and out == "" and tg.requests == [] and "1 of 2 item(s) failed the checks (item 2)" in err
    items[1]["allow_duplicate"] = True
    path.write_text(json.dumps(items))
    tg.script += [ok(tg_message(7, "seven!")), ok(tg_message(8, f"eight {A}", topic=102, entities=[("url", A)]))]
    code, out, err = run("edit", "--batch", str(path))
    assert code == 0 and out.splitlines() == [f"{LINK}/101/7", f"{LINK}/102/8"]
    assert tg.sleeps == [manage.CALL_PAUSE] and store.message_links(CHAT_ID, 8) == ["example.com/a"]


def test_edit_batch_stops_at_the_first_failure_and_can_simply_be_rerun(run, tg, posted, tmp_path):
    posted(7, "seven")
    posted(8, "eight")
    path = tmp_path / "edits.json"
    path.write_text(json.dumps([{"message": 7, "text": "seven!"}, {"message": 8, "text": "eight!"}]))
    tg.script += [ok(tg_message(7, "seven!")), URLError("reset")]
    code, out, err = run("edit", "--batch", str(path))
    assert code == 5 and out == f"{LINK}/101/7\n" and "batch stopped at item 2 of 2" in err
    tg.script += [refused("message is not modified"), ok(tg_message(8, "eight!"))]
    code, out, err = run("edit", "--batch", str(path))
    assert code == 0 and len(out.splitlines()) == 2


@pytest.mark.parametrize("argv", [["7"], ["--text-file", "t"], ["7", "--batch", "b"], []])
def test_edit_usage_errors(argv):
    with pytest.raises(SystemExit) as exit_info:
        manage.main("edit", argv)
    assert exit_info.value.code == 2


# --- show ----------------------------------------------------------------


def test_show_prints_the_kept_text_and_nothing_else(run, tg, posted, monkeypatch):
    monkeypatch.delenv("BOT_TOKEN")  # reading needs no token
    posted(7, "line one\nline two")
    posted(8, "other", topic=102)
    assert run("show", "7")[:2] == (0, "line one\nline two\n")
    assert run("show", "7", "8")[1] == f"--- {LINK}/101/7\nline one\nline two\n--- {LINK}/102/8\nother\n"
    assert tg.requests == []


def test_show_says_when_no_text_is_kept(run, store):
    store.save_message(CHAT_ID, 5, 101, {"example.com/a": A}, [], 1)  # seen by the bot, not sent from here
    code, out, err = run("show", "5")
    assert code == 1 and out == "" and "no text kept" in err


# --- delete --------------------------------------------------------------


def test_delete_reports_each_post_and_forgets_the_deleted_ones(run, tg, store, posted):
    posted(5, f"fresh {A}")
    posted(6, f"too old {B}", topic=102)
    posted(7, "already removed by hand")
    store.set_warning(CHAT_ID, 5, "hashtag", Warning(50, "A new hashtag is created!"))
    tg.script += [CHAT, DONE, DONE, TOO_OLD, refused("message to delete not found")]
    code, out, err = run("delete", "5", f"{LINK}/102/6", "7")
    assert code == 8
    assert out.splitlines() == [f"deleted\t{LINK}/101/5", f"refused\t{LINK}/102/6", f"gone\t{LINK}/101/7"]
    assert methods(tg) == ["getChat", "deleteMessage", "deleteMessage", "deleteMessage", "deleteMessage"]
    assert [r["message_id"] for r in tg.requests[1:]] == [5, 50, 6, 7]  # 50: the reply that hung on post 5
    assert not store.has_message(CHAT_ID, 5) and store.post(CHAT_ID, 5) is None and not store.get_warnings(CHAT_ID, 5)
    assert store.post(CHAT_ID, 7) is None
    assert store.has_message(CHAT_ID, 6) and store.post(CHAT_ID, 6)  # refused: still there, still known
    assert "older than 48 hours" in err and f"delete them by hand:\ndelete:   {LINK}/102/6" in err
    assert f"links-watcher check {LINK}/102/6" in err


def test_delete_repoints_the_reply_on_a_later_copy(run, tg, store, posted):
    posted(5, f"first {A}")
    posted(6, f"second {A}")
    store.save_message(CHAT_ID, 9, 102, {"example.com/a": A}, [], 2_000)
    store.set_warning(CHAT_ID, 9, "link", Warning(10, f"Repeated link found!\n{LINK}/101/5"))
    tg.script += [CHAT, DONE, DONE, ok(tg_message(10, "edited"))]
    assert run("delete", "5")[0] == 0
    # The copy that is left is confirmed to exist, then the reply is pointed at it.
    assert methods(tg) == ["getChat", "deleteMessage", "setMessageReaction", "editMessageText"]
    assert store.get_warnings(CHAT_ID, 9)["link"].text == f"Repeated link found!\n{LINK}/101/6"


def test_delete_stops_when_the_connection_fails_and_stdout_shows_what_was_done(run, tg, store, posted):
    posted(5, "five")
    posted(6, "six")
    tg.script += [CHAT, DONE, URLError("reset")]
    code, out, err = run("delete", "5", "6")
    assert code == 5 and out == f"deleted\t{LINK}/101/5\n" and "may or may not have been deleted" in err
    assert store.post(CHAT_ID, 6) is not None


def test_nothing_is_deleted_if_the_chat_cannot_be_looked_up(run, tg, posted):
    posted(5, "five")
    tg.script.append(refused("chat not found"))
    code, out, err = run("delete", "5")
    assert code == 1 and out == "" and len(tg.requests) == 1


# --- archive and unarchive -----------------------------------------------


def test_archive_records_the_links_then_deletes_the_post(run, tg, store, posted):
    posted(5, f"tool {A} #tools")
    tg.script += [CHAT, DONE]
    code, out, err = run("archive", "5", "--reason", "out of date")
    assert code == 0 and out == f"archived\t{LINK}/101/5\n"
    record = store.archived_links(CHAT_ID)["example.com/a"]
    assert (record.reason, record.message_id, record.thread_id) == ("out of date", 5, 101)
    text, posted_at = store.db.execute("SELECT post_text, posted_at FROM archived").fetchone()
    assert text == f"tool {A} #tools" and posted_at == 1_000  # the words are kept with the record
    assert not store.has_message(CHAT_ID, 5) and store.post(CHAT_ID, 5) is None  # out of the live data
    assert methods(tg) == ["getChat", "deleteMessage"]


def test_archive_keeps_the_links_archived_when_telegram_refuses_the_deletion(run, tg, store, posted):
    posted(5, f"tool {A}")
    tg.script += [CHAT, TOO_OLD]
    code, out, err = run("archive", f"{LINK}/101/5")
    assert code == 8 and out == f"archived-not-deleted\t{LINK}/101/5\n"
    assert "its links stay archived, but the post could not be deleted" in err and "48 hours" in err
    assert f"delete them by hand:\narchive:   {LINK}/101/5" in err
    assert "example.com/a" in store.archived_links(CHAT_ID) and store.is_archived_post(CHAT_ID, 5)
    # Asked again, it is not archived twice.
    tg.script.append(CHAT)
    code, out, err = run("archive", "5")
    assert code == 1 and out == "" and "already archived" in err


def test_archive_needs_a_stored_link_and_leaves_ignored_topics_alone(run, tg, store, posted, monkeypatch):
    posted(5, "no link here")
    posted(6, f"hidden {A}", topic=300)
    monkeypatch.setenv("IGNORED_TOPIC_IDS", "300")
    tg.script.append(CHAT)
    code, out, err = run("archive", "5", "6")
    assert code == 1 and out == "" and "nothing to archive" in err and "ignored topic" in err
    assert store.archived_links(CHAT_ID) == {} and methods(tg) == ["getChat"]


def test_archived_link_is_then_refused_by_post_and_freed_by_unarchive(run, tg, store, posted, tmp_path):
    posted(5, f"tool {A}")
    tg.script += [CHAT, DONE]
    assert run("archive", "5")[0] == 0
    path = tmp_path / "again.txt"
    path.write_text(f"again {A}")
    assert post.main(["--tier", "1", "--text-file", str(path), "--dry-run"]) == 7
    tg.script.append(CHAT)
    code, out, err = run("unarchive", "http://www.example.com/a/", "example.com/never", "mailto:a@b.c")
    assert code == 1  # one of them was not a link
    assert out.splitlines() == [
        "unarchived\thttp://www.example.com/a/", "not-archived\texample.com/never", "not-a-link\tmailto:a@b.c"
    ]
    assert store.archived_links(CHAT_ID) == {}
    assert post.main(["--tier", "1", "--text-file", str(path), "--dry-run"]) == 0


def test_unarchive_removes_the_replies_given_for_the_link(run, tg, store):
    store.archive_message(CHAT_ID, 3, 101, {"example.com/a": A}, "old", 1, 1, "")
    store.save_message(CHAT_ID, 9, 102, {"example.com/a": A}, [], 2_000)
    store.set_warning(CHAT_ID, 9, "archived", Warning(10, "Archived link found!\n..."))
    tg.script += [CHAT, DONE]
    assert run("unarchive", A)[:2] == (0, f"unarchived\t{A}\n")
    assert tg.requests[1]["message_id"] == 10 and store.get_warnings(CHAT_ID, 9) == {}


# --- check ---------------------------------------------------------------


def test_check_confirms_posts_and_forgets_the_deleted_ones(run, tg, store, posted):
    posted(5, f"here {A}")
    posted(6, f"deleted by hand {B}", topic=102)
    posted(7, "has no reaction to clear")
    tg.script += [CHAT, DONE, refused("message to react not found"), refused("REACTION_EMPTY")]
    code, out, err = run("check", "5", f"{LINK}/102/6", "7")
    assert code == 0
    assert out.splitlines() == [f"exists\t{LINK}/101/5", f"gone\t{LINK}/102/6", f"exists\t{LINK}/101/7"]
    assert methods(tg)[1:] == ["setMessageReaction"] * 3 and tg.requests[1]["reaction"] == []
    assert tg.sleeps == [manage.CHECK_PAUSE] * 2  # the bot's own pace for these
    assert not store.has_message(CHAT_ID, 6) and store.post(CHAT_ID, 6) is None
    assert store.has_message(CHAT_ID, 5) and "1 gone and forgotten" in err


def test_check_all_covers_every_stored_post_including_link_less_ones(run, tg, store, posted):
    store.save_message(CHAT_ID, 3, 101, {"example.com/a": A}, [], 1)  # seen by the bot
    posted(5, "sent from here, no link")
    tg.script += [CHAT, DONE, refused("message to react not found")]
    code, out, err = run("check", "--all")
    assert code == 0 and out.splitlines() == [f"exists\t{LINK}/101/3", f"gone\t{LINK}/101/5"]
    assert store.post_ids(CHAT_ID) == []


def test_check_keeps_a_post_when_telegram_gives_no_clear_answer(run, tg, store, posted):
    posted(5, "five")
    tg.script += [CHAT, refused("not enough rights")]
    code, out, err = run("check", "5")
    assert code == 0 and out == f"exists\t{LINK}/101/5\n" and "inconclusive" in err
    assert store.post(CHAT_ID, 5) is not None


def test_check_waits_out_a_rate_limit(run, tg, posted):
    posted(5, "five")
    tg.script += [CHAT, flood(4), DONE]
    assert run("check", "5")[:2] == (0, f"exists\t{LINK}/101/5\n")
    assert tg.sleeps == [5]


@pytest.mark.parametrize("argv", [[], ["5", "--all"]])
def test_check_needs_posts_or_all(argv):
    with pytest.raises(SystemExit) as exit_info:
        manage.main("check", argv)
    assert exit_info.value.code == 2


# --- find ----------------------------------------------------------------


def test_find_by_link_uses_the_duplicate_checks_comparison(run, tg, store, posted, monkeypatch):
    monkeypatch.delenv("BOT_TOKEN")  # read-only: no token, no Telegram
    posted(5, f"one {A} #News #tools")
    posted(6, f"general chat {A}", topic=None)
    posted(7, f"other {B}", topic=102)
    code, out, err = run("find", "--link", "http://WWW.example.com/a/?utm=1")
    assert code == 0 and "compared as: example.com/a" in err
    assert out.splitlines() == [
        f"{LINK}/101/5\ttopic=101\ttags=#news,#tools\tlive",
        f"{LINK}/6\ttopic=general\ttags=-\tlive",
    ]
    assert run("find", "--link", "example.com/a#")[1] == ""  # a design reference is another link
    assert run("find", "--link", "mailto:a@b.c")[0] == 1
    assert tg.requests == []


def test_find_shows_the_archived_state(run, store, posted):
    store.archive_message(CHAT_ID, 3, 101, {"example.com/a": A}, "out of date", 1_797_000_000, 1, "")
    posted(5, f"posted again {A} #news")
    code, out, err = run("find", "--link", A)
    assert out.splitlines() == [
        f"{LINK}/101/5\ttopic=101\ttags=#news\tlive+archived-link",
        f"{LINK}/101/3\ttopic=101\ttags=-\tarchived:2026-12-11",
    ]
    assert "archived on 2026-12-11: out of date" in err
    assert run("find", "--tag", "news")[1] == f"{LINK}/101/5\ttopic=101\ttags=#news\tlive+archived-link\n"


def test_find_by_tag_and_the_tag_counts(run, posted):
    posted(5, "a #News")
    posted(6, "b #news #Tools", topic=102)
    posted(7, "c #general", topic=None)
    assert run("find", "--tag", "#NEWS")[1].splitlines() == [
        f"{LINK}/101/5\ttopic=101\ttags=#news\tlive",
        f"{LINK}/102/6\ttopic=102\ttags=#news,#tools\tlive",
    ]
    code, out, err = run("find", "--tag", "nobody")
    assert code == 0 and out == "" and "no stored post uses #nobody" in err
    assert run("find", "--tags")[1] == "#news\t2\n#tools\t1\n"  # General left out, as in /hashtags


def test_find_leaves_ignored_topics_out(run, posted, monkeypatch):
    posted(5, f"hidden {A}", topic=300)
    monkeypatch.setenv("IGNORED_TOPIC_IDS", "300")
    assert run("find", "--link", A)[1] == ""


# --- the links-watcher command, and shared failures ----------------------


def test_cli_dispatches_the_commands(posted, capsys):
    posted(7, "words")
    with pytest.raises(SystemExit) as exit_info:
        cli.main(["show", "7"])
    assert exit_info.value.code == 0 and capsys.readouterr().out == "words\n"


@pytest.mark.parametrize("command", ["edit", "delete", "archive", "unarchive", "check"])
def test_commands_that_talk_to_telegram_need_a_token(run, tg, monkeypatch, command):
    monkeypatch.delenv("BOT_TOKEN")
    args = ["7", "--text-file", "-"] if command == "edit" else ["7"]
    code, out, err = run(command, *args)
    assert code == 1 and out == "" and "BOT_TOKEN is not set" in err and tg.requests == []


@pytest.mark.parametrize("command", ["show", "delete", "check", "find"])
def test_missing_database_is_an_error_and_is_not_created(run, tg, monkeypatch, tmp_path, command):
    monkeypatch.setenv("DB_PATH", str(tmp_path / "nowhere" / "x.db"))
    args = ["--tags"] if command == "find" else ["7"]
    code, out, err = run(command, *args)
    assert code == 1 and "no database at" in err and not (tmp_path / "nowhere").exists() and tg.requests == []


def test_the_store_waits_for_another_writer_instead_of_failing(db_path):
    other = Store(db_path)
    assert other.db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    other.db.execute("BEGIN IMMEDIATE")  # the bot, in the middle of a write
    ours = sqlite3.connect(db_path, timeout=0)
    with pytest.raises(sqlite3.OperationalError):
        ours.execute("INSERT INTO posts VALUES (1, 1, NULL, 'x', 1, NULL)")  # what no timeout would do
    assert ours.execute("SELECT COUNT(*) FROM posts").fetchone()[0] == 0  # reading is never blocked
    other.db.rollback()
    ours.close()
    other.close()
    from links_watcher import store as store_module

    assert store_module.BUSY_TIMEOUT >= 10
