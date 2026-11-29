import asyncio
from datetime import datetime, timezone

import pytest
from telegram import Chat, Message, MessageEntity, User
from telegram.error import BadRequest

from telegram.ext import CommandHandler

from link_watcher.bot import (
    COMMANDS,
    HELP_TEXT,
    SCAN_FAILED_TEXT,
    SCANNING_TEXT,
    TelegramResponder,
    _is_missing,
    build_app,
    extract,
    run_scan,
    to_incoming,
)
from link_watcher.checker import (
    MAX_REPLY_LEN,
    NEW_HASHTAG_TEXT,
    NO_GENERAL_REPEATS_TEXT,
    NO_HASHTAGS_TEXT,
    NO_TOPICS_TEXT,
    NO_REPEATS_TEXT,
    REPEATED_TEXT,
    RETRACTED_TEXT,
    Incoming,
    handle,
    list_hashtags,
    message_link,
    recheck,
    scan_repeats,
)
from link_watcher.store import MessageRef, Store, Warning

CHAT_ID = -1001234567890
LINK = "https://t.me/c/1234567890"
USER = User(id=1, first_name="A", is_bot=False)
NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)


def utf16_len(s: str) -> int:
    return len(s.encode("utf-16-le")) // 2


def make_message(message_id, parts, *, thread_id=None, caption=False, chat_username=None, forum=False):
    """parts: list of str (plain) or (type, text[, url]) tuples -> Message with entities.

    ``forum``: the group has topics, so a message without ``thread_id`` is in General.
    """
    text, entities = "", []
    for part in parts:
        if isinstance(part, str):
            text += part
            continue
        kind, chunk, *url = part
        entities.append(
            MessageEntity(kind, offset=utf16_len(text), length=utf16_len(chunk), url=url[0] if url else None)
        )
        text += chunk
    chat = Chat(id=CHAT_ID, type=Chat.SUPERGROUP, title="g", username=chat_username, is_forum=forum)
    kwargs = dict(caption=text, caption_entities=entities) if caption else dict(text=text, entities=entities)
    return Message(
        message_id=message_id,
        date=NOW,
        chat=chat,
        from_user=USER,
        message_thread_id=thread_id,
        is_topic_message=thread_id is not None,
        **kwargs,
    )


class FakeTelegram:
    """Plays the part of Telegram: tracks which messages exist and what the bot posted."""

    def __init__(self):
        self.deleted: set[int] = set()
        self.undeletable: set[int] = set()  # bot warnings older than 48h
        self.posted: dict[int, tuple[int, str]] = {}  # warning id -> (source id, text)
        self.checks: list[int] = []
        self.next_id = 10_000

    def responder(self, source_id):
        tg = self

        class R:
            async def message_exists(self, chat_id, message_id):
                tg.checks.append(message_id)
                if message_id > 10_000:  # one of the bot's own warnings
                    return message_id in tg.posted
                return message_id not in tg.deleted

            async def reply(self, text):
                tg.next_id += 1
                tg.posted[tg.next_id] = (source_id, text)
                return tg.next_id

            async def edit(self, chat_id, message_id, text):
                if message_id not in tg.posted:
                    return False
                tg.posted[message_id] = (tg.posted[message_id][0], text)
                return True

            async def delete(self, chat_id, message_id):
                if message_id in tg.undeletable or message_id not in tg.posted:
                    return False
                del tg.posted[message_id]
                return True

        return R()

    def warnings_for(self, source_id):
        return [text for src, text in self.posted.values() if src == source_id]


@pytest.fixture
def store():
    s = Store(":memory:")
    yield s
    s.close()


@pytest.fixture
def tg():
    return FakeTelegram()


@pytest.fixture
def send(store, tg):
    """send(message_id, parts, ...) -> list of warning texts now attached to that message."""

    def _send(message_id, parts, **kw):
        incoming = to_incoming(make_message(message_id, parts, **kw))
        asyncio.run(handle(store, tg.responder(message_id), incoming))
        return tg.warnings_for(message_id)

    return _send


# --- extraction ----------------------------------------------------------


def test_extract_all_entity_kinds():
    msg = make_message(
        1,
        ["héllo 🎉 ", ("url", "example.com/a"), " and ", ("text_link", "click", "https://x.com/b"), " ", ("hashtag", "#Tag")],
    )
    assert extract(msg) == (["example.com/a", "https://x.com/b"], ["#Tag"])


def test_extract_caption():
    msg = make_message(1, ["photo ", ("url", "https://a.com"), " ", ("hashtag", "#pic")], caption=True)
    assert extract(msg) == (["https://a.com"], ["#pic"])


def test_topic_only_for_topic_messages():
    assert to_incoming(make_message(1, ["x"], thread_id=5, forum=True)).thread_id == 5
    assert to_incoming(make_message(1, ["x"], forum=True)).thread_id is None


def test_general_topic_detection():
    assert to_incoming(make_message(1, ["x"], forum=True)).in_general
    assert not to_incoming(make_message(1, ["x"], thread_id=5, forum=True)).in_general
    assert not to_incoming(make_message(1, ["x"])).in_general  # a group without topics has no General


# --- new messages --------------------------------------------------------


def test_plain_message_no_replies(send):
    assert send(1, ["just chatting"]) == []


def test_first_link_is_silent_then_repeat_warns_across_topics(send):
    assert send(10, [("url", "https://www.example.com/post/")], thread_id=3) == []
    assert send(20, [("url", "http://example.com/post#top")], thread_id=7) == [f"{REPEATED_TEXT}\n{LINK}/3/10"]


def test_different_path_not_repeated(send):
    send(10, [("url", "example.com/a")])
    assert send(11, [("url", "example.com/b")]) == []


def test_repeat_links_to_earliest_message(send):
    send(10, [("url", "example.com")])
    send(11, [("url", "example.com")])
    assert send(12, [("url", "https://example.com/")]) == [f"{REPEATED_TEXT}\n{LINK}/10"]


def test_multiple_repeats_listed_once_each(send):
    send(10, [("url", "a.com"), " ", ("url", "b.com")])
    send(11, [("url", "c.com")])
    replies = send(12, [("url", "a.com"), " ", ("url", "b.com/"), " ", ("url", "c.com"), " ", ("url", "new.com")])
    assert replies == [f"{REPEATED_TEXT}\n{LINK}/10\n{LINK}/11"]


def test_same_link_twice_in_one_message_is_not_a_repeat(send):
    assert send(10, [("url", "a.com"), " ", ("url", "https://a.com/")]) == []


def test_new_hashtag_then_known(send):
    assert send(10, [("hashtag", "#Books")]) == [NEW_HASHTAG_TEXT]
    assert send(11, [("hashtag", "#books")], thread_id=5) == []


def test_one_new_hashtag_message_even_with_several(send):
    assert send(10, [("hashtag", "#a"), " ", ("hashtag", "#b")]) == [NEW_HASHTAG_TEXT]


def test_link_and_hashtag_both(send):
    send(10, [("url", "a.com")])
    assert send(11, [("url", "a.com"), " ", ("hashtag", "#fresh")]) == [
        f"{REPEATED_TEXT}\n{LINK}/10",
        NEW_HASHTAG_TEXT,
    ]


def test_no_existence_checks_when_nothing_to_compare(send, tg):
    send(10, [("url", "a.com"), " ", ("hashtag", "#x")])
    assert tg.checks == []


# --- General topic (forums) ---------------------------------------------


def test_no_new_hashtag_warning_in_general(send):
    assert send(10, [("hashtag", "#fresh")], forum=True) == []


def test_hashtag_used_only_in_general_is_still_new_in_a_topic(send):
    # e.g. a pinned "hashtags to use" list in General
    send(10, ["use these: ", ("hashtag", "#books"), " ", ("hashtag", "#art")], forum=True)
    assert send(11, [("hashtag", "#books")], thread_id=5, forum=True) == [NEW_HASHTAG_TEXT]
    assert send(12, [("hashtag", "#books")], thread_id=7, forum=True) == []  # now known from topic 5


def test_imported_messages_without_topic_count_as_general(send, store):
    store.save_message(CHAT_ID, 10, None, {}, ["#books"], 0)
    store.save_message(CHAT_ID, 11, 1, {}, ["#art"], 0)
    assert send(12, [("hashtag", "#books"), " ", ("hashtag", "#art")], thread_id=5, forum=True) == [NEW_HASHTAG_TEXT]


def test_general_still_warns_about_repeated_links(send):
    send(10, [("url", "a.com")], thread_id=5, forum=True)
    assert send(11, [("url", "a.com"), " ", ("hashtag", "#x")], forum=True) == [f"{REPEATED_TEXT}\n{LINK}/5/10"]


def test_old_general_hashtag_warning_removed_on_edit(send, store, tg):
    send(10, [("hashtag", "#x")], forum=True)
    tg.next_id += 1
    tg.posted[tg.next_id] = (10, NEW_HASHTAG_TEXT)  # posted before General was left out
    store.set_warning(CHAT_ID, 10, "hashtag", Warning(tg.next_id, NEW_HASHTAG_TEXT))
    assert send(10, [("hashtag", "#x"), " edited"], forum=True) == []


# --- deleted messages ----------------------------------------------------


def test_deleted_original_is_forgotten(send, tg, store):
    send(10, [("url", "a.com")])
    tg.deleted.add(10)
    assert send(11, [("url", "a.com")]) == []
    assert store.link_candidates(CHAT_ID, "a.com", 99) == [MessageRef(11)]


def test_deleted_original_falls_back_to_next_oldest(send, tg):
    send(10, [("url", "a.com")])
    send(11, [("url", "a.com")])
    tg.deleted.add(10)
    assert send(12, [("url", "a.com")]) == [f"{REPEATED_TEXT}\n{LINK}/11"]


def test_hashtag_new_again_when_all_uses_deleted(send, tg):
    send(10, [("hashtag", "#x")])
    send(11, [("hashtag", "#x")])
    tg.deleted.update({10, 11})
    assert send(12, [("hashtag", "#x")]) == [NEW_HASHTAG_TEXT]


def test_hashtag_known_if_any_use_survives(send, tg):
    send(10, [("hashtag", "#x")])
    send(11, [("hashtag", "#x")])
    tg.deleted.add(11)
    assert send(12, [("hashtag", "#x")]) == []


def test_bot_warning_removed_when_its_source_found_deleted(send, tg):
    send(10, [("url", "a.com")])
    assert send(11, [("url", "a.com")])  # warned
    tg.deleted.update({10, 11})
    send(12, [("url", "a.com")])
    assert tg.warnings_for(11) == []  # orphaned warning cleaned up


@pytest.fixture
def sweep(store, tg):
    return lambda since=0: asyncio.run(recheck(store, tg.responder(0), CHAT_ID, None, since))


def test_recheck_removes_warning_when_earlier_copy_deleted(send, tg, sweep):
    # Forward a link from topic 3 to topic 7, then delete the topic-3 original.
    send(10, [("url", "a.com")], thread_id=3)
    assert send(11, [("url", "a.com")], thread_id=7) == [f"{REPEATED_TEXT}\n{LINK}/3/10"]
    tg.deleted.add(10)
    sweep()
    assert tg.warnings_for(11) == []


def test_recheck_repoints_warning_to_next_oldest_copy(send, tg, sweep):
    send(10, [("url", "a.com")])
    send(11, [("url", "a.com")])
    send(12, [("url", "a.com")])
    tg.deleted.add(10)
    sweep()
    assert tg.warnings_for(11) == []
    assert tg.warnings_for(12) == [f"{REPEATED_TEXT}\n{LINK}/11"]


def test_recheck_keeps_other_links_in_warning(send, tg, sweep):
    send(10, [("url", "a.com")])
    send(11, [("url", "b.com")])
    send(12, [("url", "a.com"), " ", ("url", "b.com")])
    tg.deleted.add(10)
    sweep()
    assert tg.warnings_for(12) == [f"{REPEATED_TEXT}\n{LINK}/11"]


def test_recheck_removes_warning_of_deleted_message(send, tg, sweep):
    send(10, [("url", "a.com")])
    send(11, [("url", "a.com"), " ", ("hashtag", "#x")])
    assert len(tg.warnings_for(11)) == 2
    tg.deleted.add(11)
    sweep()
    assert tg.warnings_for(11) == []


def test_recheck_edits_warning_it_cannot_delete(send, tg, sweep):
    send(10, [("url", "a.com")])
    send(11, [("url", "a.com")])
    tg.undeletable.update(tg.posted)
    tg.deleted.add(10)
    sweep()
    assert tg.warnings_for(11) == [RETRACTED_TEXT["link"]]
    sweep()  # forgotten: not touched again
    assert tg.warnings_for(11) == [RETRACTED_TEXT["link"]]


def test_recheck_skips_old_messages(send, tg, sweep):
    send(10, [("url", "a.com")])
    send(11, [("url", "a.com")])
    tg.deleted.add(10)
    tg.checks.clear()
    sweep(since=NOW.timestamp() + 1)
    assert tg.checks == []
    assert tg.warnings_for(11)


def test_recheck_no_calls_when_nothing_deleted(send, tg, sweep):
    send(10, [("url", "a.com")])
    send(11, [("url", "a.com")])
    tg.checks.clear()
    sweep()
    assert sorted(tg.checks) == [10, 11]
    assert tg.warnings_for(11) == [f"{REPEATED_TEXT}\n{LINK}/10"]


def test_deletion_found_by_new_message_fixes_older_warnings(send, tg):
    send(10, [("url", "a.com")])
    send(11, [("url", "a.com")])
    tg.deleted.add(10)
    assert send(12, [("url", "a.com")]) == [f"{REPEATED_TEXT}\n{LINK}/11"]
    assert tg.warnings_for(11) == []  # 11 is now the original


# --- edited messages -----------------------------------------------------


def test_edit_adding_repeated_link_warns(send):
    send(10, [("url", "a.com")])
    assert send(11, ["typo"]) == []
    assert send(11, ["fixed ", ("url", "a.com")]) == [f"{REPEATED_TEXT}\n{LINK}/10"]


def test_edit_removing_repeated_link_deletes_warning(send):
    send(10, [("url", "a.com")])
    assert send(11, [("url", "a.com")])
    assert send(11, [("url", "b.com")]) == []


def test_edit_changes_warning_text(send, tg):
    send(10, [("url", "a.com")])
    send(11, [("url", "b.com")])
    send(12, [("url", "a.com")])
    (wid,) = tg.posted
    assert send(12, [("url", "a.com"), " ", ("url", "b.com")]) == [f"{REPEATED_TEXT}\n{LINK}/10\n{LINK}/11"]
    assert list(tg.posted) == [wid]  # edited in place, not re-posted


def test_edit_does_not_flag_itself(send):
    send(10, [("url", "a.com"), " ", ("hashtag", "#x")])
    assert send(10, [("url", "a.com"), " ", ("hashtag", "#x"), " more text"]) == [NEW_HASHTAG_TEXT]


def test_link_removed_by_edit_no_longer_counts(send):
    send(10, [("url", "a.com")])
    send(10, ["changed my mind"])
    assert send(11, [("url", "a.com")]) == []


def test_edit_removing_new_hashtag_deletes_warning(send):
    assert send(10, [("hashtag", "#x")]) == [NEW_HASHTAG_TEXT]
    assert send(10, ["no tag"]) == []


def test_warning_reposted_if_admin_deleted_it(send, tg):
    send(10, [("url", "a.com")])
    send(11, [("url", "b.com")])
    send(12, [("url", "a.com")])
    tg.posted.clear()  # an admin deleted the bot's warning
    assert send(12, [("url", "a.com"), " ", ("url", "b.com")]) == [f"{REPEATED_TEXT}\n{LINK}/10\n{LINK}/11"]


def test_dismissed_hashtag_warning_returns_when_edit_adds_new_hashtag(send, tg):
    assert send(10, ["hi ", ("hashtag", "#a")]) == [NEW_HASHTAG_TEXT]
    tg.posted.clear()  # the author deleted the warning: it's fine
    assert send(10, ["hi ", ("hashtag", "#a"), " ", ("hashtag", "#b")]) == [NEW_HASHTAG_TEXT]


def test_dismissed_hashtag_warning_stays_gone_on_unrelated_edit(send, tg):
    send(10, ["hi ", ("hashtag", "#a")])
    tg.posted.clear()
    assert send(10, ["hello ", ("hashtag", "#a")]) == []
    send(9, [("hashtag", "#known")])
    assert send(10, ["hello ", ("hashtag", "#a"), " ", ("hashtag", "#known")]) == []  # not a new tag
    assert send(10, ["hello ", ("hashtag", "#a"), " ", ("hashtag", "#c")]) == [NEW_HASHTAG_TEXT]


def test_live_hashtag_warning_not_duplicated_when_edit_adds_new_hashtag(send, tg):
    send(10, [("hashtag", "#a")])
    (wid,) = tg.posted
    assert send(10, [("hashtag", "#a"), " ", ("hashtag", "#b")]) == [NEW_HASHTAG_TEXT]
    assert list(tg.posted) == [wid]


def test_editing_imported_message_to_known_hashtags_is_quiet(send, store):
    # The reported case: #business was first used by message 57 (imported, so it never had a
    # warning) and later by 227; #software was used before, by 52.
    store.save_message(CHAT_ID, 52, None, {}, ["#software"], 0)
    store.save_message(CHAT_ID, 57, None, {}, ["#business", "#tools"], 0)
    store.save_message(CHAT_ID, 227, None, {}, ["#business"], 0)
    assert send(57, [("hashtag", "#business"), " ", ("hashtag", "#software")]) == []


def test_hashtag_used_only_by_a_later_message_is_not_new_on_edit(send):
    send(10, ["hi"])
    send(11, [("hashtag", "#later")])
    assert send(10, ["hi ", ("hashtag", "#later")]) == []


def test_editing_imported_message_does_not_flag_what_it_already_had(send, store):
    store.save_message(CHAT_ID, 10, None, {}, ["#only_here"], 0)  # its sole use, imported: no warning
    assert send(10, ["typo fixed ", ("hashtag", "#only_here")]) == []
    assert send(10, [("hashtag", "#only_here"), " ", ("hashtag", "#brand_new")]) == [NEW_HASHTAG_TEXT]


def test_editing_imported_repeat_does_not_flag_it_retroactively(send, store):
    store.save_message(CHAT_ID, 10, None, {"a.com": "a.com", "b.com": "b.com"}, [], 0)
    store.save_message(CHAT_ID, 11, None, {"a.com": "a.com"}, [], 0)
    assert send(11, ["typo fixed ", ("url", "a.com")]) == []
    assert send(11, [("url", "a.com"), " ", ("url", "b.com")]) == [f"{REPEATED_TEXT}\n{LINK}/10"]


def test_dismissed_link_warning_stays_gone_when_edit_only_removes_a_link(send, tg):
    send(10, [("url", "a.com")])
    send(11, [("url", "b.com")])
    send(12, [("url", "a.com"), " ", ("url", "b.com")])
    tg.posted.clear()
    assert send(12, [("url", "a.com")]) == []
    assert send(12, [("url", "a.com"), " ", ("url", "b.com")]) == [f"{REPEATED_TEXT}\n{LINK}/10\n{LINK}/11"]


# --- /scan_links ---------------------------------------------------------


@pytest.fixture
def scan(store, tg):
    return lambda: asyncio.run(scan_repeats(store, tg.responder(0), CHAT_ID, None))


def test_scan_nothing_repeated(send, scan):
    send(10, [("url", "a.com")])
    send(11, [("url", "b.com")])
    assert scan() == [NO_REPEATS_TEXT]


def test_scan_lists_each_repeated_link_with_all_copies(send, scan):
    send(10, [("url", "https://a.com/x")], thread_id=3)
    send(11, [("url", "b.com")])
    send(12, [("url", "a.com/x")], thread_id=7)
    send(13, [("url", "b.com/")])
    send(14, [("url", "www.a.com/x")])
    send(15, [("url", "c.com")])
    assert scan() == [
        "Repeated links: 2\n\n"
        f"https://a.com/x (3×)\n{LINK}/3/10\n{LINK}/7/12\n{LINK}/14\n\n"
        f"b.com (2×)\n{LINK}/11\n{LINK}/13"
    ]


def test_scan_skips_and_forgets_deleted_copies(send, scan, tg, store):
    send(10, [("url", "a.com")])
    send(11, [("url", "a.com")])
    send(12, [("url", "b.com")])
    send(13, [("url", "b.com")])
    send(14, [("url", "b.com")])
    tg.deleted.update({10, 12})
    assert scan() == [f"Repeated links: 1\n\nb.com (2×)\n{LINK}/13\n{LINK}/14"]
    assert store.link_candidates(CHAT_ID, "a.com", 99) == [MessageRef(11)]


def test_scan_fixes_warnings_pointing_at_deleted_copy(send, scan, tg):
    send(10, [("url", "a.com")])
    send(11, [("url", "a.com")])
    tg.deleted.add(10)
    assert scan() == [NO_REPEATS_TEXT]
    assert tg.warnings_for(11) == []


@pytest.fixture
def fscan(store, tg):
    return lambda general=False: asyncio.run(
        scan_repeats(store, tg.responder(0), CHAT_ID, None, forum=True, general=general)
    )


def test_scan_links_leaves_out_general(send, fscan):
    send(10, [("url", "a.com")], thread_id=3, forum=True)
    send(11, [("url", "a.com")], forum=True)  # General
    send(12, [("url", "b.com")], thread_id=3, forum=True)
    send(13, [("url", "b.com")], thread_id=7, forum=True)
    send(14, [("url", "b.com")], forum=True)  # General
    assert fscan() == [f"Repeated links: 1\n\nb.com (2×)\n{LINK}/3/12\n{LINK}/7/13"]


def test_scan_general_links_looks_only_in_general(send, fscan):
    send(10, [("url", "a.com")], thread_id=3, forum=True)
    send(11, [("url", "a.com")], forum=True)
    send(12, [("url", "b.com")], forum=True)
    send(13, [("url", "b.com")], forum=True)
    assert fscan(general=True) == [f"Repeated links in General: 1\n\nb.com (2×)\n{LINK}/12\n{LINK}/13"]


def test_scan_general_links_nothing_repeated(send, fscan):
    send(10, [("url", "a.com")], thread_id=3, forum=True)
    send(11, [("url", "a.com")], forum=True)
    assert fscan(general=True) == [NO_GENERAL_REPEATS_TEXT]


def test_scan_general_links_in_group_without_topics(send, store, tg):
    send(10, [("url", "a.com")])
    send(11, [("url", "a.com")])
    assert asyncio.run(scan_repeats(store, tg.responder(0), CHAT_ID, None, general=True)) == [NO_TOPICS_TEXT]


def test_scan_splits_long_output(send, scan):
    for i in range(200):
        send(1000 + 2 * i, [("url", f"site{i}.com/some/long/path")])
        send(1001 + 2 * i, [("url", f"site{i}.com/some/long/path")])
    chunks = scan()
    assert len(chunks) > 1
    assert all(len(c) <= MAX_REPLY_LEN for c in chunks)
    assert sum(c.count("(2×)") for c in chunks) == 200


# --- /hashtags -----------------------------------------------------------


@pytest.fixture
def tags(store, tg):
    return lambda forum=True, links=True: asyncio.run(
        list_hashtags(store, tg.responder(0), CHAT_ID, None, forum=forum, links=links)
    )


def test_hashtags_none(send, tags):
    send(10, [("url", "a.com")], thread_id=5, forum=True)
    assert tags() == [NO_HASHTAGS_TEXT]


def test_hashtags_lists_each_tag_with_its_posts(send, tags):
    send(10, [("hashtag", "#Books")], thread_id=5, forum=True)
    send(11, [("hashtag", "#art"), " ", ("hashtag", "#books")], thread_id=7, forum=True)
    send(12, ["see ", ("hashtag", "#books"), " ", ("hashtag", "#chat")], forum=True)  # General: left out
    assert tags() == [
        "Hashtags: 2\n\n"
        f"#art (1)\n{LINK}/7/11\n\n"
        f"#books (2)\n{LINK}/5/10\n{LINK}/7/11"
    ]


def test_hashtags_without_links(send, tags):
    send(10, [("hashtag", "#Books")], thread_id=5, forum=True)
    send(11, [("hashtag", "#art"), " ", ("hashtag", "#books")], thread_id=7, forum=True)
    send(12, [("hashtag", "#chat")], forum=True)  # General: left out
    assert tags(links=False) == ["Hashtags: 2\n\n#art (1)\n#books (2)"]


def test_hashtags_without_links_splits_long_output(send, tags):
    for i in range(400):
        send(1000 + i, [("hashtag", f"#a_rather_long_tag_name_{i:03}")], thread_id=5, forum=True)
    chunks = tags(links=False)
    assert len(chunks) > 1
    assert all(len(c) <= MAX_REPLY_LEN for c in chunks)
    assert sum(c.count(" (1)") for c in chunks) == 400
    assert chunks[1].startswith("#a_rather")  # no stray blank line at the top of a page


def test_hashtags_without_topics_lists_everything(send, tags):
    send(10, [("hashtag", "#a")])
    send(11, [("hashtag", "#a")])
    assert tags(forum=False) == [f"Hashtags: 1\n\n#a (2)\n{LINK}/10\n{LINK}/11"]


def test_hashtags_skips_and_forgets_deleted_posts(send, tags, tg, store):
    send(10, [("hashtag", "#a")], thread_id=5, forum=True)
    send(11, [("hashtag", "#a"), " ", ("hashtag", "#b")], thread_id=5, forum=True)
    tg.deleted.add(11)
    assert tags() == [f"Hashtags: 1\n\n#a (1)\n{LINK}/5/10"]
    assert store.message_hashtags(CHAT_ID, 11) == []


def test_hashtags_splits_long_output(send, tags):
    for i in range(300):
        send(1000 + i, [("hashtag", f"#tag_number_{i:03}")], thread_id=5, forum=True)
    chunks = tags()
    assert len(chunks) > 1
    assert all(len(c) <= MAX_REPLY_LEN for c in chunks)
    assert sum(c.count(" (1)\n") for c in chunks) == 300


def test_run_scan_posts_scanning_then_edits_it_into_the_result(tg):
    seen = []

    async def scan():
        seen.append(list(tg.posted.values()))  # what the chat shows while scanning
        return ["page 1", "page 2"]

    asyncio.run(run_scan(tg.responder(5), CHAT_ID, scan))
    assert seen == [[(5, SCANNING_TEXT)]]
    assert tg.warnings_for(5) == ["page 1", "page 2"]


def test_run_scan_replies_if_placeholder_was_deleted(tg):
    async def scan():
        tg.posted.clear()
        return ["page 1"]

    asyncio.run(run_scan(tg.responder(5), CHAT_ID, scan))
    assert tg.warnings_for(5) == ["page 1"]


def test_run_scan_reports_failure(tg):
    async def scan():
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        asyncio.run(run_scan(tg.responder(5), CHAT_ID, scan))
    assert tg.warnings_for(5) == [SCAN_FAILED_TEXT]


# --- misc ----------------------------------------------------------------
def test_help_lists_every_registered_command(store):
    app = build_app("1:x", store, set())
    registered = {c for h in app.handlers[0] if isinstance(h, CommandHandler) for c in h.commands}
    assert registered == {name for name, _ in COMMANDS}
    for name, description in COMMANDS:
        assert f"/{name} - {description}" in HELP_TEXT




def test_message_link_formats():
    assert message_link(CHAT_ID, "mygroup", MessageRef(5, 2)) == "https://t.me/mygroup/2/5"
    assert message_link(CHAT_ID, None, MessageRef(5)) == f"{LINK}/5"


def test_store_persists(tmp_path):
    path = str(tmp_path / "sub" / "db.sqlite")
    s = Store(path)
    s.save_message(CHAT_ID, 1, None, {"a.com": "a.com"}, [], 0)
    s.close()
    s = Store(path)
    assert s.link_candidates(CHAT_ID, "a.com", 2) == [MessageRef(1)]
    assert s.link_candidates(-100999, "a.com", 2) == []


@pytest.mark.parametrize(
    "text, missing",
    [
        ("Message to react not found", True),
        ("Bad Request: message_id_invalid", True),
        ("Message not found", True),
        ("Chat not found", False),
        ("Reaction_invalid", False),
        ("Too many requests", False),
    ],
)
def test_is_missing(text, missing):
    assert _is_missing(BadRequest(text)) is missing


def test_responder_existence_check():
    class FakeBot:
        def __init__(self, error=None):
            self.error = error

        async def set_message_reaction(self, chat_id, message_id, reaction):
            assert reaction == []
            if self.error:
                raise self.error
            return True

    msg = make_message(1, ["x"])
    check = lambda bot: asyncio.run(TelegramResponder(bot, msg).message_exists(CHAT_ID, 5))
    assert check(FakeBot()) is True
    assert check(FakeBot(BadRequest("Message to react not found"))) is False
    assert check(FakeBot(BadRequest("Chat not found"))) is True  # never purge on unclear errors
