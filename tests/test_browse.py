import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from huginn.github import GitHubError, GitHubIssue, IssueComment

GUEST = 8_000_000_001
OWNER = 42
ISSUE = GitHubIssue(123, "TUN 开启后崩溃", "复现步骤", ["bug"], "v1", "open", 4)


def button(message, label):
    return next(b["callback_data"] for row in message["reply_markup"]["inline_keyboard"] for b in row if label in b["text"])


@pytest.mark.parametrize("chat", [str(GUEST)], indirect=True)
def test_private_search_discussion_subscribe_and_unsubscribe(chat):
    def comments(number, *, page, per_page):
        return [IssueComment(i, "dev", f"回复 {i}", "2026-12-20", f"https://example.org/{i}")
                for i in range(1 + (page - 1) * per_page, min(page * per_page, 4) + 1)]

    async def run():
        gh = SimpleNamespace(
            search_issues=AsyncMock(side_effect=[([ISSUE], True), ([], False), ([ISSUE], False)]),
            get_issue=AsyncMock(return_value=ISSUE), issue_comments=AsyncMock(side_effect=comments),
        )
        chat.bot.github = gh
        async with chat.app:
            await chat.send("@HuginnBot 搜索和 TUN 有关的问题", -1, user=GUEST, mention="@HuginnBot")
            listing, group = chat.messages[-2:]
            assert group["chat"]["id"] == -1 and "TUN" not in group["text"]
            assert listing["chat"]["id"] == GUEST and ISSUE.title in listing["text"]
            gh.search_issues.assert_awaited_once_with("TUN", page=1)
            await chat.click(listing, user=GUEST, data=button(listing, "下一页"))
            gh.search_issues.assert_awaited_with("TUN", page=2)
            assert "没有匹配" in chat.calls["editMessageText"][-1].parameters["text"]
            await chat.click(listing, user=GUEST)
            detail = chat.messages[-1]
            assert "复现步骤" in detail["text"] and "回复 4" in detail["text"]
            assert "bug" in detail["text"] and "关闭" not in str(detail["reply_markup"])
            await chat.click(detail, user=GUEST, data=button(detail, "较早评论"))
            older = chat.calls["editMessageText"][-1].parameters
            assert "回复 1" in older["text"] and "回复 3" in older["text"]
            await chat.click(detail, user=OWNER, data=button(detail, "订阅"))
            assert not chat.bot.notifications.subscribed(OWNER, 123)
            await chat.click(detail, user=GUEST, data=button(detail, "订阅"))
            assert chat.bot.notifications.subscribed(GUEST, 123)
            await chat.send("取消订阅 #123", user=GUEST)
            assert not chat.bot.notifications.subscribed(GUEST, 123)
            await chat.send("关注 #123", user=GUEST)
            assert chat.bot.notifications.subscribed(GUEST, 123)
            await chat.send("/unsubscribe 123", user=GUEST)
            assert not chat.bot.notifications.subscribed(GUEST, 123)
            await chat.send("/subscribe 123", user=GUEST)
            assert chat.bot.notifications.subscribed(GUEST, 123)
            await chat.send("看看 #123 的讨论进度", user=GUEST)
            assert "回复 4" in chat.sent[-1]["text"]
            await chat.send("/detail 123")
            assert button(chat.sent[-1], "关闭") == "a:close:123"
            await chat.send("/search TUN")
            assert ISSUE.title in chat.sent[-1]["text"]
            chat.create.assert_not_awaited()

    asyncio.run(run())


@pytest.mark.parametrize("chat", [str(GUEST)], indirect=True)
def test_duplicate_requires_decision_and_does_not_transfer_ownership(chat):
    async def run():
        gh = SimpleNamespace(
            search_issues=AsyncMock(return_value=([ISSUE], False)),
            create_issue=AsyncMock(return_value=f"https://github.com/{chat.bot.cfg.github_repo}/issues/456"),
            add_comment=AsyncMock(return_value="https://example.org/comment"),
        )
        chat.bot.github = gh
        chat.create.return_value = SimpleNamespace(status="completed", output_text=json.dumps({
            "title": "[vpn] TUN 开启后崩溃", "body": "附加信息", "labels": ["bug"],
        }))
        async with chat.app:
            await chat.send("/issue TUN 出错", -1, user=GUEST)
            draft = chat.messages[-1]
            await chat.click(draft, user=GUEST)
            choice = chat.calls["editMessageText"][-1].parameters
            assert "发现相似" in choice["text"] and ISSUE.title in choice["text"]
            append = button(choice, "追加评论到 #123")
            await chat.click(draft, user=OWNER, data=append)
            await chat.click(draft, user=GUEST, data=append.replace(":123", ":124"))
            gh.create_issue.assert_not_awaited()
            gh.add_comment.assert_not_awaited()
            await chat.click(draft, user=GUEST, data=append)
            await chat.click(draft, user=GUEST, data=append)
            gh.add_comment.assert_awaited_once_with(123, "附加信息")
            gh.create_issue.assert_not_awaited()
            assert not chat.bot._can_edit_issue(GUEST, 123)
            assert chat.bot.store.get_draft(1).status == "commented"

            await chat.send("/issue TUN 出错", user=GUEST)
            await chat.click(user=GUEST)
            confirm = button(chat.calls["editMessageText"][-1].parameters, "继续新建")
            await chat.click(user=GUEST, data=confirm)
            await chat.click(user=GUEST, data=confirm)
            gh.create_issue.assert_awaited_once()
            assert chat.bot.notifications.subscribed(GUEST, 456)

            gh.search_issues.side_effect = GitHubError("secret")
            await chat.send("/issue 其他问题", user=GUEST)
            await chat.click(user=GUEST)
            warning = chat.calls["editMessageText"][-1].parameters
            assert "无法查重" in warning["text"] and "secret" not in warning["text"]
            await chat.click(user=GUEST, data=button(warning, "取消草稿"))
            gh.create_issue.assert_awaited_once()

    asyncio.run(run())
