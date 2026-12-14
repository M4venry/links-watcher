import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from telegram import Chat, ForumTopicCreated, Message, MessageEntity, User
from telegram.error import BadRequest, RetryAfter, TelegramError

from telegram.ext import CommandHandler

from links_watcher.bot import (
    ADMINS_ONLY_TEXT,
    ARCHIVE_IGNORED_TOPIC_TEXT,
    ARCHIVE_NO_LINK_TEXT,
    ARCHIVE_OWN_REPLY_TEXT,
    ARCHIVE_USAGE_TEXT,
    COMMANDS,
    UNARCHIVE_USAGE_TEXT,
    FULL_SCAN_PAUSE,
    HELP_TEXT,
    SCAN_FAILED_TEXT,
    SCANNING_TEXT,
    TelegramResponder,
    _duration,
    _is_missing,
    build_app,
    extract,
    parse_ids,
    tier_topic_ids,
    run_scan,
    to_incoming,
    SCAN_CANCELLED_TEXT,
)
from links_watcher.checker import (
    ARCHIVED_TEXT,
    MARK_ADVICE,
    MARK_TEXT,
    MAX_REPLY_LEN,
    NEW_HASHTAG_TEXT,
    NO_ARCHIVED_TEXT,
    NO_GENERAL_REPEATS_TEXT,
    NO_HASHTAGS_TEXT,
    NO_HASHTAG_LINKS_TEXT,
    NO_TOPICS_TEXT,
    NO_REPEATS_TEXT,
    REPEATED_TEXT,
    RETRACTED_TEXT,
    Incoming,
    handle,
    list_hashtags,
    message_link,
    plain_tag,
    plain_tags,
    recheck,
    scan_repeats,
    sweep_all,
)
from links_watcher.normalize import normalize_url
from links_watcher.store import MessageRef, Store, Warning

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

    def _send(message_id, parts, *, tier_topics=(), **kw):
        incoming = to_incoming(make_message(message_id, parts, **kw))
        asyncio.run(handle(store, tg.responder(message_id), incoming, tier_topics=tier_topics))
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


def test_general_is_never_warned_about_links(send, store, tg):
    send(10, [("url", "a.com")], thread_id=5, forum=True)
    assert send(11, [("url", "a.com"), " ", ("hashtag", "#x")], forum=True) == []
    assert tg.checks == []  # nothing is even compared
    assert store.message_links(CHAT_ID, 11) == ["a.com"]  # still kept, for /general_repeated_links


def test_general_post_never_counts_as_an_earlier_copy(send):
    send(10, [("url", "a.com")], forum=True)  # General
    assert send(11, [("url", "a.com")], thread_id=5, forum=True) == []
    assert send(12, [("url", "a.com")], thread_id=7, forum=True) == [f"{REPEATED_TEXT}\n{LINK}/5/11"]


def test_group_without_topics_has_no_general_to_leave_out(send):
    send(10, [("url", "a.com")])
    assert send(11, [("url", "a.com")]) == [f"{REPEATED_TEXT}\n{LINK}/10"]


def test_old_general_link_warning_removed_on_edit(send, store, tg):
    send(10, [("url", "a.com")], thread_id=5, forum=True)
    send(11, [("url", "a.com")], forum=True)
    tg.next_id += 1
    old = f"{REPEATED_TEXT}\n{LINK}/5/10"
    tg.posted[tg.next_id] = (11, old)  # posted before General was left out
    store.set_warning(CHAT_ID, 11, "link", Warning(tg.next_id, old))
    assert send(11, [("url", "a.com"), " edited"], forum=True) == []


def test_recheck_drops_what_general_no_longer_justifies(send, store, tg):
    # Warnings from before General was left out: one on a General post, one pointing at a General post.
    send(10, [("url", "a.com")], forum=True)
    send(11, [("url", "a.com")], thread_id=5, forum=True)
    send(12, [("url", "b.com")], thread_id=5, forum=True)
    send(13, [("url", "b.com")], forum=True)
    for source, text in ((11, f"{REPEATED_TEXT}\n{LINK}/10"), (13, f"{REPEATED_TEXT}\n{LINK}/5/12")):
        tg.next_id += 1
        tg.posted[tg.next_id] = (source, text)
        store.set_warning(CHAT_ID, source, "link", Warning(tg.next_id, text))
    asyncio.run(recheck(store, tg.responder(0), CHAT_ID, None, 0, forum=True))
    assert tg.warnings_for(11) == [] and tg.warnings_for(13) == []
    assert store.get_warnings(CHAT_ID, 11) == {} and store.get_warnings(CHAT_ID, 13) == {}


def test_old_general_hashtag_warning_removed_on_edit(send, store, tg):
    send(10, [("hashtag", "#x")], forum=True)
    tg.next_id += 1
    tg.posted[tg.next_id] = (10, NEW_HASHTAG_TEXT)  # posted before General was left out
    store.set_warning(CHAT_ID, 10, "hashtag", Warning(tg.next_id, NEW_HASHTAG_TEXT))
    assert send(10, [("hashtag", "#x"), " edited"], forum=True) == []


# --- ignored topics ------------------------------------------------------

IGNORED = 9


@pytest.fixture
def ignoring(store):
    """The store with topic 9 on the ignore list (IGNORED_TOPIC_IDS)."""
    store.ignored_topics = frozenset({IGNORED})
    return store


def test_message_in_ignored_topic_gets_no_replies(send, ignoring, tg):
    send(10, [("url", "a.com"), " ", ("hashtag", "#x")], thread_id=3, forum=True)
    assert send(11, [("url", "a.com"), " ", ("hashtag", "#fresh")], thread_id=IGNORED, forum=True) == []
    assert tg.checks == []


def test_ignored_topic_post_is_not_an_earlier_copy_and_leaves_its_hashtag_new(send, ignoring):
    send(10, [("url", "a.com"), " ", ("hashtag", "#x")], thread_id=IGNORED, forum=True)
    assert send(11, [("url", "a.com"), " ", ("hashtag", "#x")], thread_id=3, forum=True) == [NEW_HASHTAG_TEXT]
    assert send(12, [("url", "a.com")], thread_id=7, forum=True) == [f"{REPEATED_TEXT}\n{LINK}/3/11"]


def test_rows_stored_before_the_topic_was_ignored_are_skipped_too(send, store):
    send(10, [("url", "a.com"), " ", ("hashtag", "#x")], thread_id=IGNORED, forum=True)
    send(11, [("url", "b.com")], thread_id=IGNORED, forum=True)
    store.ignored_topics = frozenset({IGNORED})  # the owner adds the topic to IGNORED_TOPIC_IDS
    assert send(12, [("url", "a.com"), " ", ("hashtag", "#x")], thread_id=3, forum=True) == [NEW_HASHTAG_TEXT]
    assert store.all_message_ids(CHAT_ID) == [12]
    assert store.stats(CHAT_ID) == (1, 1)


def test_ignored_topic_is_left_out_of_every_listing(send, ignoring, tg):
    send(10, [("url", "a.com"), " ", ("hashtag", "#seen")], thread_id=3, forum=True)
    send(11, [("url", "a.com"), " ", ("hashtag", "#seen")], thread_id=7, forum=True)
    send(12, [("url", "a.com"), " ", ("hashtag", "#seen"), " ", ("hashtag", "#hidden")], thread_id=IGNORED, forum=True)
    send(13, [("url", "b.com"), " ", ("hashtag", "#hidden")], thread_id=IGNORED, forum=True)
    send(14, [("url", "b.com")], thread_id=IGNORED, forum=True)
    tg.checks.clear()

    def listing(mode):
        return asyncio.run(list_hashtags(ignoring, tg.responder(0), CHAT_ID, None, forum=True, mode=mode))

    scan = asyncio.run(scan_repeats(ignoring, tg.responder(0), CHAT_ID, None, forum=True))
    assert scan == [f"Repeated links: 1\n\na.com (2×)\n{LINK}/3/10\n{LINK}/7/11"]
    assert listing("counts") == ["Hashtags: 1\n\nseen (2)"]
    assert listing("posts") == [f"Hashtags: 1\n\nseen (2)\n{LINK}/3/10\n{LINK}/7/11"]
    assert listing("urls") == ["Hashtag links: 1\n\nseen (1)\nhttps://a.com"]
    assert set(tg.checks) == {10, 11}  # ignored posts aren't even looked at


def test_full_scan_skips_ignored_topics(send, ignoring, tg):
    send(10, [("url", "a.com")], thread_id=3, forum=True)
    send(11, [("url", "b.com")], thread_id=IGNORED, forum=True)
    tg.deleted.add(11)
    assert asyncio.run(sweep_all(ignoring, tg.responder(0), CHAT_ID, None, forum=True)) == (1, 0)
    assert ignoring.has_message(CHAT_ID, 11)


def test_recheck_leaves_warnings_in_ignored_topics_alone(send, store, tg):
    send(10, [("url", "a.com")], thread_id=3, forum=True)
    assert send(11, [("url", "a.com")], thread_id=IGNORED, forum=True)  # warned while still visible
    store.ignored_topics = frozenset({IGNORED})
    tg.deleted.add(10)
    tg.checks.clear()
    asyncio.run(recheck(store, tg.responder(0), CHAT_ID, None, 0, forum=True))
    assert tg.checks == [] and tg.warnings_for(11) == [f"{REPEATED_TEXT}\n{LINK}/3/10"]


def test_taking_a_topic_off_the_list_brings_its_posts_back(send, ignoring):
    send(10, [("url", "a.com")], thread_id=IGNORED, forum=True)
    ignoring.ignored_topics = frozenset()
    assert send(11, [("url", "a.com")], thread_id=3, forum=True) == [f"{REPEATED_TEXT}\n{LINK}/{IGNORED}/10"]


# Several topics on the list at once, as in production: IGNORED_TOPIC_IDS is the one setting that
# names them. The two ids after 1455 are examples; 24, 9 and 17 are the tier topics.
SEVERAL_IGNORED = "1455, 2001, 2002"
TIER_TOPIC_IDS = (24, 9, 17)


@pytest.fixture
def post_link(store, send):
    """post_link(message_id, topic) posts the same link, with the topics above ignored."""
    store.ignored_topics = frozenset(parse_ids(SEVERAL_IGNORED))

    def _post(message_id, topic, url="a.com/page"):
        return send(message_id, [("url", url)], thread_id=topic, forum=True, tier_topics=TIER_TOPIC_IDS)

    return _post


# None is General (the Bot API leaves its id out): not on the list, and left out all the same.
@pytest.mark.parametrize("topic", [None, 1455, 2001, 2002])
def test_link_in_general_or_any_ignored_topic_never_warns_and_is_no_earlier_copy(post_link, tg, topic):
    assert post_link(10, topic) == []  # first seen in General or the ignored topic
    assert post_link(11, 24) == []  # so its first post in a tier topic is no repeat
    assert post_link(12, topic) == []  # nor is it one back in the ignored topic, after a tier topic had it
    assert tg.checks == []  # nothing was even looked up
    # The tier topics still see each other: the copy named is the tier one, never the ignored ones.
    assert post_link(13, 9) == [f"{REPEATED_TEXT}\n{LINK}/24/11"]


def test_link_posted_in_one_ignored_topic_then_another_never_warns(post_link):
    assert post_link(10, 2001) == []
    assert post_link(11, 2002) == []
    assert post_link(12, 1455) == []


def test_link_posted_twice_in_tier_topics_still_warns_with_topics_ignored(post_link):
    assert post_link(10, 24) == []
    assert post_link(11, 24) == [f"{REPEATED_TEXT}\n{LINK}/24/10"]  # the same tier topic
    assert post_link(12, 17) == [f"{REPEATED_TEXT}\n{LINK}/24/10"]  # another tier topic
    assert post_link(13, 9, url="a.com/other") == []


def test_edit_in_ignored_topic_keeps_the_stored_copy_current(send, ignoring):
    send(10, [("url", "a.com")], thread_id=IGNORED, forum=True)
    send(10, [("url", "b.com")], thread_id=IGNORED, forum=True)
    assert ignoring.message_links(CHAT_ID, 10) == ["b.com"]
    send(10, ["no links now"], thread_id=IGNORED, forum=True)
    assert not ignoring.has_message(CHAT_ID, 10)


def test_general_can_be_ignored_by_its_topic_id(send, store, fscan):
    send(10, [("url", "a.com")], forum=True)
    send(11, [("url", "a.com")], forum=True)
    assert fscan(general=True) != [NO_GENERAL_REPEATS_TEXT]
    store.ignored_topics = frozenset({1})
    assert fscan(general=True) == [NO_GENERAL_REPEATS_TEXT]


def test_ignored_topics_are_read_from_a_comma_separated_list():
    assert parse_ids(" 9, 24 ,") == {9, 24}
    assert parse_ids("") == set()
    store = Store(":memory:", parse_ids("9,24"))
    assert store.is_ignored(9) and store.is_ignored(24) and not store.is_ignored(3) and not store.is_ignored(None)


# --- design references ("#"-marked links) --------------------------------


def test_extract_keeps_a_mark_inside_the_link():
    # Telegram keeps "/#" in the link: "https://example.com/#" is one url entity.
    msg = make_message(1, ["🎉 ref ", ("url", "https://example.com/#"), " and ", ("url", "b.com/#top")])
    assert extract(msg) == (["https://example.com/#", "b.com/#top"], [])


def test_extract_puts_back_a_mark_telegram_left_outside_the_link():
    # ...but ends the link before a "#" that follows the domain: "example.com#" -> "example.com" + "#".
    msg = make_message(1, ["🎉 ", ("url", "https://example.com"), "# then ", ("url", "b.com"), "#. And ", ("url", "c.com"), "#"])
    assert extract(msg) == (["https://example.com#", "b.com#", "c.com#"], [])


def test_extract_does_not_take_a_hashtag_for_a_mark():
    msg = make_message(1, [("url", "a.com"), " ", ("hashtag", "#design"), " ", ("url", "b.com"), " # ", ("url", "c.com")])
    assert extract(msg) == (["a.com", "b.com", "c.com"], ["#design"])


def test_extract_mark_in_a_caption():
    msg = make_message(1, ["shot of ", ("url", "example.com"), "#"], caption=True)
    assert extract(msg) == (["example.com#"], [])


def test_design_reference_is_not_a_repeat_of_the_plain_link(send):
    send(10, [("url", "https://example.com/")], thread_id=3)
    assert send(11, [("url", "https://example.com/#")], thread_id=3) == []
    assert send(12, [("url", "https://example.com"), "#"], thread_id=7) == [f"{REPEATED_TEXT}\n{LINK}/3/11"]
    assert send(13, [("url", "example.com")], thread_id=7) == [f"{REPEATED_TEXT}\n{LINK}/3/10"]


def test_design_references_are_listed_as_their_own_repeats(send, scan):
    send(10, [("url", "https://example.com/")])
    send(11, [("url", "https://example.com/#")])
    send(12, [("url", "example.com"), "#"])
    send(13, [("url", "www.example.com")])
    assert scan() == [
        f"Repeated links: 2\n\nhttps://example.com/ (2×)\n{LINK}/10\n{LINK}/13"
        f"\n\nhttps://example.com/# (2×)\n{LINK}/11\n{LINK}/12"
    ]


def test_design_reference_and_plain_link_are_both_listed_under_a_hashtag(send, tags):
    send(10, [("hashtag", "#ui"), " ", ("url", "example.com")], thread_id=3, forum=True)
    send(11, [("hashtag", "#ui"), " ", ("url", "example.com"), "#"], thread_id=3, forum=True)
    assert tags(mode="urls") == ["Hashtag links: 1\n\nui (2)\nhttps://example.com\nhttps://example.com#"]


def test_edit_adding_the_mark_takes_the_link_out_of_the_plain_ones(send):
    send(10, [("url", "example.com")])
    assert send(11, [("url", "example.com")]) == [f"{REPEATED_TEXT}\n{LINK}/10"]
    assert send(11, [("url", "example.com"), "#"]) == []  # now a design reference, and the first one


def test_edit_adding_the_mark_can_make_it_a_repeated_design_reference(send):
    send(10, [("url", "example.com/#")])
    assert send(11, [("url", "example.com")]) == []
    assert send(11, [("url", "example.com"), "#"]) == [f"{REPEATED_TEXT}\n{LINK}/10"]


def test_edit_removing_the_mark_makes_it_a_plain_link_again(send):
    send(10, [("url", "example.com")])
    send(11, [("url", "example.com/#")])
    assert send(12, [("url", "example.com/#")]) == [f"{REPEATED_TEXT}\n{LINK}/11"]
    assert send(12, [("url", "example.com/")]) == [f"{REPEATED_TEXT}\n{LINK}/10"]


def test_marking_the_earlier_copy_updates_the_warnings_that_pointed_at_it(send, tg):
    send(10, [("url", "example.com")])
    send(11, [("url", "example.com")])
    assert send(12, [("url", "example.com")]) == [f"{REPEATED_TEXT}\n{LINK}/10"]
    send(10, [("url", "example.com"), "#"])  # the owner marks the original as a design reference
    assert tg.warnings_for(11) == [] and tg.warnings_for(12) == [f"{REPEATED_TEXT}\n{LINK}/11"]


def test_edit_removing_a_link_updates_later_warnings_right_away(send, tg):
    send(10, [("url", "a.com")])
    assert send(11, [("url", "a.com")]) == [f"{REPEATED_TEXT}\n{LINK}/10"]
    send(10, ["changed my mind"])
    assert tg.warnings_for(11) == []


def test_upgrade_rekeys_design_references_stored_by_older_versions(tmp_path):
    path = str(tmp_path / "db.sqlite")
    store = Store(path)
    # Before design references existed the "#" was dropped from the key (but kept in the raw url).
    store.save_message(CHAT_ID, 10, 3, {"example.com": "https://example.com/#"}, [], 1)
    store.save_message(CHAT_ID, 11, 3, {"example.com": "https://example.com/"}, [], 1)
    store.save_message(CHAT_ID, 12, 7, {"example.com": "example.com#", "b.com/x": "b.com/x#frag"}, [], 1)
    assert store.upgrade() == 2
    assert store.link_candidates(CHAT_ID, "example.com#", 99) == [MessageRef(10, 3), MessageRef(12, 7)]
    assert store.link_candidates(CHAT_ID, "example.com", 99) == [MessageRef(11, 3)]
    assert store.message_links(CHAT_ID, 12) == ["example.com#", "b.com/x"]
    store.save_message(CHAT_ID, 13, 3, {"example.com": "https://example.com/#"}, [], 1)  # can't happen any more
    assert store.upgrade() == 0  # once only
    store.close()
    assert Store(path).upgrade() == 0


def test_upgrade_of_a_new_database_does_nothing():
    store = Store(":memory:")
    assert store.upgrade() == 0 and store.is_empty()


# --- "#"-marked links don't belong in a tier topic ------------------------

TIER = 101
TIERS = frozenset({TIER, 102, 103})


def mark_warning(*urls):
    return MARK_TEXT + "\n" + "\n".join(urls) + "\n\n" + MARK_ADVICE


@pytest.fixture
def tier(send):
    """Like ``send``, but in a forum whose tier topics are 101-103; the message goes to 101 by default."""

    def _send(message_id, parts, *, thread_id=TIER, **kw):
        return send(message_id, parts, thread_id=thread_id, forum=True, tier_topics=TIERS, **kw)

    return _send


def test_marked_link_in_a_tier_topic_gets_a_reply_naming_it(tier):
    replies = tier(10, ["new: ", ("url", "https://example.com/#"), " and ", ("url", "plain.com/x")])
    assert replies == [mark_warning("https://example.com/#")]
    assert "edit the message and remove it" in replies[0] and "design reference" in replies[0]


def test_mark_left_outside_the_link_is_flagged_too(tier):
    assert tier(10, [("url", "example.com"), "# ", ("url", "b.com/#")]) == [
        mark_warning("https://example.com#", "https://b.com/#")
    ]


def test_marked_link_outside_the_tier_topics_is_fine(tier, send):
    assert tier(10, [("url", "https://example.com/#")], thread_id=42) == []  # e.g. the design references topic
    assert tier(11, [("url", "https://example.com/#x")], thread_id=None) == []  # General


def test_no_tier_topics_means_no_such_reply(send):
    assert send(10, [("url", "https://example.com/#")], thread_id=TIER, forum=True) == []


def test_real_fragments_and_hashtags_get_no_mark_reply(tier):
    parts = [("url", "example.com/#pricing"), " ", ("url", "b.com/#/route"), " ", ("url", "c.com"), " ", ("hashtag", "#x")]
    assert tier(10, parts) == [NEW_HASHTAG_TEXT]


def test_mark_reply_coexists_with_the_repeat_and_new_hashtag_replies(tier):
    tier(10, [("url", "https://example.com/#")], thread_id=42)
    replies = tier(11, [("url", "example.com"), "# ", ("hashtag", "#fresh")])
    assert sorted(replies) == sorted(
        [f"{REPEATED_TEXT}\n{LINK}/42/10", NEW_HASHTAG_TEXT, mark_warning("https://example.com#")]
    )


def test_edit_removing_the_mark_retracts_the_reply(tier, store):
    assert tier(10, [("url", "https://example.com/#")])
    assert tier(10, [("url", "https://example.com/")]) == []
    assert store.get_warnings(CHAT_ID, 10) == {}


def test_mark_reply_that_cannot_be_deleted_is_neutralised(tier, tg):
    tier(10, [("url", "https://example.com/#")])
    tg.undeletable.update(tg.posted)  # older than 48h
    assert tier(10, [("url", "https://example.com/")]) == [RETRACTED_TEXT["mark"]]


def test_mark_reply_is_not_duplicated_on_edits(tier, tg):
    tier(10, [("url", "https://example.com/#")])
    (wid,) = tg.posted
    assert tier(10, ["typo fixed: ", ("url", "https://example.com/#")]) == [mark_warning("https://example.com/#")]
    assert list(tg.posted) == [wid]


def test_mark_reply_follows_the_links_on_edit(tier, tg):
    tier(10, [("url", "https://example.com/#")])
    (wid,) = tg.posted
    assert tier(10, [("url", "https://other.com/#"), " ", ("url", "example.com"), "#"]) == [
        mark_warning("https://other.com/#", "https://example.com#")
    ]
    assert list(tg.posted) == [wid]  # edited in place


def test_edit_adding_a_mark_gets_the_reply(tier):
    assert tier(10, [("url", "https://example.com/")]) == []
    assert tier(10, [("url", "https://example.com/"), "#"]) == [mark_warning("https://example.com/#")]


def test_mark_reply_goes_when_its_message_is_deleted(tier, store, tg):
    tier(10, [("url", "https://example.com/#")])
    tg.deleted.add(10)
    asyncio.run(recheck(store, tg.responder(0), CHAT_ID, None, 0, forum=True))
    assert tg.posted == {} and store.get_warnings(CHAT_ID, 10) == {}


def test_marked_link_from_before_is_not_flagged_retroactively(tier, store):
    store.save_message(CHAT_ID, 10, TIER, {"example.com#": "https://example.com/#"}, [], 0)  # e.g. imported
    assert tier(10, ["edited ", ("url", "https://example.com/#")]) == []
    assert tier(10, [("url", "https://example.com/#"), " ", ("url", "new.com/#")]) == [
        mark_warning("https://example.com/#", "https://new.com/#")  # but a mark the edit adds is
    ]


def test_dismissed_mark_reply_stays_gone_until_another_mark_is_added(tier, tg):
    tier(10, [("url", "https://example.com/#")])
    tg.posted.clear()  # an admin deleted the reply
    assert tier(10, [("url", "https://example.com/#"), " unrelated edit"]) == []
    assert tier(10, [("url", "https://example.com/#"), " ", ("url", "b.com/#")]) == [
        mark_warning("https://example.com/#", "https://b.com/#")
    ]


def test_ignored_topic_wins_over_tier_topic(tier, store):
    store.ignored_topics = frozenset({TIER})
    assert tier(10, [("url", "https://example.com/#")]) == []


def test_tier_topic_ids_are_read_from_tier_topics():
    assert tier_topic_ids("1=101, 2=102,3=103") == {101, 102, 103}
    assert tier_topic_ids("") == frozenset()


@pytest.mark.parametrize("raw", ["1=one", "101,102", "4=101", "1=101;2=102", "=", "1=101,,x"])
def test_bad_tier_topics_switches_the_reply_off_instead_of_crashing(raw, caplog):
    with caplog.at_level("WARNING", logger="links_watcher"):
        assert tier_topic_ids(raw) == frozenset()
    assert "TIER_TOPICS" in caplog.text and "not flagged" in caplog.text


def test_incoming_messages_are_checked_against_the_tier_topics(store, monkeypatch):
    from links_watcher import bot as bot_module

    seen = []

    async def fake_handle(store, responder, incoming, *, tier_topics):
        seen.append((incoming.message_id, tier_topics))

    monkeypatch.setattr(bot_module, "handle", fake_handle)
    app = build_app("1:x", store, set(), tier_topics={101, 102})
    assert app.bot_data["tier_topics"] == {101, 102}
    context = SimpleNamespace(bot=None, bot_data=app.bot_data)
    asyncio.run(bot_module.on_message(SimpleNamespace(effective_message=make_message(7, ["x"])), context))
    assert seen == [(7, {101, 102})]


@pytest.mark.parametrize("raw, expected", [("1=101,2=102", {101, 102}), ("1=oops", set()), (None, set())])
def test_startup_reads_tier_topics_and_survives_a_bad_value(monkeypatch, tmp_path, raw, expected):
    from links_watcher import bot as bot_module

    built = {}

    def fake_build_app(token, store, allowed, *args, tier_topics, **kwargs):
        built.update(store=store, tier_topics=tier_topics)
        return SimpleNamespace(run_polling=lambda **kw: None)

    monkeypatch.setattr(bot_module, "build_app", fake_build_app)
    monkeypatch.setenv("BOT_TOKEN", "1:x")
    monkeypatch.setenv("DB_PATH", str(tmp_path / "db.sqlite"))
    monkeypatch.setenv("ARCHIVE_DIR", str(tmp_path / "none"))
    monkeypatch.delenv("IGNORED_TOPIC_IDS", raising=False)
    monkeypatch.delenv("ALLOWED_CHAT_IDS", raising=False)
    if raw is None:
        monkeypatch.delenv("TIER_TOPICS", raising=False)
    else:
        monkeypatch.setenv("TIER_TOPICS", raw)
    bot_module.main()
    assert built["tier_topics"] == expected
    built["store"].close()


# --- /archive, /unarchive, /archived --------------------------------------

ADMIN, MEMBER, BOT_ID = 1, 2, 999
DAY = 1_797_000_000  # 2026-12-11 UTC
ARCHIVED_ON = "2026-12-11"


class FakeBot:
    """The Bot API calls the archive commands make: who is an admin, and deleting messages."""

    id = BOT_ID

    def __init__(self, store):
        self.store = store
        self.admins = {ADMIN}
        self.can_delete = True  # the bot's "Delete messages" admin right
        self.too_old: set[int] = set()  # posts Telegram won't let a bot delete (older than 48h)
        self.lookup_fails = False
        self.deleted: list[int] = []
        self.replies: list[str] = []
        self.edits: list[tuple[int, str]] = []
        self.archived_when_deleting: list[bool] = []
        self.next_id = 5000

    @property
    def posts_deleted(self) -> list[int]:
        """The deleted messages that were not the bot's own replies (those have large ids here)."""
        return [message_id for message_id in self.deleted if message_id < 5000]

    async def get_chat_member(self, chat_id, user_id):
        if self.lookup_fails:
            raise TelegramError("timed out")
        if user_id == self.id:
            return SimpleNamespace(status="administrator", can_delete_messages=self.can_delete)
        return SimpleNamespace(status="administrator" if user_id in self.admins else "member")

    async def delete_message(self, chat_id, message_id):
        own = message_id > 5000
        if not own and (not self.can_delete or message_id in self.too_old):
            raise BadRequest("Message can't be deleted")
        self.archived_when_deleting.append(bool(self.store.archived_links(chat_id)))
        self.deleted.append(message_id)

    async def edit_message_text(self, text, chat_id, message_id, **kwargs):
        self.edits.append((message_id, text))

    async def set_message_reaction(self, chat_id, message_id, reaction):
        if message_id in self.deleted:
            raise BadRequest("Message to react not found")


@pytest.fixture
def bot(store):
    return FakeBot(store)


@pytest.fixture
def command(store, bot, monkeypatch):
    """command(handler, text, reply_to=..., ...) runs a command handler; the bot's replies land in bot.replies."""
    from links_watcher import bot as bot_module

    monkeypatch.setattr(bot_module.time, "time", lambda: DAY)
    context = SimpleNamespace(
        bot=bot,
        bot_data={"store": store, "allowed_chats": set(), "seen_chats": set(), "lock": asyncio.Lock()},
    )

    def _command(
        handler, text, *, reply_to=None, user_id=ADMIN, message_id=500, thread_id=None, forum=True,
        sender_chat=None, reply_chain=None,
    ):
        chat = Chat(id=CHAT_ID, type=Chat.SUPERGROUP, title="g", is_forum=forum)

        async def reply_text(text, **kwargs):
            bot.next_id += 1
            bot.replies.append(text)
            return SimpleNamespace(message_id=bot.next_id)

        message = SimpleNamespace(
            message_id=message_id,
            text=text,
            chat=chat,
            from_user=User(id=user_id, first_name="U", is_bot=False),
            sender_chat={"group": chat, "channel": Chat(id=-1009, type=Chat.CHANNEL)}.get(sender_chat),
            reply_to_message=reply_to,
            is_topic_message=thread_id is not None,
            # Outside topics Telegram still fills this in for replies: the id of the message answered.
            message_thread_id=thread_id if reply_chain is None else reply_chain,
            entities=(),
            reply_text=reply_text,
        )
        asyncio.run(getattr(bot_module, handler)(SimpleNamespace(effective_message=message), context))

    return _command


POST = ["Old tool: ", ("url", "https://example.com/tool"), " and ", ("url", "b.com/x"), " ", ("hashtag", "#tools")]


def post_message(message_id=10, parts=None, thread_id=3, **kw):
    return make_message(message_id, parts or POST, thread_id=thread_id, forum=True, **kw)


@pytest.fixture
def posted(send):
    """A post the bot has seen arrive (so it is in the live data), returned as the Message to reply to."""

    def _posted(message_id=10, parts=None, thread_id=3):
        send(message_id, parts or POST, thread_id=thread_id, forum=True)
        return post_message(message_id, parts, thread_id)

    return _posted


def test_archive_records_every_link_then_deletes_the_post_and_the_command(command, posted, store, bot):
    command("on_archive", "/archive out of date, see the wiki", reply_to=posted(), thread_id=3)
    rows = store.db.execute(
        "SELECT url_key, raw_url, reason, archived_at, message_id, thread_id, posted_at, post_text, unarchived_at "
        "FROM archived ORDER BY rowid"
    ).fetchall()
    text = "Old tool: https://example.com/tool and b.com/x #tools"
    posted_at = int(NOW.timestamp())
    assert rows == [
        ("example.com/tool", "https://example.com/tool", "out of date, see the wiki", DAY, 10, 3, posted_at, text, None),
        ("b.com/x", "b.com/x", "out of date, see the wiki", DAY, 10, 3, posted_at, text, None),
    ]
    # The reply that hung on the post (its "new hashtag" notice), the post, then the command.
    assert bot.deleted == [10001, 10, 500]
    assert bot.archived_when_deleting == [True] * 3  # never deleted before the record is committed
    assert bot.replies == []  # nothing is left behind in the topic
    assert not store.has_message(CHAT_ID, 10) and store.all_message_ids(CHAT_ID) == []


def test_archive_without_a_reason(command, posted, store):
    command("on_archive", "/archive@links_watcher_bot", reply_to=posted(), thread_id=3)
    assert [record.reason for record in store.archived_links(CHAT_ID).values()] == ["", ""]


def test_anonymous_admin_may_archive(command, posted, store, bot):
    command("on_archive", "/archive", reply_to=posted(), thread_id=3, user_id=1087968824, sender_chat="group")
    assert len(store.archived_links(CHAT_ID)) == 2 and bot.posts_deleted == [10, 500]


@pytest.mark.parametrize("who", ["member", "channel", "lookup fails"])
def test_archive_is_refused_to_anyone_who_is_not_an_admin(command, posted, store, bot, who):
    bot.lookup_fails = who == "lookup fails"
    command(
        "on_archive", "/archive spam", reply_to=posted(), thread_id=3,
        user_id=ADMIN if who == "lookup fails" else MEMBER, sender_chat="channel" if who == "channel" else None,
    )
    assert bot.replies == [ADMINS_ONLY_TEXT]
    assert store.archived_links(CHAT_ID) == {} and bot.deleted == [] and store.has_message(CHAT_ID, 10)


def test_archive_without_a_reply_explains_how_to_use_it(command, store, bot):
    command("on_archive", "/archive", forum=False)
    assert bot.replies == [ARCHIVE_USAGE_TEXT] and bot.deleted == [] and store.is_empty()


def test_archive_in_a_topic_never_takes_the_topic_itself_for_the_post(command, store, bot):
    # A message that replies to nothing still points at the service message that created the topic.
    created = Message(
        message_id=3, date=NOW, chat=Chat(id=CHAT_ID, type=Chat.SUPERGROUP, is_forum=True),
        forum_topic_created=ForumTopicCreated(name="Tools", icon_color=1), message_thread_id=3, is_topic_message=True,
    )
    command("on_archive", "/archive", reply_to=created, thread_id=3)
    # ...and even without that marker, a reply to the topic's first message is not a reply.
    command("on_archive", "/archive", reply_to=post_message(3, [("url", "a.com")]), thread_id=3)
    assert bot.replies == [ARCHIVE_USAGE_TEXT] * 2 and bot.deleted == [] and store.is_empty()


def test_archive_of_a_post_without_links_changes_nothing(command, send, store, bot):
    send(10, ["no link here ", ("hashtag", "#tools")], thread_id=3, forum=True)
    command("on_archive", "/archive", reply_to=post_message(10, ["no link here ", ("hashtag", "#tools")]), thread_id=3)
    assert bot.replies == [ARCHIVE_NO_LINK_TEXT] and bot.deleted == []
    assert bot.replies == ["That post holds no link, so there is nothing to archive."]
    assert store.archived_links(CHAT_ID) == {} and store.has_message(CHAT_ID, 10)


def test_archive_of_a_post_the_bot_never_saw_and_without_links_says_so(command, store, bot):
    command("on_archive", "/archive", reply_to=post_message(10, ["just words"]), thread_id=3)
    assert bot.replies == [ARCHIVE_NO_LINK_TEXT] and bot.deleted == [] and store.is_empty()


def test_archive_keeps_the_record_when_the_bot_may_not_delete(command, posted, store, bot):
    bot.can_delete = False
    command("on_archive", "/archive gone", reply_to=posted(), thread_id=3)
    assert len(store.archived_links(CHAT_ID)) == 2  # kept
    assert bot.posts_deleted == []  # neither the post nor the command
    (reply,) = bot.replies
    assert "Archived 2 link(s)" in reply and "record is kept" in reply and "delete it by hand" in reply
    assert 'missing the "Delete messages" admin right' in reply
    assert not store.has_message(CHAT_ID, 10)  # archived, so no longer a live post


def test_archive_says_so_when_telegram_refuses_the_deletion(command, posted, store, bot):
    bot.too_old.add(10)
    command("on_archive", "/archive", reply_to=posted(), thread_id=3)
    (reply,) = bot.replies
    assert "older than 48 hours" in reply and "delete it by hand" in reply
    assert len(store.archived_links(CHAT_ID)) == 2 and bot.posts_deleted == []


def test_archive_in_an_ignored_topic_is_refused(command, posted, store, bot):
    post = posted(thread_id=9)
    store.ignored_topics = frozenset({9})
    command("on_archive", "/archive", reply_to=post, thread_id=9)
    assert bot.replies == [ARCHIVE_IGNORED_TOPIC_TEXT] and store.archived_links(CHAT_ID) == {} and bot.deleted == []


def test_archive_works_on_a_post_in_general(command, send, store, bot):
    send(10, [("url", "a.com")], forum=True)
    command("on_archive", "/archive", reply_to=make_message(10, [("url", "a.com")], forum=True))
    assert list(store.archived_links(CHAT_ID)) == ["a.com"] and bot.deleted == [10, 500]


def test_archive_works_in_a_group_without_topics(command, send, store, bot):
    send(10, [("url", "a.com")])
    command("on_archive", "/archive", reply_to=make_message(10, [("url", "a.com")]), forum=False, reply_chain=10)
    assert list(store.archived_links(CHAT_ID)) == ["a.com"] and bot.deleted == [10, 500]


def test_archive_says_what_it_did_when_only_the_command_could_not_be_deleted(command, store, bot):
    bot.can_delete = False  # ...but a bot can always delete what it posted itself
    own = post_message(5500, [("url", "posted-by-bot.com")])
    own._unfreeze()
    own.from_user = User(id=BOT_ID, first_name="bot", is_bot=True)
    store.save_message(CHAT_ID, 5500, 3, {"posted-by-bot.com": "posted-by-bot.com"}, [], 1)
    command("on_archive", "/archive", reply_to=own, thread_id=3)
    assert bot.deleted == [5500] and bot.replies == ["Archived 1 link(s) and deleted the post."]


def test_archived_post_that_could_not_be_deleted_stays_out_of_the_live_data(command, posted, send, store, bot):
    bot.too_old.add(10)
    parts = [("url", "https://example.com/tool"), " and ", ("url", "b.com/x")]
    command("on_archive", "/archive", reply_to=posted(parts=parts), thread_id=3)
    # Someone edits the post before an admin deletes it by hand: no warning about itself, not tracked again.
    assert send(10, parts + [" (edited)"], thread_id=3, forum=True) == []
    assert not store.has_message(CHAT_ID, 10)
    assert send(11, [("url", "b.com/x")], thread_id=3, forum=True) == [
        f"{ARCHIVED_TEXT}\nhttps://b.com/x\narchived on {ARCHIVED_ON}: no reason given"
    ]  # an archived link, but not a repeat of the archived post


def test_archive_ignores_the_bots_own_replies_but_takes_its_own_posts(command, store, bot):
    me = User(id=BOT_ID, first_name="bot", is_bot=True)
    warning = post_message(20, [f"{REPEATED_TEXT}\n", ("url", f"{LINK}/3/10")])
    warning._unfreeze()
    warning.from_user = me
    command("on_archive", "/archive", reply_to=warning, thread_id=3)
    assert bot.replies == [ARCHIVE_OWN_REPLY_TEXT] and store.archived_links(CHAT_ID) == {} and bot.deleted == []
    assert bot.replies == ["That is one of my own replies, not a post, so there is nothing to archive."]

    own = post_message(21, [("url", "posted-by-bot.com")])  # sent with `links-watcher post`, so it is tracked
    own._unfreeze()
    own.from_user = me
    store.save_message(CHAT_ID, 21, 3, {"posted-by-bot.com": "posted-by-bot.com"}, [], 1)
    command("on_archive", "/archive", reply_to=own, thread_id=3)
    assert list(store.archived_links(CHAT_ID)) == ["posted-by-bot.com"] and bot.deleted == [21, 500]


# A second /archive on a post that is already archived (the bot could not delete it the first time).

ALREADY = (
    "This post's link is already archived (2026-12-11: out of date), but I can't delete it: "
    "Telegram won't let me delete posts older than 48 hours. Please delete it by hand."
)


def archived_rows(store):
    return store.db.execute("SELECT url_key, reason, archived_at FROM archived ORDER BY rowid").fetchall()


def bot_post(store, message_id=21):
    """A post sent with `links-watcher post`: written by the bot, and tracked."""
    own = post_message(message_id, [("url", "posted-by-bot.com")])
    own._unfreeze()
    own.from_user = User(id=BOT_ID, first_name="bot", is_bot=True)
    store.save_message(CHAT_ID, message_id, 3, {"posted-by-bot.com": "posted-by-bot.com"}, [], 1)
    return own


def test_archive_again_of_the_bots_own_post_says_it_is_archived_and_cannot_be_deleted(
    command, store, bot, monkeypatch, caplog
):
    from links_watcher import bot as bot_module

    own = bot_post(store, 4000)  # an id the fake bot does not take for one of its replies
    bot.too_old.add(4000)
    command("on_archive", "/archive out of date", reply_to=own, thread_id=3)
    assert not store.has_message(CHAT_ID, 4000)  # no rows left: it must not be taken for a reply of the bot
    bot.replies.clear()
    monkeypatch.setattr(bot_module.time, "time", lambda: DAY + 86400)
    with caplog.at_level("INFO", logger="links_watcher"):
        command("on_archive", "/archive another reason", reply_to=own, thread_id=3, message_id=501)
    assert bot.replies == [ALREADY] and bot.posts_deleted == []
    assert archived_rows(store) == [("posted-by-bot.com", "out of date", DAY)]  # no second record
    assert "/archive could not delete the post: message 4000" in caplog.text


def test_archive_again_of_a_persons_post_keeps_the_first_date_and_reason(command, posted, store, bot, monkeypatch):
    from links_watcher import bot as bot_module

    bot.too_old.add(10)
    post = posted()
    command("on_archive", "/archive", reply_to=post, thread_id=3)
    bot.replies.clear()
    monkeypatch.setattr(bot_module.time, "time", lambda: DAY + 86400)
    command("on_archive", "/archive a later reason", reply_to=post, thread_id=3, message_id=501)
    assert bot.replies == [
        "This post's links are already archived (2026-12-11), but I can't delete it: "
        "Telegram won't let me delete posts older than 48 hours. Please delete it by hand."
    ]
    assert archived_rows(store) == [("example.com/tool", "", DAY), ("b.com/x", "", DAY)]


def test_archive_again_deletes_the_post_and_the_command_when_telegram_now_allows_it(command, posted, store, bot):
    bot.too_old.add(10)
    post = posted()
    command("on_archive", "/archive gone", reply_to=post, thread_id=3)
    bot.replies.clear()
    bot.too_old.clear()
    command("on_archive", "/archive", reply_to=post, thread_id=3, message_id=501)
    assert bot.replies == [] and bot.posts_deleted == [10, 501]
    assert [row[1:] for row in archived_rows(store)] == [("gone", DAY)] * 2


def test_archive_again_without_the_delete_right_names_that_instead(command, posted, store, bot):
    bot.can_delete = False
    post = posted(parts=[("url", "a.com")])
    command("on_archive", "/archive", reply_to=post, thread_id=3)
    bot.replies.clear()
    command("on_archive", "/archive", reply_to=post, thread_id=3, message_id=501)
    assert bot.replies == [
        "This post's link is already archived (2026-12-11), but I can't delete it: "
        'I am missing the "Delete messages" admin right. Please delete it by hand.'
    ]


def test_archive_again_records_only_the_links_not_archived_yet(command, posted, store, bot, monkeypatch):
    from links_watcher import bot as bot_module

    bot.too_old.add(10)
    command("on_archive", "/archive first", reply_to=posted(parts=[("url", "a.com")]), thread_id=3)
    bot.replies.clear()
    monkeypatch.setattr(bot_module.time, "time", lambda: DAY + 86400)
    edited = post_message(10, [("url", "a.com"), " ", ("url", "b.com")])  # a link was added to the post since
    command("on_archive", "/archive second", reply_to=edited, thread_id=3, message_id=501)
    assert archived_rows(store) == [("a.com", "first", DAY), ("b.com", "second", DAY + 86400)]
    (reply,) = bot.replies
    assert reply.startswith("Archived 1 link(s), and the record is kept, but I could not delete the post")


def test_archive_of_a_post_whose_links_were_unarchived_records_them_again(command, posted, store, bot, monkeypatch):
    from links_watcher import bot as bot_module

    bot.too_old.add(10)
    post = posted(parts=[("url", "a.com")])
    command("on_archive", "/archive first", reply_to=post, thread_id=3)
    store.unarchive(CHAT_ID, "a.com", DAY + 1)
    monkeypatch.setattr(bot_module.time, "time", lambda: DAY + 86400)
    command("on_archive", "/archive second", reply_to=post, thread_id=3, message_id=501)
    assert [(r.reason, r.archived_at) for r in store.archived_links(CHAT_ID).values()] == [("second", DAY + 86400)]


@pytest.mark.parametrize(
    "case, logged",
    [
        ("not a reply", "/archive turned down (not a reply to a post): message 500"),
        ("no link", "/archive turned down (no link in the post): message 10"),
        ("own reply", "/archive turned down (one of my own replies): message 20"),
    ],
)
def test_archive_logs_why_it_was_turned_down_without_the_text(command, store, bot, caplog, case, logged):
    reply_to = None
    if case == "no link":
        reply_to = post_message(10, ["secret words"])
    elif case == "own reply":
        reply_to = post_message(20, ["secret words ", ("url", "a.com")])
        reply_to._unfreeze()
        reply_to.from_user = User(id=BOT_ID, first_name="bot", is_bot=True)
    with caplog.at_level("INFO", logger="links_watcher"):
        command("on_archive", "/archive", reply_to=reply_to, thread_id=3)
    assert logged in caplog.text and "secret" not in caplog.text


def test_archive_removes_the_warnings_that_hung_on_the_post(command, send, store, tg, bot):
    send(10, [("url", "a.com")], thread_id=3, forum=True)
    send(11, [("url", "a.com")], thread_id=3, forum=True)
    assert send(12, [("url", "a.com")], thread_id=3, forum=True) == [f"{REPEATED_TEXT}\n{LINK}/3/10"]
    warned_11 = store.get_warnings(CHAT_ID, 11)["link"].message_id
    warned_12 = store.get_warnings(CHAT_ID, 12)["link"].message_id
    command("on_archive", "/archive", reply_to=post_message(10, [("url", "a.com")]), thread_id=3)
    assert warned_11 in bot.deleted  # 11 is now the first copy: its warning goes
    assert bot.edits == [(warned_12, f"{REPEATED_TEXT}\n{LINK}/3/11")]  # 12 is re-pointed
    assert store.get_warnings(CHAT_ID, 11) == {}


# Later posts of an archived link.


@pytest.fixture
def archived(store):
    """archived(url, reason) records a link as archived on ARCHIVED_ON."""

    def _archived(url="https://example.com/tool", reason="out of date", message_id=5, when=DAY):
        store.archive_message(CHAT_ID, message_id, 3, {normalize_url(url): url}, reason, when, 1, "the post")

    return _archived


def archived_warning(url, reason="out of date"):
    return f"{ARCHIVED_TEXT}\n{url}\narchived on {ARCHIVED_ON}: {reason}"


def test_posting_an_archived_link_gets_a_warning_with_date_and_reason(send, archived):
    archived()
    assert send(20, [("url", "http://www.example.com/tool/?utm=1")], thread_id=7, forum=True) == [
        archived_warning("http://www.example.com/tool/?utm=1")
    ]


def test_archived_warning_without_a_reason(send, archived):
    archived(reason="")
    assert send(20, [("url", "example.com/tool")]) == [archived_warning("https://example.com/tool", "no reason given")]


def test_archived_link_is_not_flagged_in_general_or_an_ignored_topic(send, archived, store):
    archived()
    store.ignored_topics = frozenset({9})
    assert send(20, [("url", "example.com/tool")], forum=True) == []  # General
    assert send(21, [("url", "example.com/tool")], thread_id=9, forum=True) == []
    assert send(22, [("url", "example.com/tool")], thread_id=7, forum=True) != []


def test_archiving_respects_the_design_reference_namespace(send, archived):
    archived("https://example.com/#")
    assert send(20, [("url", "https://example.com/")]) == []  # the plain link is not archived
    assert send(21, [("url", "example.com"), "#"]) == [archived_warning("https://example.com#")]
    archived("plain.com", message_id=6)
    assert send(22, [("url", "plain.com/#")]) == []  # ...and the other way round


def test_archived_warning_coexists_with_the_other_warnings(send, archived):
    archived()
    send(19, [("url", "example.com/tool")], thread_id=3, forum=True)  # warned, and now a live copy
    replies = send(20, [("url", "example.com/tool"), " ", ("hashtag", "#fresh")], thread_id=7, forum=True)
    assert sorted(replies) == sorted(
        [f"{REPEATED_TEXT}\n{LINK}/3/19", NEW_HASHTAG_TEXT, archived_warning("https://example.com/tool")]
    )


def test_archived_warning_follows_edits_like_the_others(send, archived, tg, store):
    archived()
    archived("b.com/x", "spam", message_id=6)
    send(20, [("url", "example.com/tool")])
    (wid,) = tg.posted
    assert send(20, ["typo ", ("url", "example.com/tool")]) == [archived_warning("https://example.com/tool")]
    assert send(20, [("url", "example.com/tool"), " ", ("url", "b.com/x")]) == [
        archived_warning("https://example.com/tool") + "\nhttps://b.com/x\narchived on 2026-12-11: spam"
    ]
    assert list(tg.posted) == [wid]  # one reply, edited in place
    assert send(20, ["link removed"]) == [] and store.get_warnings(CHAT_ID, 20) == {}


def test_post_that_already_held_the_link_is_not_flagged_when_edited_later(send, archived):
    send(20, [("url", "example.com/tool")])  # another copy, posted before the link was archived
    archived()
    assert send(20, [("url", "example.com/tool"), " edited"]) == []


def test_deleting_posts_by_hand_never_erases_archive_records(command, posted, send, store, tg, bot):
    bot.too_old.add(10)
    command("on_archive", "/archive", reply_to=posted(), thread_id=3)  # the post stays: an admin deletes it by hand
    send(20, [("url", "example.com/tool")], thread_id=7, forum=True)  # warned
    tg.deleted.update({10, 20})
    asyncio.run(recheck(store, tg.responder(0), CHAT_ID, None, 0, forum=True))
    asyncio.run(sweep_all(store, tg.responder(0), CHAT_ID, None, forum=True))
    assert store.all_message_ids(CHAT_ID) == []
    assert list(store.archived_links(CHAT_ID)) == ["example.com/tool", "b.com/x"]


def test_archive_alone_does_not_make_a_database_look_fresh(store, archived):
    archived()
    assert not store.is_empty()


# /unarchive and /archived.


def test_unarchive_frees_the_link_but_keeps_the_record(command, archived, send, store, bot):
    archived()
    command("on_unarchive", "/unarchive www.example.com/tool/")
    assert bot.replies == ["No longer archived: https://www.example.com/tool/"]
    assert store.archived_links(CHAT_ID) == {}
    assert send(20, [("url", "example.com/tool")]) == []  # free to post again
    kept = store.db.execute("SELECT post_text, unarchived_at FROM archived").fetchall()
    assert kept == [("the post", DAY)]  # the archived post's text is not lost
    assert store.was_archived(CHAT_ID, 5)


def test_unarchive_updates_the_warnings_already_posted(command, archived, send, tg, bot):
    archived()
    archived("b.com/x", "spam", message_id=6)
    send(20, [("url", "example.com/tool")], thread_id=3, forum=True)
    send(21, [("url", "example.com/tool"), " ", ("url", "b.com/x")], thread_id=3, forum=True)

    async def edit(text, chat_id, message_id, **kwargs):  # the bot acts on the same fake Telegram
        tg.posted[message_id] = (tg.posted[message_id][0], text)

    async def delete(chat_id, message_id):
        del tg.posted[message_id]

    bot.edit_message_text, bot.delete_message = edit, delete
    command("on_unarchive", "/unarchive example.com/tool", thread_id=3)
    assert tg.warnings_for(20) == []  # retracted
    assert tg.warnings_for(21) == [
        f"{REPEATED_TEXT}\n{LINK}/3/20",  # untouched: it is still a second copy
        f"{ARCHIVED_TEXT}\nhttps://b.com/x\narchived on {ARCHIVED_ON}: spam",
    ]


def test_unarchive_reports_each_link(command, archived, bot):
    archived()
    command("on_unarchive", "/unarchive example.com/tool other.com/x mailto:me@x.com")
    assert bot.replies == [
        "No longer archived: https://example.com/tool\nNot archived: https://other.com/x\nNot a link: mailto:me@x.com"
    ]


def test_unarchive_respects_the_design_reference_namespace(command, archived, store, bot):
    archived("https://example.com/#")
    command("on_unarchive", "/unarchive example.com")
    assert bot.replies == ["Not archived: https://example.com"] and len(store.archived_links(CHAT_ID)) == 1
    command("on_unarchive", "/unarchive example.com#")
    assert store.archived_links(CHAT_ID) == {}


def test_unarchive_needs_a_link_and_an_admin(command, archived, store, bot):
    archived()
    command("on_unarchive", "/unarchive")
    command("on_unarchive", "/unarchive example.com/tool", user_id=MEMBER)
    assert bot.replies == [UNARCHIVE_USAGE_TEXT, ADMINS_ONLY_TEXT]
    assert len(store.archived_links(CHAT_ID)) == 1


def test_link_can_be_archived_again_after_unarchive(command, posted, archived, store, bot):
    archived(reason="first time")
    command("on_unarchive", "/unarchive example.com/tool")
    command("on_archive", "/archive second time", reply_to=posted(), thread_id=3)
    assert store.archived_links(CHAT_ID)["example.com/tool"].reason == "second time"
    assert store.db.execute("SELECT COUNT(*) FROM archived WHERE url_key = 'example.com/tool'").fetchone() == (2,)


def test_archived_lists_each_link_with_date_and_reason(command, archived, bot):
    command("on_archived", "/archived", user_id=MEMBER)  # anyone may look
    assert bot.replies == [NO_ARCHIVED_TEXT]
    archived(when=DAY - 86400 * 40, reason="old   reason\nover two lines")
    archived("https://design.example/#", "", message_id=6)
    archived("gone.com", "freed again", message_id=7)
    command("on_unarchive", "/unarchive gone.com")
    bot.replies.clear()
    command("on_archived", "/archived", user_id=MEMBER)
    assert bot.replies == [
        "Archived links: 2\n\nhttps://example.com/tool\narchived on 2026-11-01: old reason over two lines"
        "\n\nhttps://design.example/#\narchived on 2026-12-11: no reason given"
    ]


def test_archived_shows_the_latest_record_of_a_link_archived_twice(command, archived, bot):
    archived(reason="first", when=DAY - 86400)
    archived(reason="second", message_id=6)
    command("on_archived", "/archived")
    assert bot.replies == [f"Archived links: 1\n\nhttps://example.com/tool\narchived on {ARCHIVED_ON}: second"]


def test_edited_command_is_not_taken_for_a_post(store, monkeypatch):
    from links_watcher import bot as bot_module

    handled = []

    async def fake_handle(store, responder, incoming, *, tier_topics):
        handled.append(incoming.message_id)

    monkeypatch.setattr(bot_module, "handle", fake_handle)
    context = SimpleNamespace(
        bot=None, bot_data={"store": store, "allowed_chats": set(), "seen_chats": set(), "lock": asyncio.Lock()}
    )
    for message_id, parts in (
        (1, [("bot_command", "/unarchive"), " ", ("url", "example.com")]),
        (2, [("bot_command", "/archive@links_watcher_bot"), " see ", ("url", "example.com")]),
        (3, [("bot_command", "/start"), " ", ("url", "example.com")]),  # not one of mine: an ordinary message
        (4, ["look: ", ("bot_command", "/archive"), " ", ("url", "example.com")]),
    ):
        asyncio.run(bot_module.on_message(SimpleNamespace(effective_message=make_message(message_id, parts)), context))
    assert handled == [3, 4]


# --- wiring: the background jobs and startup honour the rules above ------


def test_background_recheck_knows_whether_the_chat_has_topics(store, monkeypatch):
    from links_watcher import bot as bot_module

    seen = []

    async def fake_recheck(store, responder, chat_id, username, since, *, lock, pause, forum):
        seen.append((chat_id, username, forum))
        raise asyncio.CancelledError  # one round is enough

    async def get_chat(chat_id):
        return SimpleNamespace(username="grp", is_forum=True)

    monkeypatch.setattr(bot_module, "recheck", fake_recheck)
    app = SimpleNamespace(
        bot=SimpleNamespace(get_chat=get_chat),
        bot_data={"store": store, "lock": asyncio.Lock(), "allowed_chats": {CHAT_ID}},
    )
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(bot_module.recheck_loop(app, 0, 7))
    assert seen == [(CHAT_ID, "grp", True)]


def test_first_run_full_scan_knows_whether_the_chat_has_topics(store, monkeypatch):
    from links_watcher import bot as bot_module

    seen = []

    async def fake_sweep(store, responder, chat_id, username, *, pause, lock, forum):
        seen.append((chat_id, username, forum))
        return 1, 0

    async def get_chat(chat_id):
        return SimpleNamespace(username=None, is_forum=True)

    monkeypatch.setattr(bot_module, "sweep_all", fake_sweep)
    store.save_message(CHAT_ID, 10, 3, {"a.com": "a.com"}, [], 1)
    app = SimpleNamespace(bot=SimpleNamespace(get_chat=get_chat), bot_data={"store": store, "lock": asyncio.Lock()})
    asyncio.run(bot_module.initial_sweep(app))
    assert seen == [(CHAT_ID, None, True)]


def test_startup_reads_ignored_topics_and_upgrades_the_database(monkeypatch, tmp_path):
    from links_watcher import bot as bot_module

    db = str(tmp_path / "db.sqlite")
    old = Store(db)  # as an older version left it: the "#" dropped from the key
    old.save_message(CHAT_ID, 10, 3, {"example.com": "https://example.com/#"}, [], 1)
    old.close()
    built = {}

    def fake_build_app(token, store, allowed, *args, **kwargs):
        built.update(store=store, allowed=allowed)
        return SimpleNamespace(run_polling=lambda **kw: None)

    monkeypatch.setattr(bot_module, "build_app", fake_build_app)
    for name, value in {
        "BOT_TOKEN": "1:x", "DB_PATH": db, "ARCHIVE_DIR": str(tmp_path / "none"),
        "ALLOWED_CHAT_IDS": str(CHAT_ID), "IGNORED_TOPIC_IDS": "9, 24",
    }.items():
        monkeypatch.setenv(name, value)
    bot_module.main()
    store = built["store"]
    assert store.ignored_topics == {9, 24} and built["allowed"] == {CHAT_ID}
    assert store.message_links(CHAT_ID, 10) == ["example.com#"]
    store.close()


def test_startup_without_ignored_topics(monkeypatch, tmp_path):
    from links_watcher import bot as bot_module

    built = {}
    monkeypatch.setattr(
        bot_module, "build_app",
        lambda token, store, *a, **kw: built.update(store=store) or SimpleNamespace(run_polling=lambda **kw: None),
    )
    monkeypatch.setenv("BOT_TOKEN", "1:x")
    monkeypatch.setenv("DB_PATH", str(tmp_path / "db.sqlite"))
    monkeypatch.setenv("ARCHIVE_DIR", str(tmp_path / "none"))
    monkeypatch.delenv("IGNORED_TOPIC_IDS", raising=False)
    monkeypatch.delenv("ALLOWED_CHAT_IDS", raising=False)
    bot_module.main()
    assert built["store"].ignored_topics == frozenset()
    built["store"].close()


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


# --- /repeated_links -----------------------------------------------------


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


def test_repeated_links_leaves_out_general(send, fscan):
    send(10, [("url", "a.com")], thread_id=3, forum=True)
    send(11, [("url", "a.com")], forum=True)  # General
    send(12, [("url", "b.com")], thread_id=3, forum=True)
    send(13, [("url", "b.com")], thread_id=7, forum=True)
    send(14, [("url", "b.com")], forum=True)  # General
    assert fscan() == [f"Repeated links: 1\n\nb.com (2×)\n{LINK}/3/12\n{LINK}/7/13"]


def test_general_repeated_links_looks_only_in_general(send, fscan):
    send(10, [("url", "a.com")], thread_id=3, forum=True)
    send(11, [("url", "a.com")], forum=True)
    send(12, [("url", "b.com")], forum=True)
    send(13, [("url", "b.com")], forum=True)
    assert fscan(general=True) == [f"Repeated links in General: 1\n\nb.com (2×)\n{LINK}/12\n{LINK}/13"]


def test_general_repeated_links_nothing_repeated(send, fscan):
    send(10, [("url", "a.com")], thread_id=3, forum=True)
    send(11, [("url", "a.com")], forum=True)
    assert fscan(general=True) == [NO_GENERAL_REPEATS_TEXT]


def test_general_repeated_links_in_group_without_topics(send, store, tg):
    send(10, [("url", "a.com")])
    send(11, [("url", "a.com")])
    assert asyncio.run(scan_repeats(store, tg.responder(0), CHAT_ID, None, general=True)) == [NO_TOPICS_TEXT]


def test_scan_repeats_reports_progress_for_every_copy_it_checks(send, store, tg):
    send(10, [("url", "a.com")])
    send(11, [("url", "a.com")])
    send(12, [("url", "a.com"), " ", ("url", "b.com")])
    seen = []
    asyncio.run(
        scan_repeats(store, tg.responder(0), CHAT_ID, None, on_progress=lambda d, t: seen.append((d, t)))
    )
    assert seen == [(1, 3), (2, 3), (3, 3)]  # only the repeated link's copies, which is all it checks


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
    return lambda forum=True, mode="posts": asyncio.run(
        list_hashtags(store, tg.responder(0), CHAT_ID, None, forum=forum, mode=mode)
    )


@pytest.mark.parametrize("mode", ["counts", "posts", "urls"])
def test_hashtag_listings_name_the_tags_as_plain_words(send, tags, mode):
    """Telegram indexes "#word" in the bot's own replies too, which clutters a search for the tag."""
    send(10, [("hashtag", "#Design"), " ", ("url", "a.com")], thread_id=5, forum=True)
    send(11, [("hashtag", "#design"), " ", ("hashtag", "#تصميم"), " ", ("url", "b.com")], thread_id=7, forum=True)
    (reply,) = tags(mode=mode)
    assert "#" not in reply
    assert "\ndesign (2)" in reply and "\nتصميم (1)" in reply


def test_plain_tags_leaves_the_hash_of_a_link_alone():
    assert plain_tag("#design") == "design"
    assert plain_tags("see #design and #تصميم, or ##x") == "see design and تصميم, or x"
    for kept in ("example.com/page#part", "https://example.com/#/route", "https://example.com/#top", "a # b", "C#"):
        assert plain_tags(kept) == kept


def test_archive_reason_is_quoted_with_its_hashtags_as_plain_words(send, command, archived, bot, store):
    archived(reason="moved under #design, see example.com/list#new")
    plain = "moved under design, see example.com/list#new"
    assert send(20, [("url", "example.com/tool")], thread_id=7, forum=True) == [
        archived_warning("https://example.com/tool", plain)
    ]
    command("on_archived", "/archived", user_id=MEMBER)
    assert bot.replies == [f"Archived links: 1\n\nhttps://example.com/tool\narchived on {ARCHIVED_ON}: {plain}"]
    assert store.archived_links(CHAT_ID)["example.com/tool"].reason.count("#design") == 1  # kept as written


def test_hashtags_query_reports_progress_for_every_post_it_checks(send, store, tg):
    send(10, [("hashtag", "#a"), " ", ("url", "a.com")])
    send(11, [("hashtag", "#b")])
    seen = []
    asyncio.run(
        list_hashtags(
            store, tg.responder(0), CHAT_ID, None, mode="urls", on_progress=lambda d, t: seen.append((d, t))
        )
    )
    assert seen == [(1, 2), (2, 2)]


def test_hashtag_counts_does_no_checks_so_reports_nothing(send, store, tg):
    send(10, [("hashtag", "#a")])
    seen = []
    tg.checks.clear()
    asyncio.run(
        list_hashtags(
            store, tg.responder(0), CHAT_ID, None, mode="counts", on_progress=lambda d, t: seen.append((d, t))
        )
    )
    assert (seen, tg.checks) == ([], [])


def test_hashtags_none(send, tags):
    send(10, [("url", "a.com")], thread_id=5, forum=True)
    assert tags() == [NO_HASHTAGS_TEXT]


def test_hashtags_lists_each_tag_with_its_posts(send, tags):
    send(10, [("hashtag", "#Books")], thread_id=5, forum=True)
    send(11, [("hashtag", "#art"), " ", ("hashtag", "#books")], thread_id=7, forum=True)
    send(12, ["see ", ("hashtag", "#books"), " ", ("hashtag", "#chat")], forum=True)  # General: left out
    assert tags() == [
        "Hashtags: 2\n\n"
        f"art (1)\n{LINK}/7/11\n\n"
        f"books (2)\n{LINK}/5/10\n{LINK}/7/11"
    ]


def test_hashtags_without_links(send, tags):
    send(10, [("hashtag", "#Books")], thread_id=5, forum=True)
    send(11, [("hashtag", "#art"), " ", ("hashtag", "#books")], thread_id=7, forum=True)
    send(12, [("hashtag", "#chat")], forum=True)  # General: left out
    assert tags(mode="counts") == ["Hashtags: 2\n\nart (1)\nbooks (2)"]


def test_hashtags_without_links_splits_long_output(send, tags):
    for i in range(400):
        send(1000 + i, [("hashtag", f"#a_rather_long_tag_name_{i:03}")], thread_id=5, forum=True)
    chunks = tags(mode="counts")
    assert len(chunks) > 1
    assert all(len(c) <= MAX_REPLY_LEN for c in chunks)
    assert sum(c.count(" (1)") for c in chunks) == 400
    assert chunks[1].startswith("a_rather")  # no stray blank line at the top of a page


def test_hashtags_without_topics_lists_everything(send, tags):
    send(10, [("hashtag", "#a")])
    send(11, [("hashtag", "#a")])
    assert tags(forum=False) == [f"Hashtags: 1\n\na (2)\n{LINK}/10\n{LINK}/11"]


def test_hashtags_skips_and_forgets_deleted_posts(send, tags, tg, store):
    send(10, [("hashtag", "#a")], thread_id=5, forum=True)
    send(11, [("hashtag", "#a"), " ", ("hashtag", "#b")], thread_id=5, forum=True)
    tg.deleted.add(11)
    assert tags() == [f"Hashtags: 1\n\na (1)\n{LINK}/5/10"]
    assert store.message_hashtags(CHAT_ID, 11) == []


def test_hashtags_without_links_makes_no_existence_checks(send, tags, tg, store):
    send(10, [("hashtag", "#a")], thread_id=5, forum=True)
    send(11, [("hashtag", "#a")], thread_id=5, forum=True)
    tg.deleted.add(11)
    tg.checks.clear()
    assert tags(mode="counts") == ["Hashtags: 1\n\na (2)"]  # stored counts, as they are
    assert tg.checks == []
    assert store.message_hashtags(CHAT_ID, 11) == ["#a"]


def test_hashtags_splits_long_output(send, tags):
    for i in range(300):
        send(1000 + i, [("hashtag", f"#tag_number_{i:03}")], thread_id=5, forum=True)
    chunks = tags()
    assert len(chunks) > 1
    assert all(len(c) <= MAX_REPLY_LEN for c in chunks)
    assert sum(c.count(" (1)\n") for c in chunks) == 300


# --- /hashtag_links (the web links under each tag) -----------------------


def test_hashtag_links_lists_the_urls_in_the_posts(send, tags):
    send(10, [("hashtag", "#software"), " ", ("url", "code.visualstudio.com")], thread_id=5, forum=True)
    send(11, [("hashtag", "#tools"), " ", ("text_link", "a tool", "https://example.com/tool"),
              " ", ("url", "a.com/x")], thread_id=7, forum=True)
    send(12, [("hashtag", "#software"), " ", ("url", "https://github.com/neovim/neovim")],
         thread_id=7, forum=True)
    assert tags(mode="urls") == [
        "Hashtag links: 2\n\n"
        "software (2)\nhttps://code.visualstudio.com\nhttps://github.com/neovim/neovim\n\n"
        "tools (2)\nhttps://example.com/tool\nhttps://a.com/x"
    ]


def test_hashtag_links_does_not_list_post_links(send, tags):
    send(10, [("hashtag", "#software"), " ", ("url", "a.com")], thread_id=5, forum=True)
    assert tags(mode="urls") == ["Hashtag links: 1\n\nsoftware (1)\nhttps://a.com"]
    assert tags(mode="posts") == [f"Hashtags: 1\n\nsoftware (1)\n{LINK}/5/10"]


def test_hashtag_links_dedupes_a_link_repeated_under_one_tag(send, tags):
    send(10, [("hashtag", "#a"), " ", ("url", "a.com/x")], thread_id=5, forum=True)
    send(11, [("hashtag", "#a"), " ", ("url", "www.a.com/x?ref=1")], thread_id=7, forum=True)
    assert tags(mode="urls") == ["Hashtag links: 1\n\na (1)\nhttps://a.com/x"]


def test_hashtag_links_shared_by_several_tags_in_one_post(send, tags):
    send(10, [("hashtag", "#a"), " ", ("hashtag", "#b"), " ", ("url", "a.com")], thread_id=5, forum=True)
    assert tags(mode="urls") == [
        "Hashtag links: 2\n\na (1)\nhttps://a.com\n\nb (1)\nhttps://a.com"
    ]


def test_hashtag_links_skips_tags_without_urls(send, tags):
    send(10, [("hashtag", "#chat")], thread_id=5, forum=True)
    assert tags(mode="urls") == [NO_HASHTAG_LINKS_TEXT]
    send(11, [("hashtag", "#software"), " ", ("url", "a.com")], thread_id=5, forum=True)
    assert tags(mode="urls") == ["Hashtag links: 1\n\nsoftware (1)\nhttps://a.com"]


def test_hashtag_links_leaves_out_general(send, tags):
    send(10, [("hashtag", "#software"), " ", ("url", "a.com")], forum=True)  # General
    send(11, [("hashtag", "#tools"), " ", ("url", "b.com")], thread_id=5, forum=True)
    assert tags(mode="urls") == ["Hashtag links: 1\n\ntools (1)\nhttps://b.com"]
    assert tags(forum=False, mode="urls") == [
        "Hashtag links: 2\n\nsoftware (1)\nhttps://a.com\n\ntools (1)\nhttps://b.com"
    ]


def test_hashtag_links_skips_and_forgets_deleted_posts(send, tags, tg, store):
    send(10, [("hashtag", "#a"), " ", ("url", "a.com")], thread_id=5, forum=True)
    send(11, [("hashtag", "#a"), " ", ("url", "b.com")], thread_id=5, forum=True)
    tg.deleted.add(11)
    assert tags(mode="urls") == ["Hashtag links: 1\n\na (1)\nhttps://a.com"]
    assert store.message_links(CHAT_ID, 11) == []


def test_hashtag_links_splits_long_output(send, tags):
    for i in range(300):
        send(1000 + i, [("hashtag", f"#tag_number_{i:03}"), " ", ("url", f"site{i}.com/a")],
             thread_id=5, forum=True)
    chunks = tags(mode="urls")
    assert len(chunks) > 1
    assert all(len(c) <= MAX_REPLY_LEN for c in chunks)
    assert sum(c.count("https://site") for c in chunks) == 300


# --- /scan_everything ----------------------------------------------------


def test_sweep_all_checks_every_stored_post_and_forgets_deleted(send, tg, store):
    send(10, [("url", "a.com")])
    send(11, [("hashtag", "#x")])
    send(12, [("url", "b.com")])
    tg.deleted.add(11)
    tg.checks.clear()
    assert asyncio.run(sweep_all(store, tg.responder(0), CHAT_ID, None)) == (3, 1)
    assert tg.checks == [10, 11, 12]  # oldest first, every stored post
    assert store.all_message_ids(CHAT_ID) == [10, 12]


def test_sweep_all_on_empty_store(store, tg):
    assert asyncio.run(sweep_all(store, tg.responder(0), CHAT_ID, None)) == (0, 0)
    assert tg.checks == []


def test_sweep_all_reports_progress_after_every_post(send, store, tg):
    send(10, [("url", "a.com")])
    send(11, [("hashtag", "#x")])
    seen = []
    asyncio.run(
        sweep_all(store, tg.responder(0), CHAT_ID, None, on_progress=lambda d, t: seen.append((d, t)))
    )
    assert seen == [(1, 2), (2, 2)]


def test_scan_everything_reimports_then_sweeps(store, monkeypatch, tmp_path):
    from links_watcher import bot as bot_module

    calls = []

    def fake_import(store, directory, force=False):
        calls.append(("import", str(directory), force))
        return 2

    async def fake_sweep(
        store, responder, chat_id, username, *, pause=0.0, lock=None, on_progress=None, forum=False,
        skip_general=False,
    ):
        assert skip_general  # /scan_everything leaves General out
        calls.append(("sweep", chat_id, pause, lock is not None, forum))
        if on_progress is not None:
            on_progress(94, 94)
        return 94, 1

    async def fake_run_scan(responder, chat_id, scan, **kwargs):
        calls.append(("reply", await scan()))
        assert kwargs["detail"]() == "94/94 posts checked"

    monkeypatch.setattr(bot_module, "import_archive_dir", fake_import)
    monkeypatch.setattr(bot_module, "sweep_all", fake_sweep)
    monkeypatch.setattr(bot_module, "run_scan", fake_run_scan)
    context = SimpleNamespace(
        bot=None,
        bot_data={
            "store": store, "allowed_chats": set(), "seen_chats": set(),
            "lock": asyncio.Lock(), "archive_dir": str(tmp_path),
        },
    )
    update = SimpleNamespace(effective_message=make_message(1, [], forum=True))
    asyncio.run(bot_module.on_scan_everything(update, context))
    assert calls[0] == ("import", str(tmp_path), True)  # force: re-read exports already imported
    assert calls[1] == ("sweep", CHAT_ID, FULL_SCAN_PAUSE, True, True)
    assert calls[2][0] == "reply"
    assert "Exports re-read: 2" in calls[2][1][0]
    assert "Posts checked: 94" in calls[2][1][0]
    assert "deleted posts forgotten: 1" in calls[2][1][0]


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


def test_duration_formats_elapsed_time():
    assert [_duration(s) for s in (0, 45, 59)] == ["0s", "45s", "59s"]
    assert [_duration(s) for s in (60, 125, 3599)] == ["1m 00s", "2m 05s", "59m 59s"]
    assert [_duration(s) for s in (3600, 3900)] == ["1h 00m", "1h 05m"]


def test_run_scan_keeps_showing_progress_while_it_runs(tg):
    seen = []

    async def scan():
        await asyncio.sleep(0.05)
        seen.extend(tg.warnings_for(5))
        return ["done"]

    asyncio.run(run_scan(tg.responder(5), CHAT_ID, scan, detail=lambda: "3/10 posts checked", tick=0.01))
    assert seen[0].startswith(f"{SCANNING_TEXT} 3/10 posts checked · ")
    assert tg.warnings_for(5) == ["done"]


def test_run_scan_shows_elapsed_time_without_detail(tg):
    seen = []

    async def scan():
        await asyncio.sleep(0.05)
        seen.extend(tg.warnings_for(5))
        return ["done"]

    asyncio.run(run_scan(tg.responder(5), CHAT_ID, scan, tick=0.01))
    assert seen[0].startswith(f"{SCANNING_TEXT} 0s")


def test_run_scan_stops_updating_once_the_result_is_in(tg):
    async def scan():
        await asyncio.sleep(0.03)
        return ["result"]

    async def main():
        await run_scan(tg.responder(5), CHAT_ID, scan, tick=0.01)
        await asyncio.sleep(0.05)  # a stray tick now would overwrite the result

    asyncio.run(main())
    assert tg.warnings_for(5) == ["result"]


# --- misc ----------------------------------------------------------------
def test_help_lists_every_registered_command(store):
    app = build_app("1:x", store, set())
    registered = {c for h in app.handlers[0] if isinstance(h, CommandHandler) for c in h.commands}
    assert registered == {name for name, _ in COMMANDS}
    for name, description in COMMANDS:
        assert f"/{name} - {description}" in HELP_TEXT


def test_both_hashtag_link_commands_are_registered(store):
    app = build_app("1:x", store, set())
    handlers = {c: h.callback for h in app.handlers[0] if isinstance(h, CommandHandler) for c in h.commands}
    assert {"hashtag_links", "hashtag_channel_links"} <= handlers.keys()
    assert handlers["hashtag_links"] is not handlers["hashtag_channel_links"]


def test_hashtag_commands_use_their_own_listing_mode(store, monkeypatch):
    from links_watcher import bot as bot_module

    modes = []

    async def fake_list_hashtags(store, responder, chat_id, username, *, forum=False, mode="posts", **kwargs):
        modes.append(mode)
        return ["result"]

    async def fake_run_scan(responder, chat_id, scan, **kwargs):
        await scan()

    monkeypatch.setattr(bot_module, "list_hashtags", fake_list_hashtags)
    monkeypatch.setattr(bot_module, "run_scan", fake_run_scan)

    class FakeMessage:
        chat = make_message(1, []).chat

        async def reply_text(self, text, **kwargs):
            return SimpleNamespace(message_id=1)

    context = SimpleNamespace(
        bot=None,
        bot_data={"store": store, "allowed_chats": set(), "seen_chats": set(), "lock": asyncio.Lock()},
    )
    update = SimpleNamespace(effective_message=FakeMessage())
    asyncio.run(bot_module.on_hashtags(update, context))
    asyncio.run(bot_module.on_hashtag_links(update, context))
    asyncio.run(bot_module.on_hashtag_channel_links(update, context))
    assert modes == ["counts", "urls", "posts"]


def test_every_slow_command_tells_the_ticker_how_many_posts_were_checked(store, monkeypatch):
    from links_watcher import bot as bot_module

    details = []

    async def fake_scan_repeats(store, responder, chat_id, username, *, on_progress, **kwargs):
        on_progress(2, 5)
        return ["result"]

    async def fake_list_hashtags(store, responder, chat_id, username, *, on_progress, **kwargs):
        on_progress(3, 7)
        return ["result"]

    async def fake_run_scan(responder, chat_id, scan, **kwargs):
        await scan()
        details.append(kwargs["detail"]())

    monkeypatch.setattr(bot_module, "run_scan", fake_run_scan)
    monkeypatch.setattr(bot_module, "scan_repeats", fake_scan_repeats)
    monkeypatch.setattr(bot_module, "list_hashtags", fake_list_hashtags)

    class FakeMessage:
        chat = make_message(1, []).chat

        async def reply_text(self, text, **kwargs):
            return SimpleNamespace(message_id=1)

    context = SimpleNamespace(
        bot=None,
        bot_data={"store": store, "allowed_chats": set(), "seen_chats": set(), "lock": asyncio.Lock()},
    )
    update = SimpleNamespace(effective_message=FakeMessage())
    for handler in (
        bot_module.on_repeated_links,
        bot_module.on_general_repeated_links,
        bot_module.on_hashtag_links,
        bot_module.on_hashtag_channel_links,
    ):
        asyncio.run(handler(update, context))
    assert details == ["2/5 posts checked", "2/5 posts checked", "3/7 posts checked", "3/7 posts checked"]


def test_message_link_formats():
    assert message_link(CHAT_ID, "mygroup", MessageRef(5, 2)) == "https://t.me/mygroup/2/5"
    assert message_link(CHAT_ID, None, MessageRef(5)) == f"{LINK}/5"


def test_store_is_empty_only_on_a_fresh_database(store):
    assert store.is_empty()
    store.save_message(CHAT_ID, 1, None, {"a.com": "a.com"}, [], 0)
    assert not store.is_empty()


def test_store_all_message_ids_and_chat_ids(store):
    assert store.chat_ids() == []
    store.save_message(CHAT_ID, 10, None, {"a.com": "a.com"}, [], 0)
    store.save_message(CHAT_ID, 11, None, {}, ["#a"], 0)
    store.save_message(CHAT_ID, 12, None, {"a.com": "a.com"}, ["#a"], 0)
    store.save_message(-100999, 1, None, {}, ["#b"], 0)
    assert store.all_message_ids(CHAT_ID) == [10, 11, 12]
    assert store.chat_ids() == [CHAT_ID, -100999]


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


def test_responder_treats_empty_reaction_as_existing():
    class FakeBot:
        async def set_message_reaction(self, chat_id, message_id, reaction):
            raise BadRequest("Reaction_empty")

    msg = make_message(1, ["x"])
    assert asyncio.run(TelegramResponder(FakeBot(), msg).message_exists(CHAT_ID, 5)) is True


def test_responder_waits_out_flood_control(monkeypatch):
    from links_watcher import bot as bot_module

    waits = []

    async def no_sleep(seconds):
        waits.append(seconds)

    monkeypatch.setattr(bot_module.asyncio, "sleep", no_sleep)

    class FakeBot:
        def __init__(self):
            self.calls = 0

        async def set_message_reaction(self, chat_id, message_id, reaction):
            self.calls += 1
            if self.calls == 1:
                raise RetryAfter(40)
            return True

    bot = FakeBot()
    msg = make_message(1, ["x"])
    assert asyncio.run(TelegramResponder(bot, msg).message_exists(CHAT_ID, 5)) is True
    assert bot.calls == 2
    assert waits == [41]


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


# --- /scan_everything sent again while one is running ----------------------


class ScanBot(FakeBot):
    """A FakeBot whose existence checks take a moment, so that a scan can be caught in the middle."""

    def __init__(self, store):
        super().__init__(store)
        self.checks: list[int] = []
        self.gone: set[int] = set()

    async def set_message_reaction(self, chat_id, message_id, reaction):
        self.checks.append(message_id)
        await asyncio.sleep(0.01)
        if message_id in self.gone:
            raise BadRequest("Message to react not found")


@pytest.fixture
def scans(store, monkeypatch, tmp_path):
    """A chat with three stored posts, and start() to send /scan_everything as the bot would run it."""
    from links_watcher import bot as bot_module

    for message_id in (10, 11, 12):
        store.save_message(CHAT_ID, message_id, 101, {f"example.com/{message_id}": f"example.com/{message_id}"}, [], 1)
    monkeypatch.setattr(bot_module, "FULL_SCAN_PAUSE", 0)
    env = SimpleNamespace(bot=ScanBot(store), imports=0)

    def fake_import(store, directory, force=False):
        env.imports += 1
        return 1

    monkeypatch.setattr(bot_module, "import_archive_dir", fake_import)
    env.context = SimpleNamespace(
        bot=env.bot,
        bot_data={
            "store": store, "allowed_chats": set(), "seen_chats": set(),
            "lock": asyncio.Lock(), "archive_dir": str(tmp_path),
        },
    )

    async def reply_text(text, **kwargs):
        env.bot.next_id += 1
        env.bot.replies.append(text)
        return SimpleNamespace(message_id=env.bot.next_id)

    def start(forum=True):
        message = SimpleNamespace(
            message_id=500, text="/scan_everything", reply_text=reply_text,
            chat=Chat(id=CHAT_ID, type=Chat.SUPERGROUP, title="g", is_forum=forum),
        )
        update = SimpleNamespace(effective_message=message)
        return asyncio.create_task(bot_module.on_scan_everything(update, env.context))

    async def until(condition):
        while not condition():
            await asyncio.sleep(0.001)

    env.start, env.until = start, until
    return env


def test_scan_everything_sent_again_cancels_the_running_scan_and_starts_over(scans):
    bot = scans.bot

    async def go():
        first = scans.start()
        await scans.until(lambda: bot.checks == [10, 11])  # the first scan is half way
        second = scans.start()
        await asyncio.wait({first, second})
        return first, second

    first, second = asyncio.run(go())
    assert first.cancelled() and second.exception() is None
    # The first scan stopped where it was; the second went through every post from the beginning.
    assert bot.checks == [10, 11, 10, 11, 12] and scans.imports == 2
    assert bot.replies == [SCANNING_TEXT, SCANNING_TEXT]
    first_placeholder, second_placeholder = 5001, 5002
    assert [text for mid, text in bot.edits if mid == first_placeholder] == [SCAN_CANCELLED_TEXT]
    results = [text for mid, text in bot.edits if mid == second_placeholder]
    assert len(results) == 1 and results[0].startswith("Full scan done.") and "Posts checked: 3" in results[0]
    assert not scans.context.bot_data["lock"].locked()
    assert scans.context.bot_data["full_scans"][CHAT_ID] == set()


def test_scan_everything_triggered_repeatedly_leaves_exactly_one_scan(scans):
    bot = scans.bot

    async def go():
        tasks = [scans.start()]
        await scans.until(lambda: bot.checks)
        tasks += [scans.start(), scans.start(), scans.start()]  # three more, before anything can react
        await asyncio.sleep(0)
        assert len(scans.context.bot_data["full_scans"][CHAT_ID]) == 4
        await asyncio.wait(tasks)
        return tasks

    tasks = asyncio.run(go())
    assert [task.cancelled() for task in tasks] == [True, True, True, False]
    assert bot.checks == [10, 10, 11, 12]  # one check of the first scan, then one whole scan
    assert sum(text.startswith("Full scan done.") for _, text in bot.edits) == 1
    # Scans cancelled before they began never showed a progress message; the others were closed.
    assert bot.replies == [SCANNING_TEXT, SCANNING_TEXT]
    assert [text for mid, text in bot.edits if mid == 5001] == [SCAN_CANCELLED_TEXT]
    assert not scans.context.bot_data["lock"].locked()


def test_scan_everything_runs_again_normally_after_one_has_finished(scans):
    async def go():
        await scans.start()
        await scans.start()

    asyncio.run(go())
    assert scans.bot.checks == [10, 11, 12, 10, 11, 12]
    assert SCAN_CANCELLED_TEXT not in [text for _, text in scans.bot.edits]


def test_a_scan_cancelled_while_forgetting_a_post_finishes_that_post_first(scans, store):
    bot = scans.bot
    bot.gone.add(10)
    store.set_warning(CHAT_ID, 10, "hashtag", Warning(7001, NEW_HASHTAG_TEXT))
    deleting = asyncio.Event()
    real_delete = bot.delete_message

    async def slow_delete(chat_id, message_id):
        deleting.set()
        await asyncio.sleep(0.02)
        await real_delete(chat_id, message_id)

    bot.delete_message = slow_delete

    async def go():
        first = scans.start()
        await deleting.wait()  # post 10 is out of the database, its reply not yet out of the chat
        first.cancel()
        await asyncio.wait({first})
        return first

    first = asyncio.run(go())
    assert first.cancelled()
    assert bot.deleted == [7001]  # the reply was still removed: nothing is left half done
    assert not store.has_message(CHAT_ID, 10) and store.get_warnings(CHAT_ID, 10) == {}
    assert bot.checks == [10]  # and the scan went no further
    assert not scans.context.bot_data["lock"].locked()


def test_run_scan_cancelled_stops_the_progress_updates_and_says_so(tg):
    async def scan():
        await asyncio.sleep(10)
        return ["never"]

    async def go():
        task = asyncio.create_task(run_scan(tg.responder(5), CHAT_ID, scan, tick=0.005))
        await asyncio.sleep(0.03)
        task.cancel()
        await asyncio.wait({task})
        await asyncio.sleep(0.03)  # a ticker left running would overwrite the message again
        return task

    assert asyncio.run(go()).cancelled()
    assert tg.warnings_for(5) == [SCAN_CANCELLED_TEXT]


def test_scan_everything_does_not_block_the_bot_while_it_runs(store):
    app = build_app("123:abc", store, set())
    blocking = {
        next(iter(handler.commands)): handler.block
        for handler in app.handlers[0]
        if isinstance(handler, CommandHandler)
    }
    assert blocking.pop("scan_everything") is False  # or a second /scan_everything would wait for the first
    assert all(blocking.values())


def test_scan_everything_skips_general_and_says_so(scans, store):
    store.save_message(CHAT_ID, 20, None, {"example.com/20": "example.com/20"}, [], 1)  # in General
    store.save_message(CHAT_ID, 21, 1, {}, ["#chat"], 1)  # General again, stored with its topic id
    scans.bot.gone.add(20)  # deleted, but nothing looks: its link is compared with nothing anyway

    async def go():
        await scans.start()

    asyncio.run(go())
    assert scans.bot.checks == [10, 11, 12]  # only the posts in topics cost an existence check
    result = scans.bot.edits[-1][1]
    assert "Posts checked: 3; deleted posts forgotten: 0" in result
    assert "Skipped: 2 posts in General (use /general_repeated_links to check those)" in result
    assert "Now tracking: 5 posts" in result and store.has_message(CHAT_ID, 20)


def test_scan_everything_checks_everything_in_a_group_without_topics(scans, store):
    store.save_message(CHAT_ID, 20, None, {"example.com/20": "example.com/20"}, [], 1)

    async def go():
        await scans.start(forum=False)

    asyncio.run(go())
    assert scans.bot.checks == [10, 11, 12, 20]  # no topics, so no General to leave out
    assert "Skipped" not in scans.bot.edits[-1][1]


def test_sweep_all_checks_general_unless_told_to_skip_it(store, tg):
    store.save_message(CHAT_ID, 10, 101, {"a.com": "a.com"}, [], 1)
    store.save_message(CHAT_ID, 20, None, {"b.com": "b.com"}, [], 1)
    # The startup scan of a fresh database (and anything else that doesn't ask) still checks all.
    assert asyncio.run(sweep_all(store, tg.responder(0), CHAT_ID, None, forum=True)) == (2, 0)
    tg.checks.clear()
    assert asyncio.run(sweep_all(store, tg.responder(0), CHAT_ID, None, forum=True, skip_general=True)) == (1, 0)
    assert tg.checks == [10]


# --- commands sent in an ignored topic -----------------------------------
# Ignoring a topic hides its posts from the checks and the listings. It does not make the bot deaf
# there: a command typed in an ignored topic is answered in that topic like anywhere else.


def test_commands_sent_in_an_ignored_topic_are_still_answered(command, send, archived, store, bot):
    send(10, [("url", "a.com"), " ", ("hashtag", "#seen")], thread_id=24, forum=True)
    send(11, [("url", "a.com"), " ", ("hashtag", "#hidden")], thread_id=IGNORED, forum=True)
    archived()
    store.ignored_topics = frozenset({IGNORED})

    def answer(handler, text, **kw):
        bot.replies.clear()
        command(handler, text, thread_id=IGNORED, **kw)
        return bot.replies

    assert answer("on_help", "/help") == [HELP_TEXT]
    assert answer("on_hashtags", "/hashtags") == ["Hashtags: 1\n\nseen (1)"]  # the topic's own posts stay out
    assert answer("on_archived", "/archived", user_id=MEMBER) == [
        f"Archived links: 1\n\nhttps://example.com/tool\narchived on {ARCHIVED_ON}: out of date"
    ]
    assert answer("on_archive", "/archive") == [ARCHIVE_USAGE_TEXT]
    assert answer("on_unarchive", "/unarchive example.com/tool") == ["No longer archived: https://example.com/tool"]
    # The scanning commands answer with their placeholder, then the result.
    assert answer("on_repeated_links", "/repeated_links")[0].startswith(SCANNING_TEXT)
    assert answer("on_hashtag_links", "/hashtag_links")[0].startswith(SCANNING_TEXT)
