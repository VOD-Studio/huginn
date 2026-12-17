"""Exercise Telegram's real update filters and reply routing without contacting either API."""

import asyncio
import itertools
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram import Update
from telegram.request import HTTPXRequest

from huginn.app import Conversation, Huginn
from huginn.config import Config
from huginn.llm import Summarizer
from huginn.spec import Range
from huginn.store import Store

OWNER = 42
BOT = {"id": 999, "is_bot": True, "first_name": "Huginn", "username": "HuginnBot"}
FORWARD = {"type": "user", "date": 100, "sender_user": {"id": OWNER, "is_bot": False, "first_name": "Owner"}}


def response(text):
    return SimpleNamespace(status="completed", output_text=text)


@pytest.fixture
def chat(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "999:fake")
    monkeypatch.setenv("TELEGRAM_OWNER_ID", str(OWNER))
    monkeypatch.setenv("OPENAI_API_KEY", "fake")
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    sent, errors = [], []
    ids = itertools.count(1000)

    async def request(self, url, method, request_data=None, **kw):
        api = url.rsplit("/", 1)[-1]
        if api == "getMe":
            result = BOT
        elif api == "sendMessage":
            data = request_data.parameters
            sent.append(data)
            result = {"message_id": next(ids), "date": 200, "chat": {"id": data["chat_id"], "type": "private"},
                      "from": BOT, "text": data["text"]}
        else:
            assert api in {"sendChatAction", "setMessageReaction"}
            result = True
        return 200, json.dumps({"ok": True, "result": result}).encode()

    monkeypatch.setattr(HTTPXRequest, "do_request", request)
    cfg = Config.from_env()
    create = AsyncMock(return_value=response("回答"))
    llm = Summarizer(cfg, client=SimpleNamespace(responses=SimpleNamespace(create=create)))
    bot = Huginn(cfg, store=Store(":memory:"), llm=llm)
    app = bot.build()

    async def capture_error(update, context):
        errors.append(context.error)

    app.add_error_handler(capture_error)

    async def send(text, group=None, *, user=OWNER, topic=None, reply=None, mention=None, edit=False, **extra):
        chat = {"id": group or user, "type": "supergroup" if group else "private"}
        sender = {"id": user, "first_name": "User", "is_bot": False}
        mid = next(ids)
        msg = {"message_id": mid, "date": 200, "chat": chat, "from": sender, "text": text, **extra}
        if text.startswith("/"):
            msg["entities"] = [{"type": "bot_command", "offset": 0, "length": len(text.split()[0])}]
        elif mention:
            offset = len(text[:text.index(mention)].encode("utf-16-le")) // 2
            msg["entities"] = [{"type": "mention", "offset": offset, "length": len(mention)}]
        if reply:
            msg["reply_to_message"] = {"message_id": reply, "date": 150, "chat": chat, "from": BOT, "text": "old"}
        if topic:
            msg.update(is_topic_message=True, message_thread_id=topic)
        update = Update.de_json({"update_id": mid, "edited_message" if edit else "message": msg}, app.bot)
        await app.process_update(update)
        if errors:
            raise errors[0]
        return mid

    yield SimpleNamespace(app=app, bot=bot, send=send, sent=sent, create=create)
    bot.store.close()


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
            assert not chat.sent and not chat.create.await_count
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
                "日常消息", "@HuginnBot hi", "[转发] @HuginnBot hi", "@HuginnBot2 hi", "话题根消息"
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
