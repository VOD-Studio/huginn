"""Drives the summarize → draft → revise/create/cancel flow with fake Telegram, model and GitHub."""

import asyncio
import itertools
import os
from types import SimpleNamespace

from huginn.app import Huginn
from huginn.config import Config
from huginn.llm import Analysis, IssueDraft
from huginn.spec import Range
from huginn.store import Store
from huginn.transcript import ChatLine

OWNER = 42


class FakeMessage:
    def __init__(self, bot, message_id, text, markup):
        self.bot, self.message_id, self.text, self.markup = bot, message_id, text, markup

    async def edit_text(self, text, **kw):
        self.text = text
        self.markup = kw.get("reply_markup")


class FakeBot:
    id = 999
    can_read_all_group_messages = True

    def __init__(self):
        self.ids = itertools.count(1)
        self.messages = {}

    async def send_message(self, chat_id, text, **kw):
        assert chat_id == OWNER
        m = FakeMessage(self, next(self.ids), text, kw.get("reply_markup"))
        self.messages[m.message_id] = m
        return m

    async def edit_message_text(self, text, chat_id, message_id, **kw):
        await self.messages[message_id].edit_text(text, **kw)

    def texts(self):
        return [m.text for m in self.messages.values()]


class FakeLLM:
    def __init__(self):
        self.seen = None

    async def analyze(self, entries, source, n, speakers):
        self.seen = (entries, source)
        return Analysis(
            summary="• 有人 VPN 连不上",
            issues=[IssueDraft("[vpn] 连不上", "### 来源\nTelegram", ["bug"]), IssueDraft("[ui] 加按钮", "需求", ["enhancement"])],
            material="MATERIAL",
        )

    async def revise(self, material, title, body, labels, feedback):
        assert material == "MATERIAL"
        return IssueDraft(title + "（改）", body + f"\n{feedback}", labels)


class FakeGitHub:
    def __init__(self):
        self.created = []

    async def search_issues(self, query, **kwargs):
        return [], False

    async def create_issue(self, title, body, labels):
        self.created.append((title, body, labels))
        return f"https://github.com/VOD-Studio/ArkClash/issues/{len(self.created)}"


class FakeQuery:
    def __init__(self):
        self.answers = []

    async def answer(self, text=None, show_alert=False):
        self.answers.append(text)


def make():
    os.environ.update(TELEGRAM_BOT_TOKEN="1:x", TELEGRAM_OWNER_ID=str(OWNER), OPENAI_API_KEY="k")
    os.environ.pop("GITHUB_TOKEN", None)
    gh = FakeGitHub()
    h = Huginn(Config.from_env(), store=Store(":memory:"), llm=FakeLLM(), github=gh)
    return h, FakeBot(), gh


def test_full_flow():
    async def run():
        h, bot, gh = make()
        h.store.enable_chat(-1, "ArkClash 用户群")
        h.store.add_message(-1, ChatLine(1, 1765700000, "7", None, "VPN 连不上 8.8.8.8"))
        h.store.add_message(-1, ChatLine(2, 1765700060, str(OWNER), 1, "版本？"))
        await h.summarize_chat(bot, -1, Range(count=10, label="最近 10 条"))

        entries, source = h.llm.seen
        assert "ArkClash 用户群" not in source  # group title stays away from the model
        assert "8.8.8.8" not in entries[0] and "维护者" in entries[1]
        assert any("有人 VPN 连不上" in t for t in bot.texts())

        d1, d2 = h.store.get_draft(1), h.store.get_draft(2)
        assert d1.tg_message_id and d2.tg_message_id

        # feedback-driven revision sends a new message and repoints the draft
        await h.revise(bot, 1, "补充日志")
        d1 = h.store.get_draft(1)
        assert d1.title == "[vpn] 连不上（改）" and d1.status == "pending"
        assert "补充日志" in bot.messages[d1.tg_message_id].text

        q = FakeQuery()
        await h.create_issue(bot, q, 1)
        assert gh.created == [(d1.title, d1.body, ["bug"])]
        assert h.store.get_draft(1).status == "created"
        assert "issues/1" in bot.messages[d1.tg_message_id].text
        # second click does nothing
        await h.create_issue(bot, q, 1)
        assert len(gh.created) == 1

        await h.cancel_draft(bot, FakeQuery(), 2)
        assert h.store.get_draft(2).status == "cancelled"
        await h.create_issue(bot, FakeQuery(), 2)
        assert len(gh.created) == 1

    asyncio.run(run())


def test_inbox_is_cleared_after_summary():
    async def run():
        h, bot, _ = make()
        h.store.add_inbox(100, "7", "转发的消息")
        await h.summarize_inbox(bot)
        assert h.store.inbox_count() == 0
        assert any("收件箱已清空" in t for t in bot.texts())

    asyncio.run(run())


def test_create_without_token():
    async def run():
        h, bot, _ = make()
        h.github = None
        job = h.store.add_job("s", "m")
        d = h.store.add_draft(job, "t", "b", [])
        q = FakeQuery()
        await h.create_issue(bot, q, d.id)
        assert "GITHUB_TOKEN" in q.answers[0]
        assert h.store.get_draft(d.id).status == "pending"

    asyncio.run(run())
