import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from huginn.github import GitHubError, GitHubIssue
from huginn.issues import issue_scope, parse_scope

GUEST = 8_000_000_001


@pytest.mark.parametrize(("text", "scope"), [
    ("列出我还没解决的问题", "mine_open"),
    ("我提交的已关闭的 issue 有哪些？", "mine_closed"),
    ("查看大家提交的未解决问题", "all_open"),
    ("全部已解决的问题", "all_closed"),
    ("请帮我列出我提交过的 GitHub issues。", "mine"),
    ("我的问题是怎么连接服务器", None),
    ("关闭 #123，问题已经解决", None),
])
def test_natural_filter(text, scope):
    assert issue_scope(text) == scope


@pytest.mark.parametrize("args", [["closed", "open"], ["all", "other"], ["mine_open"], ["all", "closed", "open"]])
def test_invalid_filter_command(args):
    assert parse_scope(args) is None


def submit(chat, number, user=GUEST):
    store = chat.bot.store
    draft = store.add_draft(store.add_job("来源", "材料"), "标题", "正文", [], creator_id=user)
    store.mark_created(draft.id, f"https://github.com/{chat.bot.cfg.github_repo}/issues/{number}")


@pytest.mark.parametrize("chat", [str(GUEST)], indirect=True)
def test_filter_before_paginating_and_switching_owner(chat):
    def get_issue(number):
        return GitHubIssue(number, f"标题 <{number}>", "", [], "v1", "open" if number % 2 else "closed")

    async def run():
        gh = SimpleNamespace(get_issue=AsyncMock(side_effect=get_issue))
        for admin in chat.bot.admins.values():
            admin.github = gh
        for number in range(1, 13):
            submit(chat, number)
        submit(chat, 14, user=42)
        async with chat.app:
            await chat.send("/issues all closed", user=GUEST)
            assert "只有管理员" in chat.sent[-1]["text"]
            gh.get_issue.assert_not_awaited()
            await chat.send("列出我还没解决的问题", user=GUEST)
            listing = chat.messages[-1]
            rows = listing["reply_markup"]["inline_keyboard"]
            assert [row[2]["callback_data"] for row in rows[:5]] == [f"b:show:{n}" for n in (11, 9, 7, 5, 3)]
            assert "标题 &lt;11&gt;" in listing["text"] and "已关闭" not in listing["text"]
            requested = [call.args[0] for call in gh.get_issue.await_args_list]
            assert len(requested) == len(set(requested)) and 14 not in requested
            await chat.click(listing, user=GUEST, data="i:all_closed:0")
            assert not chat.calls["editMessageText"]
            await chat.click(listing, user=GUEST, data=rows[-1][0]["callback_data"])
            page = chat.calls["editMessageText"][-1].parameters
            assert "第 2 页" in page["text"] and "#1 ·" in page["text"] and "#3 ·" not in page["text"]
            assert page["reply_markup"]["inline_keyboard"][-1] == [{"text": "上一页", "callback_data": "i:mine_open:0"}]
            await chat.send("/issues open", user=GUEST)
            assert chat.messages[-1]["text"] == listing["text"]
            closed = next(b for b in rows[-2] if b["callback_data"] == "i:mine_closed:0")
            await chat.click(listing, user=GUEST, data=closed["callback_data"])
            assert "#12 · 已关闭" in chat.calls["editMessageText"][-1].parameters["text"]
            await chat.send("/issues all closed")
            all_closed = chat.messages[-1]
            assert "#14 · 已关闭" in all_closed["text"] and "#12 · 已关闭" in all_closed["text"]
            await chat.click(all_closed, data=all_closed["reply_markup"]["inline_keyboard"][-1][0]["callback_data"])
            mine = chat.calls["editMessageText"][-1].parameters["text"]
            assert "#14 · 已关闭" in mine and "#12 ·" not in mine
            chat.create.assert_not_awaited()

    asyncio.run(run())


def test_filter_stops_scanning_after_rate_limit(chat):
    async def run():
        for number in range(1, 13):
            submit(chat, number, user=42)
        get_issue = AsyncMock(side_effect=GitHubError("secret", retry_after=60))
        chat.bot.admins[42].github = SimpleNamespace(get_issue=get_issue)
        async with chat.app:
            await chat.send("/issues closed")
            assert "请求上限" in chat.sent[-1]["text"]
            assert 0 < get_issue.await_count <= 5

    asyncio.run(run())


def test_unknown_state_does_not_match_or_disclose_error(chat):
    async def run():
        submit(chat, 1, user=42)
        async with chat.app:
            await chat.send("/issues open")
            assert "未配置 GitHub" in chat.sent[-1]["text"]
            chat.bot.admins[42].github = SimpleNamespace(get_issue=AsyncMock(side_effect=GitHubError("secret")))
            await chat.send("/issues closed")
            text = chat.sent[-1]["text"]
            assert "暂时无法" in text and "secret" not in text and "#1 ·" not in text

    asyncio.run(run())
