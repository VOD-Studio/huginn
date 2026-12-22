import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram.error import Forbidden, RetryAfter

from huginn.github import GitHubError, GitHubIssue, IssueComment
from huginn.notifications import Notifications
from huginn.store import Store

OWNER = 42
GUEST = 8_000_000_001
EXTRA = pytest.mark.parametrize("chat", [str(GUEST)], indirect=True)


def submitted(store, repo, number, user):
    draft = store.add_draft(store.add_job("chat", "原文"), "标题", "内容", [], creator_id=user)
    store.mark_created(draft.id, f"https://github.com/{repo}/issues/{number}")


def github():
    replies = []

    async def page(number, *, page, per_page):
        return replies[(page - 1) * per_page:page * per_page]

    return SimpleNamespace(
        get_issue=AsyncMock(return_value=GitHubIssue(7, "测试", "", [], "t0", "open")),
        issue_comments=AsyncMock(side_effect=page),
        replies=replies,
    )


def reply(gh, i):
    url = f"https://github.com/org/project/issues/7#issuecomment-{i}"
    gh.replies.append(IssueComment(i, "dev", f"回复 {i}", f"t{i}", url))
    gh.get_issue.return_value = replace(gh.get_issue.return_value, comments=len(gh.replies), updated_at=f"t{i}")


@EXTRA
def test_legacy_owner_baselines_across_stores_and_restarts(chat, tmp_path):
    async def run():
        cfg = chat.bot.cfg
        gh = github()
        for i in range(1, 11):
            reply(gh, i)
        secondary = chat.bot.store
        submitted(secondary, cfg.github_repo, 7, GUEST)
        submitted(secondary, cfg.github_repo, 8, 1234)
        submitted(secondary, "another/repo", 9, GUEST)
        path = tmp_path / "primary.db"
        primary = Store(path)
        async with chat.app:
            notifications = Notifications(cfg, [primary, secondary])
            assert notifications.subscribed(GUEST, 7)
            assert not notifications.subscribed(OWNER, 7)
            assert not notifications.subscribed(GUEST, 9)
            await notifications.poll(chat.app.bot, gh)
            gh.get_issue.assert_awaited_once_with(7)
            assert not chat.sent
            primary.close()
            primary = Store(path)
            notifications = Notifications(cfg, [primary, secondary])
            reply(gh, 11)
            reply(gh, 12)
            gh.get_issue.return_value = replace(gh.get_issue.return_value, state="closed")
            await notifications.poll(chat.app.bot, gh)
            await notifications.poll(chat.app.bot, gh)
            assert len(chat.sent) == 1
            assert chat.sent[0]["chat_id"] == GUEST
            text = chat.sent[0]["text"]
            assert "已关闭" in text and "#7" in text and "@dev" in text
            assert "回复 10" not in text and "回复 11" in text and "回复 12" in text
            assert gh.replies[-1].url in text
            gh.get_issue.return_value = replace(gh.get_issue.return_value, state="open")
            await notifications.poll(chat.app.bot, gh)
            assert "重新打开" in chat.sent[-1]["text"] and "回复 12" not in chat.sent[-1]["text"]
            primary.close()

    asyncio.run(run())


def test_first_reply_opt_out_and_reenable_without_backlog(chat):
    async def run():
        cfg, store = chat.bot.cfg, chat.bot.store
        gh = github()
        notifications = Notifications(cfg, [store])
        submitted(store, cfg.github_repo, 7, OWNER)
        notifications.created(OWNER, 7)
        reply(gh, 1)
        async with chat.app:
            await notifications.poll(chat.app.bot, gh)
            assert "回复 1" in chat.sent[0]["text"]
            assert not await notifications.set_subscription(gh, OWNER, 7, False)
            notifications = Notifications(cfg, [store])
            assert not notifications.subscribed(OWNER, 7)
            reply(gh, 2)
            await notifications.poll(chat.app.bot, gh)
            assert await notifications.set_subscription(gh, OWNER, 7, True)
            await notifications.poll(chat.app.bot, gh)
            assert len(chat.sent) == 1
            gh.replies.pop()
            reply(gh, 3)  # Same count, but a new comment replaced a deleted one.
            await notifications.poll(chat.app.bot, gh)
            assert len(chat.sent) == 2
            assert "回复 3" in chat.sent[-1]["text"] and "回复 2" not in chat.sent[-1]["text"]

    asyncio.run(run())


@EXTRA
def test_recipient_failures_retry_independently_and_revoked_users_are_skipped(chat):
    async def run():
        cfg, store = chat.bot.cfg, chat.bot.store
        gh = github()
        notifications = Notifications(cfg, [store])
        for user in (OWNER, GUEST):
            assert await notifications.set_subscription(gh, user, 7, True)
        assert not Notifications(replace(cfg, github_repo="another/repo"), [store]).subscribed(OWNER, 7)
        reply(gh, 1)
        bot = SimpleNamespace(send_message=AsyncMock(side_effect=[Forbidden("blocked"), None]))
        await notifications.poll(bot, gh)
        failed, delivered = [call.kwargs["chat_id"] for call in bot.send_message.await_args_list]
        assert {failed, delivered} == {OWNER, GUEST}
        async with chat.app:
            await Notifications(cfg, [store]).poll(chat.app.bot, gh)
            assert [m["chat_id"] for m in chat.sent] == [failed]
            reply(gh, 2)
            restricted = Notifications(replace(cfg, extra_chat_ids=frozenset()), [store])
            await restricted.poll(chat.app.bot, gh)
            assert [m["chat_id"] for m in chat.sent] == [failed, OWNER]
            assert not restricted.subscribed(GUEST, 7)

    asyncio.run(run())


def test_invalid_target_and_failed_reads_never_advance_delivery(chat):
    async def run():
        gh = github()
        notifications = Notifications(chat.bot.cfg, [chat.bot.store])
        gh.get_issue.side_effect = GitHubError("不能订阅 Pull Request。")
        with pytest.raises(GitHubError):
            await notifications.set_subscription(gh, OWNER, 7, True)
        assert not notifications.subscribed(OWNER, 7)
        gh.get_issue.side_effect = None
        await notifications.set_subscription(gh, OWNER, 7, True)
        reply(gh, 1)
        comment = gh.replies.pop()
        async with chat.app:
            await notifications.poll(chat.app.bot, gh)
            assert not chat.sent
            gh.replies.append(comment)
            await notifications.poll(chat.app.bot, gh)
            assert "回复 1" in chat.sent[0]["text"]

    asyncio.run(run())


def test_unsubscribe_during_delivery_is_not_reverted(chat):
    async def run():
        gh = github()
        notifications = Notifications(chat.bot.cfg, [chat.bot.store])
        submitted(chat.bot.store, chat.bot.cfg.github_repo, 7, OWNER)
        notifications.created(OWNER, 7)
        reply(gh, 1)

        async def unsubscribe(**kwargs):
            await notifications.set_subscription(gh, OWNER, 7, False)

        await notifications.poll(SimpleNamespace(send_message=unsubscribe), gh)
        assert not notifications.subscribed(OWNER, 7)

    asyncio.run(run())


def test_rotating_batches_reach_later_issues_even_when_first_read_fails(chat, monkeypatch):
    async def run():
        monkeypatch.setattr("huginn.notifications._BATCH", 1)
        notifications = Notifications(chat.bot.cfg, [chat.bot.store])
        gh = github()
        notifications.created(OWNER, 6)
        notifications.created(OWNER, 7)
        reply(gh, 1)
        gh.get_issue.side_effect = [GitHubError("无法访问"), gh.get_issue.return_value]
        async with chat.app:
            await notifications.poll(chat.app.bot, gh)
            assert not chat.sent
            await notifications.poll(chat.app.bot, gh)
            assert "#7" in chat.sent[0]["text"]

    asyncio.run(run())


@pytest.mark.parametrize("github_limit", [True, False])
def test_rate_limit_pauses_reads_and_preserves_cursor(chat, monkeypatch, github_limit):
    async def run():
        gh = github()
        now = 10
        monkeypatch.setattr("huginn.notifications.time", SimpleNamespace(monotonic=lambda: now))
        notifications = Notifications(chat.bot.cfg, [chat.bot.store])
        await notifications.set_subscription(gh, OWNER, 7, True)
        reply(gh, 1)
        bot = SimpleNamespace(send_message=AsyncMock(side_effect=RetryAfter(30)))
        if github_limit:
            gh.get_issue.side_effect = GitHubError("限流", retry_after=30)
        await notifications.poll(bot, gh)
        gh.get_issue.side_effect = None
        gh.get_issue.reset_mock()
        async with chat.app:
            await notifications.poll(chat.app.bot, gh)
            gh.get_issue.assert_not_awaited()
            now += 31
            await notifications.poll(chat.app.bot, gh)
            assert "回复 1" in chat.sent[0]["text"]

    asyncio.run(run())
