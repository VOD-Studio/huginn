"""Voice note recognition through Telegram updates; no real audio or provider calls."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from openai import OpenAIError
from telegram import Voice
from telegram.error import BadRequest

from huginn import voice
from huginn.usage import UsageLimit

_NOTE = {"file_id": "note", "file_unique_id": "unique", "duration": 7, "mime_type": "audio/ogg"}
_OPUS = b"OggS\x00\x02" + bytes(20) + b"\x01\x13OpusHead\x01\x01" + bytes(9)


@pytest.fixture
def recognize(chat):
    # The shared fake Telegram endpoint uses a .jpg suffix for all binary downloads.
    chat.results["note.jpg"] = _OPUS
    create = AsyncMock(return_value=SimpleNamespace(
        text="无法连接 8.8.8.8，密码是绝密。", usage={"input_tokens": 18, "output_tokens": 7},
    ))
    chat.bot.llm.client.audio = SimpleNamespace(transcriptions=SimpleNamespace(create=create))
    return create


def test_private_voice_chat_is_redacted_and_metered(chat, recognize, monkeypatch):
    monkeypatch.setenv("HUGINN_TRANSCRIBE_MODEL", "custom-asr")

    async def run():
        async with chat.app:
            chat.bot.chat = AsyncMock()
            await chat.send(None, voice=_NOTE)
            request = recognize.await_args.kwargs
            assert request["file"] == ("voice.ogg", _OPUS, "audio/ogg")
            assert request["model"] == "custom-asr"
            msg, question = chat.bot.chat.await_args.args
            assert msg.from_user.id == 42 and chat.bot.chat.await_args.kwargs["voice_input"]
            assert "无法连接" in question and "8.8.8.8" not in question and "绝密" not in question
            assert not chat.sent
            row = chat.bot.usage.db.execute("SELECT user_id, model, tokens FROM ai_usage").fetchone()
            assert tuple(row) == (42, "custom-asr", 25)
    asyncio.run(run())


def test_group_voice_requires_explicit_authorized_request(chat, recognize):
    async def run():
        async with chat.app:
            await chat.send(None, -10, voice=_NOTE)
            await chat.send(None, -10, user=91, caption="/transcribe", voice=_NOTE)
            assert not chat.calls["getFile"]
            recognize.assert_not_called()
            await chat.send(None, -10, topic=5, caption="/transcribe", voice=_NOTE)
            sent = chat.sent[-1]
            assert "无法连接" in sent["text"] and "绝密" not in sent["text"] and "8.8.8.8" not in sent["text"]
            assert sent["message_thread_id"] == 5 and sent["link_preview_options"]["is_disabled"]
            chat.create.assert_not_called()
    asyncio.run(run())


def test_issue_uses_requester_and_only_sanitized_voice(chat, recognize):
    async def run():
        async with chat.app:
            chat.bot.create_issue_draft = AsyncMock()
            source = {
                "message_id": 65, "date": 100, "chat": {"id": 42, "type": "private"},
                "from": {"id": 42, "is_bot": False, "first_name": "User"}, "voice": _NOTE,
                "caption": "不要重复这个说明",
            }
            mid = await chat.send("/voice issue", reply_to_message=source)
            call = chat.bot.create_issue_draft.await_args
            msg, text = call.args
            assert msg.message_id == mid and not call.kwargs["include_reply"]
            assert "无法连接" in text and "绝密" not in text and "说明" not in text
            assert not chat.sent
    asyncio.run(run())


def test_voice_size_limits_and_spoofed_content(chat, recognize, monkeypatch):
    monkeypatch.setattr(voice, "_MAX_BYTES", len(_OPUS))

    async def run():
        async with chat.app:
            await chat.send(None, voice={**_NOTE, "duration": 301})
            await chat.send(None, voice={**_NOTE, "file_size": len(_OPUS) + 1})
            assert not chat.calls["getFile"]
            chat.results["note.jpg"] = _OPUS + b"!"
            await chat.send(None, voice=_NOTE)
            assert "10 MB" in chat.sent[-1]["text"]
            chat.results["note.jpg"] = b"OggS" + bytes(43)
            await chat.send(None, voice=_NOTE)
            assert "Opus" in chat.sent[-1]["text"]
            recognize.assert_not_called()
    asyncio.run(run())


def test_quota_blocks_audio_before_download(chat, recognize):
    meter = chat.bot.usage
    with meter.actor(42):
        meter.record("chat", {"usage": {"total_tokens": meter.daily_tokens}})
        with pytest.raises(UsageLimit):
            asyncio.run(voice.handle_voice(chat.bot, SimpleNamespace(), Voice(**_NOTE), "chat"))
    recognize.assert_not_called()


def test_download_provider_and_empty_results_are_safe(chat, recognize):
    async def run():
        async with chat.app:
            chat.results["note.jpg"] = BadRequest("private download details")
            await chat.send(None, voice=_NOTE)
            recognize.assert_not_called()
            chat.results["note.jpg"] = _OPUS
            recognize.side_effect = [OpenAIError("private provider details"), SimpleNamespace(text="  ")]
            await chat.send(None, voice=_NOTE)
            await chat.send(None, voice=_NOTE)
            assert len(chat.sent) == 3 and "private" not in str(chat.sent)
            assert "没有识别" in chat.sent[-1]["text"]
            chat.create.assert_not_called()
    asyncio.run(run())
