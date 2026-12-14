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
    s.migrate_chat(-1, -100)
    assert s.is_enabled(-100) and not s.is_enabled(-1)
    assert len(s.fetch_messages(-100, Range(count=9, label=""))) == 1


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
    d2 = s.update_draft(d.id, "t2", "b2", [])
    assert (d2.title, d2.labels, d2.status) == ("t2", [], "pending")
    s.mark_created(d.id, "https://x")
    assert s.get_draft(d.id).status == "created"
    assert s.job_material(job) == "material"


def test_prune():
    s = make()
    s.enable_chat(-1, "g")
    s.add_message(-1, ChatLine(1, 10, "u", None, "old"))
    s.add_message(-1, ChatLine(2, 1000, "u", None, "new"))
    s.add_inbox(10, "u", "old")
    assert s.prune(500) >= 2
    assert [line.text for line in s.fetch_messages(-1, Range(count=9, label=""))] == ["new"]
