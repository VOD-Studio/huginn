import sqlite3

from huginn.spec import Range
from huginn.store import Store
from huginn.transcript import ChatLine


def make():
    return Store(":memory:")


def test_chat_lifecycle_and_fetch():
    s = make()
    assert not s.is_enabled(-1)
    s.enable_chat(-1, "群")
    assert s.is_enabled(-1)
    for i in range(1, 6):
        s.add_message(-1, ChatLine(i, 100 * i, "u", None, f"m{i}"), thread_id=7 if i % 2 else None)
    got = s.fetch_messages(-1, Range(count=3, label=""))
    assert [line.message_id for line in got] == [3, 4, 5]
    assert [line.message_id for line in s.fetch_messages(-1, Range(count=99, label="", since=250))] == [3, 4, 5]
    assert [line.message_id for line in s.fetch_messages(-1, Range(count=99, label="", from_message_id=4))] == [4, 5]
    assert [line.message_id for line in s.fetch_messages(-1, Range(count=99, label=""), thread_id=7)] == [1, 3, 5]
    # an edit replaces the stored text
    s.add_message(-1, ChatLine(5, 500, "u", None, "edited"))
    assert s.fetch_messages(-1, Range(count=1, label=""))[0].text == "edited"
    assert s.enabled_chats()[0].count == 5
    s.disable_chat(-1)
    assert s.enabled_chats() == []


def test_migrate():
    s = make()
    s.enable_chat(-1, "old")
    s.add_message(-1, ChatLine(1, 1, "u", None, "hi"))
    d = s.add_draft(s.add_job("src", "mat"), "t", "b", [], tg_chat_id=-1, tg_thread_id=7, creator_id=9)
    s.set_draft_message(d.id, 88)
    s.migrate_chat(-1, -100)
    assert s.is_enabled(-100) and not s.is_enabled(-1)
    assert len(s.fetch_messages(-100, Range(count=9, label=""))) == 1
    assert s.draft_by_message(88, tg_chat_id=-1) is None
    migrated = s.draft_by_message(88, tg_chat_id=-100)
    assert migrated is not None and migrated.tg_chat_id == -100 and migrated.tg_thread_id == 7 and migrated.creator_id == 9


def test_inbox_clear_up_to():
    s = make()
    a = s.add_inbox(10, "u", "a")
    s.add_inbox(5, "v", "b")
    assert [line.text for line in s.inbox()] == ["b", "a"]
    s.add_inbox(20, "u", "late")
    assert s.clear_inbox(a + 1) == 2
    assert [line.text for line in s.inbox()] == ["late"]


def test_draft_transitions():
    s = make()
    job = s.add_job("src", "material")
    d = s.add_draft(job, "t", "b", ["bug"])
    assert d.status == "pending" and d.labels == ["bug"]
    assert s.transition(d.id, "pending", "creating")
    assert not s.transition(d.id, "pending", "creating")
    assert s.reset_stuck_drafts() == 1
    s.set_draft_message(d.id, 55)
    assert s.draft_by_message(55).id == d.id
    assert s.draft_by_message(55, tg_chat_id=42, include_legacy=True).id == d.id
    assert s.draft_by_message(55, tg_chat_id=99, include_legacy=False) is None
    g = s.add_draft(job, "gt", "gb", [], tg_chat_id=-1, tg_thread_id=3, creator_id=77)
    s.set_draft_message(g.id, 55)
    assert s.draft_by_message(55, tg_chat_id=-1).id == g.id
    assert s.draft_by_message(55, tg_chat_id=-2) is None
    d2 = s.update_draft(d.id, "t2", "b2", [])
    assert (d2.title, d2.labels, d2.status) == ("t2", [], "pending")
    s.mark_created(d.id, "https://x")
    assert s.get_draft(d.id).status == "created"
    assert s.job_material(job) == "material"


def test_issue_ownership_survives_pruning_and_restart(tmp_path):
    path = tmp_path / "store.db"
    url = "https://github.com/team/project/issues/1"
    s = Store(path)
    try:
        job = s.add_job("src", "material")
        draft = s.add_draft(job, "t", "b", [], tg_chat_id=42, creator_id=7)
        s.mark_created(draft.id, url)
        assert s.owns_issue(7, url)
        assert not s.owns_issue(42, url)
        assert not s.owns_issue(7, "https://github.com/team/other/issues/1")
        unknown = s.add_draft(job, "t", "b", [], tg_chat_id=42)
        s.mark_created(unknown.id, url + "2")
        assert not s.owns_issue(42, url + "2")
        s.db.execute("UPDATE jobs SET created_at = 1")
        s.prune(2)
        assert s.get_draft(draft.id) is None
    finally:
        s.close()

    s = Store(path)
    try:
        assert s.owns_issue(7, url)
        assert not s.owns_issue(42, url)
    finally:
        s.close()


def test_migrates_only_created_issues_with_known_creators(tmp_path):
    path = tmp_path / "legacy.db"
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE drafts (
            id INTEGER PRIMARY KEY, tg_message_id INTEGER, tg_chat_id INTEGER, creator_id INTEGER,
            status TEXT, issue_url TEXT
        );
        INSERT INTO drafts VALUES
            (1, 10, 42, 7, 'created', 'https://x/1'),
            (2, 11, 42, NULL, 'created', 'https://x/2'),
            (3, 12, 42, 7, 'edited', 'https://x/3'),
            (4, 13, 42, 7, 'pending', 'https://x/4');
        """
    )
    conn.close()

    s = Store(path)
    try:
        assert s.owns_issue(7, "https://x/1")
        assert not s.owns_issue(42, "https://x/1")
        assert not s.owns_issue(42, "https://x/2")
        assert not s.owns_issue(7, "https://x/3")
        assert not s.owns_issue(7, "https://x/4")
    finally:
        s.close()


def test_prune():
    s = make()
    s.enable_chat(-1, "g")
    s.add_message(-1, ChatLine(1, 10, "u", None, "old"))
    s.add_message(-1, ChatLine(2, 1000, "u", None, "new"))
    s.add_inbox(10, "u", "old")
    assert s.prune(500) >= 2
    assert [line.text for line in s.fetch_messages(-1, Range(count=9, label=""))] == ["new"]


def test_migrates_legacy_schema_and_persists_image_refs(tmp_path):
    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE chats (chat_id INTEGER PRIMARY KEY, title TEXT NOT NULL DEFAULT '', enabled INTEGER NOT NULL DEFAULT 1, added_at INTEGER NOT NULL);
        CREATE TABLE messages (chat_id INTEGER NOT NULL, message_id INTEGER NOT NULL, thread_id INTEGER, date INTEGER NOT NULL, sender_key TEXT NOT NULL, reply_to INTEGER, text TEXT NOT NULL, PRIMARY KEY (chat_id, message_id));
        CREATE TABLE inbox (id INTEGER PRIMARY KEY AUTOINCREMENT, date INTEGER NOT NULL, sender_key TEXT NOT NULL, text TEXT NOT NULL);
        CREATE TABLE jobs (id INTEGER PRIMARY KEY AUTOINCREMENT, created_at INTEGER NOT NULL, source TEXT NOT NULL, material TEXT NOT NULL);
        CREATE TABLE drafts (id INTEGER PRIMARY KEY AUTOINCREMENT, job_id INTEGER NOT NULL REFERENCES jobs (id) ON DELETE CASCADE, created_at INTEGER NOT NULL, title TEXT NOT NULL, body TEXT NOT NULL, labels TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending', issue_url TEXT, tg_message_id INTEGER);
        INSERT INTO chats VALUES (-1, '旧群', 1, 1);
        INSERT INTO messages VALUES (-1, 1, NULL, 100, 'u1', NULL, '旧消息');
        INSERT INTO inbox (date, sender_key, text) VALUES (100, 'u1', '旧转发');
        INSERT INTO jobs (created_at, source, material) VALUES (100, 'src', 'old-mat');
        INSERT INTO drafts (job_id, created_at, title, body, labels, tg_message_id) VALUES (1, 100, '旧草稿', '正文', '["bug"]', 501);
        """
    )
    conn.close()

    store = Store(db_path)
    try:
        old = store.fetch_messages(-1, Range(count=10, label=""))
        assert old == [ChatLine(1, 100, "u1", None, "旧消息", None)]
        assert store.inbox() == [ChatLine(1, 100, "u1", None, "旧转发", None)]
        assert store.job_images(1) == []
        legacy_draft = store.draft_by_message(501, tg_chat_id=42, include_legacy=True)
        assert legacy_draft is not None and legacy_draft.title == "旧草稿" and legacy_draft.tg_chat_id is None
        assert store.draft_by_message(501, tg_chat_id=99, include_legacy=False) is None

        store.add_message(-1, ChatLine(2, 200, "u2", 1, "[图片] 截图", "fid-2"))
        assert store.fetch_messages(-1, Range(count=10, label=""))[-1].image_file_id == "fid-2"
        store.add_inbox(200, "u2", "[图片]", "fid-in")
        assert store.inbox()[-1].image_file_id == "fid-in"
        job_id = store.add_job("src", "mat", [(2, "fid-2")])
        assert store.job_images(job_id) == [(2, "fid-2")]
    finally:
        store.close()
