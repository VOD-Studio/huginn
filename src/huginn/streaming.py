"""Stream chat text to one editable Telegram reply per conversation."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable, Coroutine
from typing import Any

from openai import AsyncOpenAI
from openai.types.responses import Response
from telegram import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from telegram.error import TelegramError

from .llm import IssueDraft, LLMError
from .profile import ProfileRequest
from .redact import redact

log = logging.getLogger("huginn")
_DELAY = 1.0
_EDIT_INTERVAL = 1.5
_STOP = InlineKeyboardMarkup([[InlineKeyboardButton("停止生成", callback_data="stop")]])
Emit = Callable[[str], Awaitable[None]]
Answer = str | IssueDraft | ProfileRequest


async def stream_response(client: AsyncOpenAI, kwargs: dict, emit: Emit) -> Response:
    """Use deltas for previews only. The terminal response owns tools, status and usage."""
    stream = await client.responses.create(**kwargs, stream=True)
    if not hasattr(stream, "__aiter__"):
        return stream  # Some compatible providers return a regular Response.
    try:
        async for event in stream:
            if event.type == "response.output_text.delta":
                await emit(event.delta)
            elif event.type in ("response.completed", "response.failed", "response.incomplete"):
                return event.response
            elif event.type == "error":
                raise LLMError("模型输出流出错")
        raise LLMError("模型输出流意外中断")
    finally:
        # AsyncStream.close() and native async generators' aclose() are both async.
        close = getattr(stream, "close", None) or getattr(stream, "aclose", None)
        if close:
            await close()


# A future delta may turn even a short ASCII fragment into an email, key or URL.
# Keep the whole unfinished token, including any punctuation inside it. Leading
# Chinese prose can still go live without waiting for whitespace.
_LAST_TOKEN = re.compile(r"(?<!\S)\S+\Z")
_CREDENTIAL_CHAR = re.compile(r"[a-zA-Z\d_@+.%\-]")


def _safe_prefix(text: str) -> str:
    if token := _LAST_TOKEN.search(text):
        if start := _CREDENTIAL_CHAR.search(text, token.start()):
            text = text[:start.start()]
    return redact(text).strip()


class _Reply:
    def __init__(self, msg: Message, run: Callable[[Emit], Coroutine[Any, Any, Answer]]):
        self.msg = msg
        self.live: Message | None = None
        self.stopped = False
        self._deltas: list[str] | None = []
        self.task = asyncio.create_task(run(self.emit))

    async def emit(self, delta: str) -> None:
        if self._deltas is not None:
            self._deltas.append(delta)

    def stop(self) -> bool:
        if self.stopped:
            return False
        self.stopped = True
        self.task.cancel()
        return True

    async def watch(self) -> None:
        from .app import NO_PREVIEW, TEXT_LIMIT

        delay = _DELAY
        previous = preview = ""
        while self._deltas is not None and not self.task.done():
            await asyncio.wait((self.task,), timeout=delay)
            if self.task.done() or self.stopped:
                break
            delay = _EDIT_INTERVAL
            if previous and not self._deltas:
                continue
            preview += "".join(self._deltas)
            self._deltas.clear()
            safe = _safe_prefix(preview)
            if len(safe) >= TEXT_LIMIT:
                self._deltas = None  # Additional pages are sent once the response is final.
            text = safe[:TEXT_LIMIT] + "…" if safe else "正在思考…"
            if text == previous:
                continue
            try:
                if self.live is None:
                    self.live = await self.msg.reply_text(text, reply_markup=_STOP, link_preview_options=NO_PREVIEW)
                else:
                    await self.live.edit_text(text, reply_markup=_STOP, link_preview_options=NO_PREVIEW)
            except TelegramError as exc:
                # Progress is optional; still deliver the authoritative answer.
                log.warning("chat preview failed (%s)", type(exc).__name__)
                self._deltas = None
                break
            previous = text
        if not self.task.done():
            await asyncio.wait((self.task,))

    async def discard(self) -> None:
        if self.live is None:
            return
        try:
            await self.live.delete()
        except TelegramError as exc:
            log.warning("chat preview deletion failed (%s)", type(exc).__name__)
            try:
                await self.live.edit_text("已停止生成。" if self.stopped else "生成已结束。", reply_markup=None)
            except TelegramError as edit_exc:
                log.warning("chat preview cleanup failed (%s)", type(edit_exc).__name__)
        self.live = None

    async def finish(self, answer: str) -> None:
        from .app import NO_PREVIEW, split_text

        for part in split_text(answer):
            if self.stopped:
                return
            if self.live is not None:
                try:
                    await self.live.edit_text(part, reply_markup=None, link_preview_options=NO_PREVIEW)
                except TelegramError as exc:
                    log.warning("chat final edit failed (%s)", type(exc).__name__)
                    await self.discard()
                    if self.stopped:
                        return
                else:
                    self.live = None
                    continue
            await self.msg.reply_text(part, link_preview_options=NO_PREVIEW)


class Streams:
    def __init__(self):
        self._active: dict[tuple[int, int, int | None], _Reply] = {}

    def stop(self, user_id: int, chat_id: int, topic: int | None) -> bool:
        reply = self._active.get((user_id, chat_id, topic))
        return reply is not None and reply.stop()

    def revoke(self, user_id: int) -> None:
        for (owner, _, _), reply in self._active.items():
            if owner == user_id:
                reply.stop()

    async def callback(self, query: CallbackQuery) -> None:
        from .app import topic_id

        msg = query.message
        if isinstance(msg, Message):
            reply = self._active.get((query.from_user.id, msg.chat_id, topic_id(msg)))
            if reply and reply.live and reply.live.message_id == msg.message_id and reply.stop():
                await query.answer("已停止生成。")
                return
        await query.answer("只能停止你自己正在生成的回答。")

    async def generate(
        self, msg: Message, topic: int | None, run: Callable[[Emit], Coroutine[Any, Any, Answer]],
    ) -> Answer | None:
        # The caller holds the conversation lock for the entire turn.
        key = (msg.from_user.id, msg.chat_id, topic)
        reply = self._active[key] = _Reply(msg, run)
        try:
            await reply.watch()
            if reply.stopped and reply.task.cancelled():
                return None
            result = reply.task.result()
            if reply.stopped:
                return None
            if isinstance(result, str):
                result = redact(result)
                await reply.finish(result)
            return None if reply.stopped else result
        finally:
            del self._active[key]
            try:
                if not reply.task.done():
                    reply.task.cancel()
                    await asyncio.wait((reply.task,))
                    if not reply.task.cancelled():
                        reply.task.result()
            finally:
                await reply.discard()
