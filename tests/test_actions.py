import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from huginn.github import GitHubError, GitHubIssue, IssueConflict

GUEST = 8_000_000_001
TEAM = pytest.mark.parametrize("chat", [str(GUEST)], indirect=True)
ISSUE = GitHubIssue(123, "网络异常 8.8.8.8", "正文", [], "v1", "open")


def github(chat, issue=ISSUE):
    chat.bot.github = SimpleNamespace(
        get_issue=AsyncMock(return_value=issue),
        add_comment=AsyncMock(return_value=f"{chat.bot._issue_url(123)}#issuecomment-789"),
        set_issue_state=AsyncMock(),
    )
    return chat.bot.github


@TEAM
def test_group_comment_prompt_and_preview_are_bound_to_initiator_and_message(chat):
    async def run():
        gh = github(chat)
        async with chat.app:
            await chat.send("/chat 给 #123 补充一条评论", -1, user=GUEST, topic=7)
            prompt = chat.messages[-1]
            assert "回复" in prompt["text"] and "#123" in prompt["text"]
            await chat.send("别人的评论", -1, topic=7, reply=prompt["message_id"])
            assert "发起人" in chat.sent[-1]["text"]
            await chat.send("依然复现\ntoken=private", -1, user=GUEST, topic=7, reply=prompt["message_id"])
            preview = chat.messages[-1]
            assert "依然复现\ntoken=[已打码]" in preview["text"]
            assert "8.8.8.8" not in preview["text"] and "private" not in preview["text"]
            assert preview["message_thread_id"] == 7
            chat.create.assert_not_awaited()
            await chat.click(preview)
            await chat.click(preview, column=1)
            await chat.click({**preview, "message_id": 2345}, user=GUEST)
            await chat.click({**preview, "chat": {"id": -2, "type": "supergroup"}}, user=GUEST)
            gh.add_comment.assert_not_awaited()
            await asyncio.gather(chat.click(preview, user=GUEST), chat.click(preview, user=GUEST))
            gh.add_comment.assert_awaited_once_with(123, "依然复现\ntoken=[已打码]")
            assert "#issuecomment-789" in chat.calls["editMessageText"][-1].parameters["text"]

    asyncio.run(run())


@TEAM
def test_only_submitter_or_admin_can_change_state_and_reason_is_public(chat):
    async def run():
        gh = github(chat)
        async with chat.app:
            await chat.send("/close #123 原因", user=GUEST)
            assert "管理员" in chat.sent[-1]["text"]
            await chat.click(user=GUEST, data="a:close:123")
            gh.get_issue.assert_not_awaited()
            store = chat.bot.store
            draft = store.add_draft(store.add_job("群", "材料"), "标题", "正文", [], creator_id=GUEST, tg_chat_id=-1)
            store.set_draft_message(draft.id, 77)
            store.mark_created(draft.id, chat.bot._issue_url(123))
            await chat.send("关闭 #123，问题已经解决 1.1.1.1", user=GUEST)
            assert "公开" in chat.sent[-1]["text"] and "问题已经解决 [IP]" in chat.sent[-1]["text"]
            gh.set_issue_state.assert_not_awaited()
            gh.add_comment.assert_not_awaited()
            await chat.click(user=GUEST)
            gh.set_issue_state.assert_awaited_once_with(ISSUE, "closed")
            gh.add_comment.assert_awaited_once_with(123, "问题已经解决 [IP]")
            closed = replace(ISSUE, state="closed")
            gh.get_issue.return_value = closed
            await chat.send("/reopen 123")
            await chat.click()
            gh.set_issue_state.assert_awaited_with(closed, "open")
            assert gh.add_comment.await_count == 1

    asyncio.run(run())


def test_details_prompt_cancel_and_stale_comments(chat):
    async def run():
        gh = github(chat)
        async with chat.app:
            await chat.send("/comment #123 先不发")
            preview = chat.messages[-1]
            await chat.click(preview, column=1)
            assert "已取消" in chat.calls["editMessageText"][-1].parameters["text"]
            await chat.click(preview)
            await chat.click(preview, data="a:comment:123")
            prompt = chat.messages[-1]
            assert "回复" in prompt["text"]
            await chat.send("复现步骤", reply=prompt["message_id"])
            gh.get_issue.return_value = replace(ISSUE, updated_at="v2")
            await chat.click()
            assert "已发生变化" in chat.calls["editMessageText"][-1].parameters["text"]
            gh.add_comment.assert_not_awaited()

    asyncio.run(run())


def test_state_conflict_and_partial_failure_never_retry_or_expose_errors(chat):
    async def run():
        gh = github(chat, replace(ISSUE, state="closed"))
        async with chat.app:
            await chat.send("/close 123")
            assert "已关闭" in chat.sent[-1]["text"]
            await chat.click(data="a:reopen:123")
            assert "重新打开" in chat.sent[-1]["text"]
            gh.set_issue_state.side_effect = IssueConflict("secret")
            await chat.send("重新打开 #123：仍有问题")
            await chat.click()
            gh.add_comment.assert_not_awaited()
            result = chat.calls["editMessageText"][-1].parameters["text"]
            assert "已发生变化" in result and "secret" not in result
            gh.set_issue_state.side_effect = None
            gh.add_comment.side_effect = httpx.ReadTimeout("secret")
            await chat.send("/reopen@HuginnBot 123 仍有问题")
            await chat.click()
            await chat.click()
            gh.add_comment.assert_awaited_once_with(123, "仍有问题")
            result = chat.calls["editMessageText"][-1].parameters["text"]
            assert "已重新打开" in result and "未能确认发表评论" in result and "secret" not in result
            gh.get_issue.side_effect = GitHubError("secret")
            await chat.send("评论 #123 文字")
            assert "无法读取" in chat.sent[-1]["text"] and "secret" not in chat.sent[-1]["text"]

    asyncio.run(run())
