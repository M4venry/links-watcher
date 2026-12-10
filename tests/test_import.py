import json

from links_watcher.import_export import import_archive_dir, import_export, main
from links_watcher.store import MessageRef, Store

CHAT_ID = -1001234567890

EXPORT = {
    "name": "My group",
    "type": "private_supergroup",
    "id": 1234567890,
    "messages": [
        {"id": -999996356, "type": "service", "action": "create_group", "text": "", "text_entities": []},
        {"id": 1, "type": "service", "action": "topic_created", "title": "Reading"},
        {
            "id": 2,
            "type": "message",
            "date_unixtime": "1700000000",
            "reply_to_message_id": 1,
            "text_entities": [
                {"type": "plain", "text": "see "},
                {"type": "link", "text": "https://example.com/post"},
                {"type": "hashtag", "text": "#Books"},
            ],
        },
        {
            "id": 3,
            "type": "message",
            "reply_to_message_id": 2,
            "text_entities": [{"type": "text_link", "text": "here", "href": "https://other.com/x"}],
        },
        # quote-reply with explicit peer: may cross topics, so topic is unknown
        {
            "id": 4,
            "type": "message",
            "reply_to_message_id": 2,
            "reply_to_peer_id": "channel1234567890",
            "text_entities": [{"type": "link", "text": "quoted.com"}],
        },
        {"id": 5, "type": "message", "text_entities": [{"type": "link", "text": "general.com"}]},
        {"id": 6, "type": "message", "text_entities": [{"type": "plain", "text": "no links"}]},
    ],
}


def test_import_records_links_hashtags_and_topics():
    store = Store(":memory:")
    chat_id, count = import_export(store, EXPORT)
    assert (chat_id, count) == (CHAT_ID, 4)
    assert store.link_candidates(CHAT_ID, "example.com/post", 99) == [MessageRef(2, 1)]
    assert store.link_candidates(CHAT_ID, "other.com/x", 99) == [MessageRef(3, 1)]  # 3 -> 2 -> root 1
    assert store.link_candidates(CHAT_ID, "quoted.com", 99) == [MessageRef(4, None)]
    assert store.link_candidates(CHAT_ID, "general.com", 99) == [MessageRef(5, None)]
    assert store.hashtag_candidates(CHAT_ID, "#books", 99) == [MessageRef(2, 1)]


def test_import_does_not_override_live_data():
    store = Store(":memory:")
    # the bot saw message 2 live, after it was edited to a different link
    store.save_message(CHAT_ID, 2, 1, {"edited.com": "edited.com"}, [], 0)
    import_export(store, EXPORT)
    assert store.link_candidates(CHAT_ID, "example.com/post", 99) == []
    assert store.link_candidates(CHAT_ID, "edited.com", 99) == [MessageRef(2, 1)]


def test_archive_dir_imports_each_file_once(tmp_path):
    folder = tmp_path / "archive" / "ChatExport_2026-11-02"
    folder.mkdir(parents=True)
    (folder / "result.json").write_text(json.dumps(EXPORT), encoding="utf-8")
    store = Store(str(tmp_path / "db.sqlite"))
    assert import_archive_dir(store, tmp_path / "archive") == 1
    assert import_archive_dir(store, tmp_path / "archive") == 0
    assert store.stats(CHAT_ID) == (4, 1)


def test_archive_dir_force_rebuilds_lost_posts(tmp_path):
    folder = tmp_path / "archive" / "ChatExport_2026-11-02"
    folder.mkdir(parents=True)
    (folder / "result.json").write_text(json.dumps(EXPORT), encoding="utf-8")
    store = Store(str(tmp_path / "db.sqlite"))
    assert import_archive_dir(store, tmp_path / "archive") == 1
    store.purge_message(CHAT_ID, 2)  # e.g. a lost database row
    assert import_archive_dir(store, tmp_path / "archive") == 0  # file already imported: skipped
    assert store.link_candidates(CHAT_ID, "example.com/post", 99) == []
    assert import_archive_dir(store, tmp_path / "archive", force=True) == 1
    assert store.link_candidates(CHAT_ID, "example.com/post", 99) == [MessageRef(2, 1)]


def test_missing_archive_dir_is_fine(tmp_path):
    assert import_archive_dir(Store(":memory:"), tmp_path / "nope") == 0


def test_cli(tmp_path, capsys):
    export = tmp_path / "result.json"
    export.write_text(json.dumps(EXPORT), encoding="utf-8")
    db = str(tmp_path / "db.sqlite")
    main([str(export), "--db", db])
    main([str(export), "--db", db])
    assert "already imported" in capsys.readouterr().out
    main([str(tmp_path), "--db", db, "--force"])
    assert Store(db).stats(CHAT_ID) == (4, 1)


# --- design references ("#"-marked links) --------------------------------

MARKED_EXPORT = {
    "name": "My group",
    "type": "private_supergroup",
    "id": 1234567890,
    "messages": [
        {"id": 1, "type": "service", "action": "topic_created", "title": "Design"},
        {
            "id": 2,
            "type": "message",
            "reply_to_message_id": 1,
            "text_entities": [
                # the mark inside the link ("/#"), then outside it ("site.com#"): both are how Telegram splits them
                {"type": "link", "text": "https://inside.com/#"},
                {"type": "plain", "text": " and "},
                {"type": "link", "text": "https://outside.com"},
                {"type": "plain", "text": "# but not "},
                {"type": "link", "text": "plain.com"},
                {"type": "plain", "text": " "},
                {"type": "hashtag", "text": "#design"},
                {"type": "plain", "text": " or "},
                {"type": "link", "text": "https://fragment.com/#top"},
            ],
        },
    ],
}


def test_import_recognises_design_references():
    store = Store(":memory:")
    import_export(store, MARKED_EXPORT)
    assert store.message_links(CHAT_ID, 2) == ["inside.com#", "outside.com#", "plain.com", "fragment.com"]
    assert store.message_hashtags(CHAT_ID, 2) == ["#design"]


def write_export(tmp_path, data, name="ChatExport_1"):
    folder = tmp_path / "archive" / name
    folder.mkdir(parents=True)
    (folder / "result.json").write_text(json.dumps(data), encoding="utf-8")
    return tmp_path / "archive"


def test_first_read_of_an_export_restores_marks_the_bot_never_stored(tmp_path):
    # Seen live by an older version: Telegram left the "#" outside the link, so it was dropped.
    store = Store(":memory:")
    store.save_message(CHAT_ID, 2, 1, {"outside.com": "https://outside.com", "plain.com": "plain.com"}, ["#live"], 5)
    assert import_archive_dir(store, write_export(tmp_path, MARKED_EXPORT)) == 1
    assert store.message_links(CHAT_ID, 2) == ["outside.com#", "plain.com"]  # nothing else is touched
    assert store.message_hashtags(CHAT_ID, 2) == ["#live"]
    assert store.db.execute("SELECT raw_url FROM links WHERE url_key = 'outside.com#'").fetchone() == (
        "https://outside.com#",
    )


def test_rereading_an_export_does_not_restore_marks(tmp_path):
    store = Store(":memory:")
    archive = write_export(tmp_path, MARKED_EXPORT)
    import_archive_dir(store, archive)
    # Since then the message was edited, live, to drop the mark: that is newer than the export.
    store.save_message(CHAT_ID, 2, 1, {"outside.com": "https://outside.com"}, [], 5)
    assert import_archive_dir(store, archive, force=True) == 1  # what /scan_everything does
    assert store.message_links(CHAT_ID, 2) == ["outside.com"]


# --- archived posts (/archive) --------------------------------------------


def test_reimport_neither_resurrects_an_archived_post_nor_drops_its_record(tmp_path):
    folder = tmp_path / "archive" / "ChatExport_2026-11-02"
    folder.mkdir(parents=True)
    (folder / "result.json").write_text(json.dumps(EXPORT), encoding="utf-8")
    store = Store(str(tmp_path / "db.sqlite"))
    assert import_archive_dir(store, tmp_path / "archive") == 1
    # /archive on message 2: its links are recorded, the post leaves the live data.
    store.archive_message(
        CHAT_ID, 2, 1, {"example.com/post": "https://example.com/post"}, "outdated", 1_797_000_000, 1_700_000_000, "see"
    )
    store.purge_message(CHAT_ID, 2)
    store.purge_message(CHAT_ID, 3)  # and a row that was simply lost
    # /scan_everything re-reads every export, and so does a fresh import of the same file.
    assert import_archive_dir(store, tmp_path / "archive", force=True) == 1
    assert import_export(store, EXPORT) == (CHAT_ID, 0)  # nothing more to bring back
    assert store.link_candidates(CHAT_ID, "example.com/post", 99) == []  # not back among the live posts
    assert store.hashtag_candidates(CHAT_ID, "#books", 99) == []
    assert store.link_candidates(CHAT_ID, "other.com/x", 99) == [MessageRef(3, 1)]  # the lost one is rebuilt
    (record,) = store.archived_links(CHAT_ID).values()
    assert (record.key, record.reason, record.message_id) == ("example.com/post", "outdated", 2)


def test_unarchiving_does_not_bring_the_deleted_post_back_on_reimport():
    store = Store(":memory:")
    store.archive_message(CHAT_ID, 2, 1, {"example.com/post": "https://example.com/post"}, "", 2, 1, "see")
    assert store.unarchive(CHAT_ID, "example.com/post", 3) == 1
    import_export(store, EXPORT)
    assert store.link_candidates(CHAT_ID, "example.com/post", 99) == []  # the post itself is still gone
    assert store.archived_links(CHAT_ID) == {}  # and the link is free


def test_new_database_seeded_from_exports_keeps_nothing_archived(tmp_path):
    store = Store(":memory:")
    import_export(store, EXPORT)
    assert store.archived_links(CHAT_ID) == {} and not store.was_archived(CHAT_ID, 2)
