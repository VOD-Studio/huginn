"""Exercise votes through Telegram, including authorization changes and stale cards."""

import asyncio

import pytest

from huginn.votes import Votes


@pytest.mark.parametrize("chat", [{"chat_users": "71,72", "admins": 73}], indirect=True)
def test_rank_dedup_toggle_and_close(chat):
    async def run():
        async with chat.app:
            await chat.send("/vote DNS  缓存", -10, user=71, topic=9)
            first = chat.messages[-1]
            assert first["message_thread_id"] == 9
            await chat.send("/vote ＤＮＳ 缓存", -10, user=72, topic=9)
            assert chat.messages[-1]["reply_markup"] == first["reply_markup"]
            await chat.send("/vote 导入规则", -10, user=72, topic=9)
            second = chat.messages[-1]
            await chat.click(second, user=71)
            assert "1 票" in chat.calls["editMessageText"][-1].parameters["text"]
            await chat.click(second, user=72)
            assert "2 票" in chat.calls["editMessageText"][-1].parameters["text"]
            await chat.send("/rank", -10, topic=9)
            board = chat.messages[-1]
            assert board["text"].count("DNS 缓存") == 1
            assert board["text"].index("导入规则") < board["text"].index("DNS 缓存")
            await chat.click(board, user=71)
            opened = chat.calls["editMessageText"][-1].parameters
            assert "导入规则" in opened["text"] and "2 票" in opened["text"]
            await chat.click({**board, "text": opened["text"], "reply_markup": opened["reply_markup"]}, user=71)
            assert "撤回" in chat.calls["answerCallbackQuery"][-1].parameters["text"]
            await chat.send("/vote close 2", -10, user=71, topic=9)
            assert "只有发起人" in chat.sent[-1]["text"]
            await chat.send("/vote close #2", -10, user=73, topic=9)
            assert "已结束 · 1 票" in chat.sent[-1]["text"]
            await chat.send("/vote close 1", -10, user=71, topic=9)
            assert "已结束" in chat.sent[-1]["text"]
            await chat.send("/vote 导入规则", -10, user=71, topic=9)
            await chat.click(second, user=72)
            assert "已结束" in chat.calls["answerCallbackQuery"][-1].parameters["text"]
            await chat.send("/vote list", -10, topic=9)
            assert "0 票 · 导入规则" in chat.sent[-1]["text"]
            assert "DNS 缓存" not in chat.sent[-1]["text"]
    asyncio.run(run())


@pytest.mark.parametrize("chat", ["71"], indirect=True)
def test_vote_scope_forged_callbacks_and_revocation(chat):
    async def run():
        async with chat.app:
            await chat.send("/vote 话题需求", -10, topic=5)
            card = chat.messages[-1]
            await chat.click({**card, "message_thread_id": 6}, user=71)
            await chat.click({**card, "chat": {"id": -11, "type": "supergroup"}}, user=71)
            await chat.send("/vote 另一项", -10, topic=5)
            await chat.click(card, data=chat.messages[-1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"])
            await chat.click(card, user=71, data="vote:toggle:" + "9" * 40)
            await chat.click(card, user=74)
            chat.bot.access.users.remove(71)
            await chat.click(card, user=71)
            assert not chat.calls["editMessageText"]
            assert "没有权限" in chat.calls["answerCallbackQuery"][-1].parameters["text"]
            await chat.send("/vote close 1", -10, topic=6)
            assert "话题需求" not in chat.sent[-1]["text"]
            for group, topic in ((-10, 6), (-10, None), (-11, 5), (None, None)):
                await chat.send("/rank", group, topic=topic)
                assert "话题需求" not in chat.sent[-1]["text"]
            await chat.send("/rank", -10, topic=5)
            assert "0 票 · 话题需求" in chat.sent[-1]["text"]
            assert "0 票 · 另一项" in chat.sent[-1]["text"]
    asyncio.run(run())


@pytest.mark.parametrize("chat", ["71"], indirect=True)
def test_vote_bounds_pagination_and_reinitialization(chat):
    async def run():
        async with chat.app:
            await chat.send("/vote token=never-publish", -10)
            assert "never-publish" not in chat.sent[-1]["text"]
            await chat.send("/vote " + "甲" * 121, -10)
            assert "120" in chat.sent[-1]["text"]
            for n in range(10):
                await chat.send(f"/vote 功能{n}", -10, user=71 if n < 5 else 42)
            card = chat.messages[-1]
            await chat.click(card, user=71)
            await chat.send("/vote 超额", -10, user=71)
            assert "最多" in chat.sent[-1]["text"]
            chat.bot.votes = Votes(chat.bot.cfg, chat.bot.groups, chat.bot.access.users)
            await chat.send("/rank", -10)
            board = chat.messages[-1]
            assert "1 票 · 功能9" in board["text"] and "功能8" not in board["text"]
            await chat.click(board, data=board["reply_markup"]["inline_keyboard"][-1][0]["callback_data"])
            page = chat.calls["editMessageText"][-1].parameters["text"]
            assert "功能8" in page and "功能9" not in page and "超额" not in page
    asyncio.run(run())
