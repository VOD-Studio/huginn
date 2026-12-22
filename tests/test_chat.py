"""Exercise Telegram's real update filters and reply routing without contacting either API."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from huginn.app import Conversation
from huginn.spec import Range

OWNER = 42
FORWARD = {"type": "user", "date": 100, "sender_user": {"id": OWNER, "is_bot": False, "first_name": "Owner"}}


def response(text):
    return SimpleNamespace(status="completed", output_text=text)


def test_only_owner_can_chat_or_reset(chat):
    async def run():
        async with chat.app:
            await chat.send("私聊")
            await chat.send("/chat 群聊", -1)
            for group in (None, -1):
                await chat.send("你好", group, user=123)
                await chat.send("/chat 问题", group, user=123)
                await chat.send("/new", group, user=123)
                await chat.send("追问", group, user=123, reply=9)
                await chat.send("@HuginnBot 你好", group, user=123, mention="@HuginnBot")
                await chat.send("/chat 转发", group, user=123, forward_origin=FORWARD)
                await chat.send("/chat 编辑", group, edit=True)
            anonymous = {"id": -1, "type": "supergroup"}
            await chat.send("/chat 匿名", -1, sender_chat=anonymous)
            await chat.send("匿名", -1, reply=9, sender_chat=anonymous)
            assert chat.create.await_count == len(chat.sent) == 2
            assert chat.bot.store.inbox_count() == 0
            await chat.send("继续")
            assert chat.create.await_args.kwargs["input"][0]["content"] == "私聊"
            await chat.send("继续", -1, reply=9)
            assert chat.create.await_args.kwargs["input"][0]["content"] == "群聊"

    asyncio.run(run())


def test_private_chat_redaction_draft_and_forward_routing(chat):
    async def run():
        async with chat.app:
            chat.create.return_value = response("回答 8.8.4.4")
            await chat.send("你好 8.8.8.8")
            assert chat.sent[0]["chat_id"] == OWNER
            assert chat.sent[0]["text"] == "回答 [IP]"
            assert chat.bot.store.inbox_count() == 0
            await chat.send("/chat@HuginnBot 补充\n  代码", reply=9)
            params = chat.create.await_args.kwargs
            assert params["store"] is False and "text" not in params
            assert params["input"] == [
                {"role": "user", "content": "你好 [IP]"},
                {"role": "assistant", "content": "回答 [IP]"},
                {"role": "user", "content": "补充\n  代码"},
            ]
            await chat.send("转发内容", forward_origin=FORWARD)
            await chat.send("/new", forward_origin=FORWARD)
            assert [line.text for line in chat.bot.store.inbox()] == ["转发内容", "/new"]
            job = chat.bot.store.add_job("s", "m")
            draft = chat.bot.store.add_draft(job, "标题", "正文", [])
            chat.bot.store.set_draft_message(draft.id, 7)
            chat.bot.revise = AsyncMock()
            await chat.send("改标题", reply=7)
            chat.bot.revise.assert_awaited_once_with(chat.app.bot, draft.id, "改标题")
            assert chat.create.await_count == 2
            await chat.send("继续")
            assert len(chat.create.await_args.kwargs["input"]) == 5
            await chat.send("/new")
            await chat.send("重新开始")
            assert chat.create.await_args.kwargs["input"] == [{"role": "user", "content": "重新开始"}]
            assert chat.bot.store.inbox_count() == 2

    asyncio.run(run())


def test_group_triggers_recording_and_topic_isolation(chat):
    async def run():
        async with chat.app:
            chat.bot.store.enable_chat(-1, "群聊")
            await chat.send("日常消息", -1)
            await chat.send("@HuginnBot hi", -1, user=123, mention="@HuginnBot")
            await chat.send("@HuginnBot hi", -1, forward_origin=FORWARD, mention="@HuginnBot")
            await chat.send("@HuginnBot hi", -1, edit=True, mention="@HuginnBot")
            await chat.send("@HuginnBot2 hi", -1, mention="@HuginnBot2")
            await chat.send("话题根消息", -1, topic=11, reply=11)
            await chat.send("/chat@OtherBot 你好", -1)
            assert len(chat.sent) == chat.create.await_count == 1
            assert chat.create.await_args.kwargs["input"][0]["content"] == "hi"
            mid = await chat.send("👋 @huginnbot", -1, topic=11, mention="@huginnbot")
            assert chat.sent[-1]["chat_id"] == -1 and chat.sent[-1]["message_thread_id"] == 11
            assert chat.sent[-1]["reply_parameters"]["message_id"] == mid
            assert chat.create.await_args.kwargs["input"] == [{"role": "user", "content": "👋"}]
            await chat.send("/chat 另一个话题", -1, topic=12)
            await chat.send("/chat 另一个群", -2, topic=11)
            await chat.send("私聊")
            for call in chat.create.await_args_list:
                assert len(call.kwargs["input"]) == 1
            await chat.send("/new", -1, topic=12)
            await chat.send("追问", -1, topic=11, reply=99)
            assert [m["content"] for m in chat.create.await_args.kwargs["input"]] == ["👋", "回答", "追问"]
            await chat.send("/chat 再问", -1, topic=12)
            assert len(chat.create.await_args.kwargs["input"]) == 1
            recorded = chat.bot.store.fetch_messages(-1, Range(count=20, label=""))
            assert [m.text for m in recorded] == [
                "日常消息", "[转发] @HuginnBot hi", "@HuginnBot2 hi", "话题根消息"
            ]

    asyncio.run(run())


def test_empty_question_failure_and_long_reply(chat):
    async def run():
        async with chat.app:
            await chat.send("/chat")
            await chat.send("@HuginnBot", -1, mention="@HuginnBot")
            assert len(chat.sent) == 2 and not chat.create.await_count
            chat.create.side_effect = [RuntimeError("private details"), response(" "), response("好" * 4000)]
            await chat.send("/chat 出错", -1)
            await chat.send("/chat 空回复", -1)
            assert all("请稍后再试" in m["text"] and "private" not in m["text"] for m in chat.sent[-2:])
            await chat.send("/chat 正常", -1)
            assert chat.create.await_args.kwargs["input"] == [{"role": "user", "content": "正常"}]
            assert "".join(m["text"] for m in chat.sent[-2:]) == "好" * 4000

    asyncio.run(run())


def test_concurrent_chat_is_ordered_per_conversation(chat):
    async def run():
        started, release = asyncio.Event(), asyncio.Event()

        async def slow_first(**kwargs):
            if kwargs["input"][-1]["content"] == "第一问":
                started.set()
                await release.wait()
            return response("回答")

        chat.create.side_effect = slow_first
        async with chat.app, asyncio.timeout(3):
            first = asyncio.create_task(chat.send("第一问"))
            await started.wait()
            second = asyncio.create_task(chat.send("第二问"))
            await chat.send("/chat 群里", -1)
            release.set()
            await asyncio.gather(first, second)
            assert [m["chat_id"] for m in chat.sent] == [-1, OWNER, OWNER]
            assert [m["content"] for m in chat.create.await_args.kwargs["input"]] == ["第一问", "回答", "第二问"]

    asyncio.run(run())


def test_conversation_bounds_complete_turns():
    session = Conversation()
    for i in range(15):
        session.remember(str(i), "a", 100)
    assert len(session.turns) == 12 and session.turns[0] == ("3", "a")
    session.remember("q", "a", 5)
    assert list(session.turns) == [("14", "a"), ("q", "a")]
