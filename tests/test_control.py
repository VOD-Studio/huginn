"""Exercise control commands through Telegram dispatch, including stale buttons."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from huginn.control import Access

GUEST = 8000000001


def test_reply_grant_confirm_revoke_and_stale_buttons(chat):
    async def run():
        async with chat.app:
            member = {"message_id": 10, "date": 10, "chat": {"id": -10, "type": "supergroup"},
                      "from": {"id": GUEST, "first_name": "User", "is_bot": False}, "text": "你好"}
            await chat.send("/grant", -10, reply_to_message=member)
            approval = chat.messages[-2]
            assert approval["chat"]["id"] == 42 and str(GUEST) in approval["text"]
            await chat.click(approval, user=GUEST)
            await chat.send("/chat 还不能用", -10, user=GUEST)
            chat.create.assert_not_called()
            await chat.click(approval)
            await chat.send("/chat 已获准", -10, user=GUEST)
            assert chat.sent[-1]["text"] == "回答"
            assert GUEST in Access(chat.bot.cfg, chat.bot.store).users
            await chat.send("/panel", user=GUEST)
            panel = chat.messages[-1]
            assert "全员用量" not in str(panel)
            await chat.click(panel, user=GUEST, data="ui:access")
            assert chat.messages[-1] is panel
            await chat.send(f"/revoke {GUEST}")
            await chat.click()
            await chat.click(approval)
            await chat.click(panel, user=GUEST, data="ui:usage:month")
            await chat.send("再问一下", user=GUEST)
            assert chat.create.await_count == 1
            assert GUEST not in Access(chat.bot.cfg, chat.bot.store).users
            assert GUEST not in chat.bot.notifications.users
            assert "没有权限" in chat.calls["answerCallbackQuery"][-1].parameters["text"]
    asyncio.run(run())


@pytest.mark.parametrize("chat", [{"admins": 77, "chat_users": GUEST}], indirect=True)
def test_panel_access_and_usage_isolation(chat):
    async def run():
        async with chat.app:
            chat.create.return_value.usage = {"input_tokens": 13, "output_tokens": 4}
            await chat.send("你好", user=GUEST)
            await chat.send("/usage today", user=GUEST)
            assert "Token 17" in chat.sent[-1]["text"]
            await chat.send("/usage team", user=GUEST)
            assert "Token 17" not in chat.sent[-1]["text"]
            await chat.send("/panel", user=77)
            panel = chat.messages[-1]
            await chat.click(panel, user=77, data="ui:team:month")
            assert f"用户 {GUEST}" in chat.sent[-1]["text"]
            await chat.click(panel, user=77, data="ui:access")
            assert str(GUEST) in chat.sent[-1]["text"]
            await chat.click(user=77, column=1)
            await chat.send(str(GUEST), user=77, reply=chat.messages[-1]["message_id"])
            await chat.click(user=77)
            assert GUEST not in Access(chat.bot.cfg, chat.bot.store).users
            await chat.send("/revoke 42", user=77)
            assert "不能修改" in chat.sent[-1]["text"]
            await chat.send("/usage")
            assert "暂无调用" in chat.sent[-1]["text"]
    asyncio.run(run())


def test_kb_panel_and_conversation_tool(chat):
    async def run():
        async with chat.app:
            await chat.send("/panel")
            await chat.click(data="ui:kb")
            await chat.send("未知配置", reply=chat.messages[-1]["message_id"])
            assert "没有足够" in chat.sent[-1]["text"]
            chat.create.assert_not_called()
            chat.bot.knowledge.ready = lambda: True
            chat.bot.knowledge.answer = AsyncMock(return_value="资料中的方法")
            chat.create.return_value.output = [SimpleNamespace(
                type="function_call", name="project_knowledge", arguments='{"question":"开启 TUN"}',
            )]
            await chat.send("如何打开 TUN？")
            assert chat.sent[-1]["text"] == "资料中的方法"
            chat.bot.knowledge.answer.assert_awaited_once_with(chat.bot.llm, "开启 TUN")
            await chat.send("/kb 订阅更新")
            chat.bot.knowledge.answer.assert_awaited_with(chat.bot.llm, "订阅更新")
    asyncio.run(run())


@pytest.mark.parametrize("chat", [str(GUEST)], indirect=True)
def test_release_destination_is_admin_only(chat):
    async def run():
        async with chat.app:
            chat.bot.github = SimpleNamespace(repo=chat.bot.cfg.github_repo)
            await chat.send("/enable", -88)
            await chat.send("/release on", -88, user=GUEST, topic=5)
            await chat.send("/release")
            assert "-88" not in chat.sent[-1]["text"]
            await chat.send("/release on", -88, topic=5)
            await chat.send("/release")
            assert "-88 · 话题 5" in chat.sent[-1]["text"]
            await chat.send("/release off", -88)
            await chat.send("/release")
            assert "-88" not in chat.sent[-1]["text"]
    asyncio.run(run())


def test_stop_during_stream_cancels_request_without_history(chat):
    async def run():
        started = asyncio.Event()
        closed = asyncio.Event()

        async def events():
            try:
                yield SimpleNamespace(type="response.output_text.delta", delta="尚未完成")
                started.set()
                await asyncio.Event().wait()
            finally:
                closed.set()

        async with chat.app:
            chat.create.return_value = events()
            async with asyncio.timeout(3):
                pending = asyncio.create_task(chat.send("未完成的问题"))
                await started.wait()
                await chat.send("/stop")
                await pending
            assert closed.is_set()
            assert chat.sent[-1]["text"] == "已停止生成。"
            chat.create.return_value = SimpleNamespace(status="completed", output_text="第二次回答")
            await chat.send("新问题")
            assert chat.create.await_args.kwargs["input"] == [{"role": "user", "content": "新问题"}]
    asyncio.run(run())
