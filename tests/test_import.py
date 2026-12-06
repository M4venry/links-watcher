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
