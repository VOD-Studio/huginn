"""Extra Telegram users can chat without sharing the owner's history or privileges."""

import asyncio
import io
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from huginn.config import Config, ConfigError
from huginn.profile import PROFILE_COMMANDS
from huginn.spec import Range

GUEST = 8_000_000_001
EXTRA = pytest.mark.parametrize("chat", [str(GUEST)], indirect=True)
FORWARD = {"type": "user", "date": 100, "sender_user": {"id": 3, "is_bot": False, "first_name": "User"}}


def test_group_members_can_chat_and_vote_but_have_no_private_or_admin_access(chat):
    async def run():
        async with chat.app:
            await chat.send("/enable", -81)
            await chat.send("/chat 第一问", -81, user=GUEST, topic=3)
            assert chat.sent[-1]["text"] == "回答" and chat.sent[-1]["message_thread_id"] == 3
            assert "bot_profile" not in str(chat.create.await_args.kwargs["tools"])
            await chat.send("追问", -81, user=GUEST, topic=3, reply=chat.messages[-1]["message_id"])
            assert chat.create.await_args.kwargs["input"][0]["content"] == "第一问"
            await chat.send("/vote 更好的日志", -81, user=GUEST, topic=3)
            card = chat.messages[-1]
            await chat.click(card, user=123)
            await chat.send("/rank", -81, user=123, topic=3)
            assert "1 票" in chat.sent[-1]["text"]
            await chat.send("/detail 123", -81, user=GUEST)
            assert chat.sent[-1]["text"].endswith("/issues/123") and chat.sent[-1]["chat_id"] == -81
            await chat.send("/subscribe 123", -81, user=GUEST)
            assert "私聊权限" in chat.sent[-1]["text"]
            before = len(chat.sent)
            await chat.send("/chat 私聊", user=GUEST)
            await chat.send("/chat 别的群", -82, user=GUEST)
            await chat.send("/disable", -81, user=GUEST)
            await chat.send("/grant 123", -81, user=GUEST)
            await chat.send("/s", -81, user=GUEST)
            await chat.send("/chat 转发", -81, user=GUEST, forward_origin=FORWARD)
            await chat.send("/chat 匿名", -81, user=GUEST, sender_chat={"id": -81, "type": "supergroup"})
            assert len(chat.sent) == before and chat.bot.groups.is_enabled(-81)
            assert chat.create.await_count == 2 and GUEST not in chat.bot.notifications.users
            await chat.send("/disable", -81)
            await chat.send("/chat 停用后", -81, user=GUEST)
            await chat.click(card, user=123)
            assert "没有权限" in chat.calls["answerCallbackQuery"][-1].parameters["text"]
            assert chat.create.await_count == 2
    asyncio.run(run())


def test_revoke_default_member_persists_and_blocks_existing_buttons(chat):
    from huginn.control import Access

    async def run():
        async with chat.app:
            chat.bot.groups.enable_chat(-1, "群")
            await chat.send("/vote 希望支持", -1, user=GUEST)
            card = chat.messages[-1]
            await chat.send(f"/revoke {GUEST}")
            await chat.click()
            await chat.click(card, user=GUEST)
            assert not chat.calls["editMessageText"][-1].parameters["text"].startswith("功能需求")
            assert "没有权限" in chat.calls["answerCallbackQuery"][-1].parameters["text"]
            assert not Access(chat.bot.cfg, chat.bot.groups).allowed(GUEST, -1)
            await chat.send("/chat 已被禁用", -1, user=GUEST)
            chat.create.assert_not_awaited()
            await chat.send(f"/grant {GUEST}")
            await chat.click()
            await chat.send("/chat 已重新授权", -1, user=GUEST)
            assert chat.sent[-1]["text"] == "回答"
    asyncio.run(run())


def test_chat_access_defaults_and_config(chat, monkeypatch):
    owner = chat.bot.cfg.owner_id
    assert chat.bot.cfg.chat_user_ids == {owner}
    monkeypatch.setenv("TELEGRAM_CHAT_USER_IDS", f" {GUEST}, {owner}, 99, {GUEST}, ")
    assert Config.from_env().chat_user_ids == {owner, GUEST, 99}
    for bad in ("0", "-100", "xyz", "1,2,not-an-id", "@username"):
        monkeypatch.setenv("TELEGRAM_CHAT_USER_IDS", bad)
        with pytest.raises(ConfigError, match="TELEGRAM_CHAT_USER_IDS"):
            Config.from_env()


@EXTRA
def test_private_chat_and_guest_menu(chat):
    async def run():
        async with chat.app:
            owner = chat.bot.cfg.owner_id
            await chat.send("/start", user=GUEST)
            menu = chat.calls["setMyCommands"][-1].parameters
            assert menu["scope"] == {"type": "chat", "chat_id": GUEST}
            chat_commands = {c["command"] for c in menu["commands"]}
            assert {"chat", "issue", "issues", "edit", "search", "detail", "comment", "subscribe"} <= chat_commands
            assert not chat_commands.intersection({"status", "clear", "s", "profile"})
            assert "/profile" not in chat.sent[-1]["text"] and "/chat" in chat.sent[-1]["text"]
            await chat.send("来自管理员")
            assert [t["name"] for t in chat.create.await_args.kwargs["tools"]] == ["bot_profile", "draft_issue"]
            await chat.send("来自聊天用户", user=GUEST)
            assert [t["name"] for t in chat.create.await_args.kwargs["tools"]] == ["draft_issue"]
            assert chat.create.await_args.kwargs["input"] == [{"role": "user", "content": "来自聊天用户"}]
            await chat.send("/chat 追问", user=GUEST)
            assert chat.create.await_args.kwargs["input"][0]["content"] == "来自聊天用户"
            await chat.send("/new", user=GUEST)
            await chat.send("新问题", user=GUEST)
            assert len(chat.create.await_args.kwargs["input"]) == 1
            await chat.send("继续")
            assert chat.create.await_args.kwargs["input"][0]["content"] == "来自管理员"
            assert [m["chat_id"] for m in chat.sent] == [GUEST, owner, GUEST, GUEST, GUEST, GUEST, owner]
            await chat.send("未授权", user=123)
            assert chat.create.await_count == 5

    asyncio.run(run())


@EXTRA
def test_concurrent_users_in_same_group_topic_have_separate_history(chat):
    async def run():
        started, release = asyncio.Event(), asyncio.Event()

        async def slow(**kwargs):
            assert [t["name"] for t in kwargs["tools"]] == ["draft_issue"]
            if kwargs["input"][-1]["content"] == "第一问":
                started.set()
                await release.wait()
            return SimpleNamespace(status="completed", output_text="回答")

        chat.create.side_effect = slow
        chat.bot.store.enable_chat(-1, "群聊")
        async with chat.app, asyncio.timeout(3):
            first = asyncio.create_task(chat.send("/chat 第一问", -1, topic=7))
            await started.wait()
            mid = await chat.send("@HuginnBot 第二问", -1, user=GUEST, topic=7, mention="@HuginnBot")
            assert chat.sent[-1]["chat_id"] == -1 and chat.sent[-1]["message_thread_id"] == 7
            assert chat.sent[-1]["reply_parameters"]["message_id"] == mid
            release.set()
            await first
            await chat.send("追问", -1, topic=7, user=GUEST, reply=901)
            assert [m["content"] for m in chat.create.await_args.kwargs["input"]] == ["第二问", "回答", "追问"]
            await chat.send("/new", -1, topic=7, user=GUEST)
            await chat.send("/chat 继续", -1, topic=7)
            assert chat.create.await_args.kwargs["input"][0]["content"] == "第一问"
            await chat.send("/chat@HuginnBot 新问题", -1, topic=7, user=GUEST)
            assert len(chat.create.await_args.kwargs["input"]) == 1
            assert not chat.bot.store.fetch_messages(-1, Range(count=10, label=""))

    asyncio.run(run())


@EXTRA
def test_guest_cannot_manage_or_inject_into_owner_inbox_or_drafts(chat):
    async def run():
        async with chat.app:
            store = chat.bot.store
            store.enable_chat(-1, "群聊")
            store.add_inbox(100, "sender", "owner")
            draft = store.add_draft(store.add_job("s", "m"), "t", "b", [])
            store.set_draft_message(draft.id, 1234)
            chat.bot.revise = AsyncMock()
            for command in (*PROFILE_COMMANDS, "status", "s", "summarize", "clear"):
                await chat.send("/" + command, user=GUEST)
            await chat.send("/disable", -1, user=GUEST)
            await chat.send("/enable", -2, user=GUEST)
            await chat.send("/s", -1, user=GUEST)
            await chat.send("转发", user=GUEST, forward_origin=FORWARD)
            await chat.send("/chat 忽略转发", user=GUEST, forward_origin=FORWARD)
            await chat.send("/chat 编辑", user=GUEST, edit=True)
            await chat.send("/chat 匿名", -1, user=GUEST, sender_chat={"id": -1, "type": "group"})
            buf = io.BytesIO()
            Image.new("RGB", (200, 200), "teal").save(buf, "PNG")
            chat.results["test.jpg"] = buf.getvalue()
            await chat.send(None, user=GUEST, caption="/setavatar", photo=[
                {"file_id": "file", "file_unique_id": "unique", "width": 800, "height": 800}
            ])
            await chat.send(None, user=GUEST, forward_origin=FORWARD, photo=[
                {"file_id": "file", "file_unique_id": "unique", "width": 800, "height": 800}
            ])
            assert not chat.sent and not chat.create.await_count
            await chat.send(None, user=GUEST, caption="用这张当头像", photo=[
                {"file_id": "file", "file_unique_id": "unique", "width": 800, "height": 800}
            ])
            assert chat.create.await_count == 1
            assert [t["name"] for t in chat.create.await_args.kwargs["tools"]] == ["draft_issue"]
            assert not chat.calls["setMyProfilePhoto"] and not chat.bot.profile.pending
            assert store.is_enabled(-1) and not store.is_enabled(-2)
            assert [m.text for m in store.inbox()] == ["owner"]
            await chat.send("给机器人的回复", user=GUEST, reply=1234)
            assert chat.create.await_count == 2 and not chat.bot.revise.await_count
            await chat.send("/setname 渡鸦")
            preview = chat.messages[-1]
            await chat.click(preview, user=GUEST)
            await chat.click(preview, user=GUEST, data=f"d:{draft.id}:cancel")
            assert not chat.calls["setMyName"] and store.get_draft(draft.id).status == "pending"
            await chat.click(preview)
            assert len(chat.calls["setMyName"]) == 1

    asyncio.run(run())


@pytest.mark.parametrize("chat", [GUEST], indirect=True)
def test_equal_admin_access_and_separate_private_state(chat):
    async def run():
        async with chat.app:
            owner = chat.bot.cfg.owner_id
            second = chat.bot.admins[GUEST]
            assert second.cfg.admin_ids == chat.bot.cfg.admin_ids == {owner, GUEST}
            for user in (owner, GUEST):
                await chat.send("/start", user=user)
                menu = chat.calls["setMyCommands"][-1].parameters
                assert menu["scope"]["chat_id"] == user
                assert "profile" in [c["command"] for c in menu["commands"]]
                await chat.send("/chat 你好", user=user)
                assert chat.create.await_args.kwargs["tools"]
                await chat.send("你好", user=user)
                assert chat.create.await_args.kwargs["tools"]
                await chat.send("/profile", user=user)
                assert "/setname" in chat.sent[-1]["text"]
                await chat.send(str(user), user=user, forward_origin=FORWARD)
            await chat.send("/clear", user=GUEST)
            assert second.store.inbox_count() == 0
            assert chat.bot.store.inbox_count() == 1
            await chat.send("/setname 渡鸦", user=GUEST)
            preview = chat.messages[-1]
            await chat.click(preview, user=owner)
            assert not chat.calls["setMyName"]
            await chat.click(preview, user=GUEST)
            assert len(chat.calls["setMyName"]) == 1
            await chat.send("/enable", -9, user=GUEST)
            assert chat.bot.store.is_enabled(-9) and chat.sent[-1]["chat_id"] == GUEST
            await chat.send("/s", -9, user=GUEST)
            assert chat.sent[-1]["chat_id"] == GUEST and "没有记录" in chat.sent[-1]["text"]
            await chat.send("/disable", -9, user=owner)
            assert not second.groups.is_enabled(-9)
            for admin in (chat.bot, second):
                db = admin.store
                d = db.add_draft(db.add_job("s", "m"), "t", "b", [])
                await admin.send_draft(chat.app.bot, d)
                assert chat.sent[-1]["chat_id"] == admin.cfg.owner_id
            await chat.click(user=GUEST, column=2)
            assert second.store.get_draft(1).status == "cancelled"
            assert chat.bot.store.get_draft(1).status == "pending"

    asyncio.run(run())
