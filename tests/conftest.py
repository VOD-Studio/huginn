"""Drive the real Telegram handlers, intercepting requests at the HTTP boundary."""

import itertools
import json
from collections import defaultdict
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram import Update
from telegram.request import HTTPXRequest

from huginn.app import Huginn
from huginn.config import Config
from huginn.llm import Summarizer
from huginn.store import Store

OWNER = 42
BOT = {"id": 999, "is_bot": True, "first_name": "Huginn", "username": "HuginnBot"}


@pytest.fixture
def chat(monkeypatch, request):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "999:fake")
    monkeypatch.setenv("TELEGRAM_OWNER_ID", str(OWNER))
    param = getattr(request, "param", "")
    if isinstance(param, dict):
        chat_users = str(param.get("chat_users", ""))
        admins = str(param.get("admins", ""))
    else:
        chat_users = param if isinstance(param, str) else ""
        admins = str(param) if isinstance(param, int) else ""
    monkeypatch.setenv("TELEGRAM_CHAT_USER_IDS", chat_users)
    monkeypatch.setenv("TELEGRAM_ADMIN_IDS", admins)
    monkeypatch.setenv("OPENAI_API_KEY", "fake")
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    sent, errors, messages = [], [], []
    calls = defaultdict(list)
    ids = itertools.count(1000)
    results = {
        "getMe": BOT, "getMyName": {"name": "Huginn"}, "getMyDescription": {"description": "欢迎"},
        "getMyShortDescription": {"short_description": "简介"}, "getUserProfilePhotos": {"photos": [], "total_count": 0},
        "getMyCommands": [{"command": "chat", "description": "向 AI 提问"}],
        "getFile": {"file_id": "file", "file_unique_id": "unique", "file_path": "photos/test.jpg"},
    }

    async def http_request(self, url, method, request_data=None, **kw):
        api = url.rsplit("/", 1)[-1]
        calls[api].append(request_data)
        if api.endswith(".jpg") and api in results:
            data = results[api]
            if isinstance(data, Exception):
                raise data
            return 200, data
        if api == "getFile":
            if isinstance(results["getFile"], Exception):
                raise results["getFile"]
            fid = request_data.parameters["file_id"]
            if f"{fid}.jpg" in results:
                result = {"file_id": fid, "file_unique_id": f"u-{fid}", "file_path": f"photos/{fid}.jpg"}
            else:
                result = {**results["getFile"], "file_id": fid}
        elif api in ("sendMessage", "sendPhoto", "sendDocument"):
            data = request_data.parameters
            sent.append(data)
            chat_type = "supergroup" if int(data["chat_id"]) < 0 else "private"
            result = {"message_id": next(ids), "date": 200, "chat": {"id": data["chat_id"], "type": chat_type},
                      "from": BOT, "text": data.get("text"), "caption": data.get("caption")}
            # Telegram Message returns inline keyboards only, not ForceReply.
            if "inline_keyboard" in (data.get("reply_markup") or {}):
                result["reply_markup"] = data["reply_markup"]
            if data.get("message_thread_id") is not None:
                result.update(is_topic_message=True, message_thread_id=data["message_thread_id"])
            messages.append(result)
        elif api in results:
            result = results[api]
            if isinstance(result, Exception):
                raise result
        else:
            assert api in {
                "deleteMessage", "editMessageText", "sendChatAction", "setMessageReaction", "answerCallbackQuery", "editMessageReplyMarkup",
                "setMyName", "setMyShortDescription", "setMyDescription", "setMyProfilePhoto",
                "removeMyProfilePhoto", "setMyCommands", "deleteMyCommands", "leaveChat",
            }
            result = True
        return 200, json.dumps({"ok": True, "result": result}).encode()

    monkeypatch.setattr(HTTPXRequest, "do_request", http_request)
    cfg = Config.from_env()
    create = AsyncMock(return_value=SimpleNamespace(status="completed", output_text="回答"))
    generate = AsyncMock()
    client = SimpleNamespace(responses=SimpleNamespace(create=create), images=SimpleNamespace(generate=generate))
    bot = Huginn(cfg, store=Store(":memory:"), llm=Summarizer(cfg, client=client))
    app = bot.build()

    async def capture_error(update, context):
        errors.append(context.error)

    app.add_error_handler(capture_error)

    async def dispatch(**fields):
        await app.process_update(Update.de_json({"update_id": next(ids), **fields}, app.bot))
        if errors:
            raise errors[0]

    async def send(text, group=None, *, user=OWNER, topic=None, reply=None, mention=None, edit=False, **extra):
        chat = {"id": group or user, "type": "supergroup" if group else "private"}
        sender = {"id": user, "first_name": "User", "is_bot": False}
        mid = next(ids)
        msg = {"message_id": mid, "date": 200, "chat": chat, "from": sender, "text": text, **extra}
        caption = extra.get("caption")
        if text and text.startswith("/"):
            msg["entities"] = [{"type": "bot_command", "offset": 0, "length": len(text.split()[0])}]
        elif text and mention:
            offset = len(text[:text.index(mention)].encode("utf-16-le")) // 2
            msg["entities"] = [{"type": "mention", "offset": offset, "length": len(mention)}]
        elif caption and caption.startswith("/"):
            token = caption.split()[0]
            cmd_token = "/" + token[1:].split("/", 1)[0]
            msg["caption_entities"] = [{"type": "bot_command", "offset": 0, "length": len(cmd_token)}]
        elif caption and mention:
            offset = len(caption[:caption.index(mention)].encode("utf-16-le")) // 2
            msg["caption_entities"] = [{"type": "mention", "offset": offset, "length": len(mention)}]
        if reply:
            msg["reply_to_message"] = {"message_id": reply, "date": 150, "chat": chat, "from": BOT, "text": "old"}
        if topic:
            msg.update(is_topic_message=True, message_thread_id=topic)
        await dispatch(**{"edited_message" if edit else "message": msg})
        return mid

    async def click(message=None, *, user=OWNER, column=0, data=None):
        message = message or messages[-1]
        callback = data or message["reply_markup"]["inline_keyboard"][0][column]["callback_data"]
        await dispatch(callback_query={
            "id": str(next(ids)), "from": {"id": user, "first_name": "User", "is_bot": False},
            "chat_instance": "x", "message": message, "data": callback,
        })

    yield SimpleNamespace(app=app, bot=bot, send=send, sent=sent, create=create, generate=generate, dispatch=dispatch,
                          click=click, messages=messages, calls=calls, results=results)
    for admin in bot.admins.values():
        admin.store.close()
