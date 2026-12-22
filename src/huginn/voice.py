"""Recognize explicitly routed Telegram voice notes without storing the audio."""

from __future__ import annotations

import os
import re
from datetime import timedelta
from typing import TYPE_CHECKING

from openai import OpenAIError
from telegram import Message, Voice
from telegram.error import TelegramError

from .logs import _mask

if TYPE_CHECKING:
    from .app import Huginn

_MAX_BYTES = 10 * 1024 * 1024
_MAX_SECONDS = 300
_MAX_TEXT = 10_000
_LIMIT_MESSAGE = "请发送 5 分钟、10 MB 以内的语音。"


class _InvalidVoice(ValueError):
    """Validation failure safe to show in chat."""


async def _download(msg: Message, voice: Voice) -> bytes | None:
    file = await msg.get_bot().get_file(voice.file_id)
    if (file.file_size or 0) > _MAX_BYTES:
        raise _InvalidVoice(_LIMIT_MESSAGE)
    if not file.file_path:
        return None
    raw = await file.download_as_bytearray()
    if len(raw) > _MAX_BYTES:
        raise _InvalidVoice(_LIMIT_MESSAGE)
    # Telegram's MIME type is sender-supplied. Check the Ogg BOS page and
    # its single 19-byte Opus identification packet for mono/stereo notes.
    if not (
        len(raw) >= 47 and raw.startswith(b"OggS\x00\x02")
        and raw[26:36] == b"\x01\x13OpusHead"
    ):
        raise _InvalidVoice("请用 Telegram 录制并发送 OGG/Opus 语音。")
    return bytes(raw)


async def _recognize(app: Huginn, msg: Message, voice: Voice) -> str | None:
    duration = voice.duration
    seconds = duration.total_seconds() if isinstance(duration, timedelta) else duration
    if seconds > _MAX_SECONDS or (voice.file_size or 0) > _MAX_BYTES:
        await msg.reply_text(_LIMIT_MESSAGE)
        return None

    model = os.getenv("HUGINN_TRANSCRIBE_MODEL", "").strip() or "gpt-4o-mini-transcribe"
    with app.usage.request():
        try:
            raw = await _download(msg, voice)
        except _InvalidVoice as exc:
            await msg.reply_text(str(exc))
            return None
        except TelegramError:
            raw = None
        if raw is None:
            await msg.reply_text("语音下载失败，请重新发送。")
            return None
        try:
            result = await app.llm.client.audio.transcriptions.create(
                model=model, file=("voice.ogg", raw, "audio/ogg"), timeout=90,
            )
        except OpenAIError:
            await msg.reply_text("语音识别失败，请稍后重试或改发文字。")
            return None
        app.usage.record(model, result)

    text = getattr(result, "text", None)
    if isinstance(text, str) and len(text) > _MAX_TEXT:
        await msg.reply_text("识别内容过长，请分段发送语音。")
        return None
    if not isinstance(text, str) or not (text := text.strip()):
        await msg.reply_text("没有识别到语音内容，请重新录制或改发文字。")
        return None
    text = re.sub(r"(?:密码|口令|密钥|令牌|验证码|账号|私钥)\s*(?:是|为|[：:=])[^，,。；;\n]+", "[已打码]", text)
    return _mask(text)


async def handle_voice(app: Huginn, msg: Message, voice: Voice, mode: str) -> None:
    """Use the requester's message for replies and permissions, not the voice author's."""
    from .app import NO_PREVIEW, split_text

    text = await _recognize(app, msg, voice)
    if not text:
        return
    if mode == "chat":
        await app.chat(msg, text, voice_input=True)
    elif mode == "issue":
        await app.create_issue_draft(msg, text, include_reply=False)
    elif mode == "transcribe":
        for part in split_text(f"语音转写：\n{text}"):
            await msg.reply_text(part, link_preview_options=NO_PREVIEW)
