import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram import CallbackQuery, Message

from huginn import streaming
from huginn.llm import IssueDraft, LLMError
from huginn.streaming import Streams, stream_response


def test_only_public_text_is_streamed_and_terminal_response_is_preserved():
    async def run():
        response = SimpleNamespace(status="completed", output=[SimpleNamespace(type="function_call")], usage=object())
        closed = asyncio.Event()

        async def events():
            try:
                yield SimpleNamespace(type="response.reasoning_summary_text.delta", delta="秘密")
                yield SimpleNamespace(type="response.output_text.delta", delta="公开")
                yield SimpleNamespace(type="response.function_call_arguments.delta", delta="凭据")
                yield SimpleNamespace(type="response.completed", response=response)
            finally:
                closed.set()

        emit = AsyncMock()
        create = AsyncMock(side_effect=[events(), response])
        client = SimpleNamespace(responses=SimpleNamespace(create=create))
        assert await stream_response(client, {"model": "chat"}, emit) is response
        assert closed.is_set()
        create.assert_awaited_once_with(model="chat", stream=True)
        assert await stream_response(client, {}, emit) is response
        emit.assert_awaited_once_with("公开")

    asyncio.run(run())


def test_truncated_stream_is_not_saved_as_an_answer(chat):
    async def events():
        yield SimpleNamespace(type="response.output_text.delta", delta="不能当作最终回答")

    async def run():
        async with chat.app:
            chat.create.return_value = events()
            await chat.send("问题")
            assert len(chat.sent) == 1 and "请稍后再试" in chat.sent[0]["text"]
            chat.create.return_value = SimpleNamespace(status="completed", output_text="正常回答")
            await chat.send("新问题")
            assert chat.create.await_args.kwargs["input"] == [{"role": "user", "content": "新问题"}]
            assert chat.sent[-1]["text"] == "正常回答" and "reply_markup" not in chat.sent[-1]

    asyncio.run(run())


def _question(chat, topic=5, user=42):
    return Message.de_json({
        "message_id": 12, "date": 200, "text": "问题", "chat": {"id": -1, "type": "supergroup"},
        "from": {"id": user, "first_name": "User", "is_bot": False},
        "message_thread_id": topic, "is_topic_message": True,
    }, chat.app.bot)


@pytest.fixture
def progress(monkeypatch):
    # Synchronize on actual Telegram calls rather than sleeping for the preview timer.
    monkeypatch.setattr(streaming, "_DELAY", 0)
    monkeypatch.setattr(streaming, "_EDIT_INTERVAL", 0.001)
    published = asyncio.Queue()
    reply, edit = Message.reply_text, Message.edit_text

    async def send(msg, text, **kwargs):
        result = await reply(msg, text, **kwargs)
        published.put_nowait(text)
        return result

    async def update(msg, text, **kwargs):
        result = await edit(msg, text, **kwargs)
        published.put_nowait(text)
        return result

    monkeypatch.setattr(Message, "reply_text", send)
    monkeypatch.setattr(Message, "edit_text", update)
    return published


def test_live_edits_mask_split_credentials_and_finalize_long_answer(chat, progress):
    async def run(emit):
        assert "思考" in await progress.get()
        await emit("先检查这个 sk-abcdefghij")
        first = await progress.get()
        assert "先检查" in first and "abcdefghij" not in first
        await emit("klmnopqrst 再检查 https://example.net/private")
        second = await progress.get()
        assert "[已打码]" in second and "example.net" not in second
        await emit("?token=secret 下一步")
        assert "[订阅链接]" in await progress.get()
        return "最终答案 sk-abcdefghijklmnopqrst " + "好" * 4000

    async def exercise():
        async with chat.app, asyncio.timeout(3):
            answer = await Streams().generate(_question(chat), 5, run)
            first, continuation = chat.sent
            assert first["reply_markup"]["inline_keyboard"][0][0]["callback_data"] == "stop"
            edits = [call.parameters for call in chat.calls["editMessageText"]]
            assert all("reply_markup" in edit for edit in edits[:-1])
            assert "reply_markup" not in edits[-1] and "reply_markup" not in continuation
            assert edits[-1]["text"] + continuation["text"] == answer == "最终答案 [已打码] " + "好" * 4000
            assert continuation["message_thread_id"] == first["message_thread_id"] == 5

    asyncio.run(exercise())


def test_stop_button_checks_user_and_message_and_closes_stream(chat, progress):
    async def exercise():
        closed = asyncio.Event()

        async def events():
            try:
                yield SimpleNamespace(type="response.output_text.delta", delta="生成中")
                await asyncio.Future()
            finally:
                closed.set()

        async with chat.app, asyncio.timeout(3):
            streams = Streams()
            client = SimpleNamespace(responses=SimpleNamespace(create=AsyncMock(return_value=events())))
            task = asyncio.create_task(streams.generate(_question(chat), 5, lambda emit: stream_response(client, {}, emit)))
            await progress.get()
            live = chat.messages[0]

            async def click(user, message):
                await streams.callback(CallbackQuery.de_json({
                    "id": "1", "chat_instance": "x", "data": "stop", "message": message,
                    "from": {"id": user, "first_name": "User", "is_bot": False},
                }, chat.app.bot))

            await click(7, live)
            await click(42, {**live, "message_id": 888})
            assert not streams.stop(42, -1, 6) and not streams.stop(42, -2, 5)
            assert not task.done() and not closed.is_set()
            await click(42, live)
            assert await task is None and closed.is_set()
            assert not streams.stop(42, -1, 5)
            assert chat.calls["deleteMessage"][0].parameters["message_id"] == live["message_id"]

    asyncio.run(exercise())


def test_stop_before_first_token_releases_conversation(chat):
    async def exercise():
        started, closed = asyncio.Event(), asyncio.Event()

        async def waiting(**kwargs):
            started.set()
            try:
                await asyncio.Future()
            finally:
                closed.set()

        async with chat.app, asyncio.timeout(3):
            chat.create.side_effect = waiting
            first = asyncio.create_task(chat.send("先问"))
            await started.wait()
            await chat.send("/stop")
            await first
            assert closed.is_set()
            chat.create.side_effect = None
            await chat.send("再问")
            assert chat.sent[-1]["text"] == "回答"
            assert chat.create.await_args.kwargs["input"] == [{"role": "user", "content": "再问"}]

    asyncio.run(exercise())


def test_revoke_interrupts_only_that_users_active_topics(chat, progress):
    async def waiting(emit):
        await asyncio.Future()

    async def exercise():
        async with chat.app, asyncio.timeout(3):
            streams = Streams()
            tasks = [asyncio.create_task(streams.generate(_question(chat, topic, uid), topic, waiting))
                     for uid, topic in [(42, 5), (42, 6), (7, 5)]]
            for _ in tasks:
                await progress.get()
            streams.revoke(42)
            assert await asyncio.gather(*tasks[:2]) == [None, None]
            assert not tasks[2].done()
            tasks[2].cancel()
            with pytest.raises(asyncio.CancelledError):
                await tasks[2]
            assert len(chat.calls["deleteMessage"]) == 3

    asyncio.run(exercise())


def test_slow_tool_and_failed_generation_leave_no_placeholder(chat, progress):
    draft = IssueDraft("标题", "正文", [])

    async def tool(emit):
        await progress.get()
        return draft

    async def failed(emit):
        await progress.get()
        raise LLMError("模型拒绝")

    async def exercise():
        async with chat.app, asyncio.timeout(3):
            streams = Streams()
            assert await streams.generate(_question(chat), 5, tool) is draft
            with pytest.raises(LLMError, match="模型拒绝"):
                await streams.generate(_question(chat), 5, failed)
            assert [call.parameters["message_id"] for call in chat.calls["deleteMessage"]] == [
                msg["message_id"] for msg in chat.messages
            ]
            assert not chat.calls["editMessageText"]

    asyncio.run(exercise())
