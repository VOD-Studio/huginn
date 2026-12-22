"""Private GitHub updates. Ownership is implicit; delivery cursors live in the primary store."""

from __future__ import annotations

import asyncio
import logging
import time
from bisect import bisect_right
from datetime import timedelta

from httpx import HTTPError
from telegram import Bot, LinkPreviewOptions
from telegram.error import RetryAfter, TelegramError

from .config import Config
from .github import GitHub, GitHubError, GitHubIssue, IssueComment
from .store import IssueCursor, Store

log = logging.getLogger("huginn")
# At most three GitHub reads per issue, leaving quota for interactive commands.
_BATCH = 50
_INTERVAL = 180
_PREVIEW = 5
_NO_PREVIEW = LinkPreviewOptions(is_disabled=True)


async def _recent(github: GitHub, issue: GitHubIssue, *, baseline: bool) -> list[IssueComment]:
    if not issue.comments:
        return []
    page, offset = divmod(issue.comments - 1, _PREVIEW)
    latest = await github.issue_comments(issue.number, page=page + 1, per_page=_PREVIEW)
    if len(latest) != offset + 1:
        # GitHub's count and comment pages may be briefly out of sync. Never advance past a gap.
        raise GitHubError("评论数已变化，请稍后重试。")
    if not baseline and page and len(latest) < _PREVIEW:
        previous = await github.issue_comments(issue.number, page=page, per_page=_PREVIEW)
        if len(previous) != _PREVIEW:
            raise GitHubError("评论数已变化，请稍后重试。")
        latest = previous[len(latest):] + latest
    return latest


def _message(repo: str, issue: GitHubIssue, old: IssueCursor, recent: list[IssueComment]) -> str:
    changes = []
    if issue.state != old.state:
        changes.append("已关闭" if issue.state == "closed" else "已重新打开")
    replies = [comment for comment in recent if comment.id > old.last_comment]
    if replies:
        changes.append("有新回复")
    if not changes:
        return ""
    url = f"https://github.com/{repo}/issues/{issue.number}"
    lines = [f"Issue #{issue.number} {'、'.join(changes)}：{issue.title[:180]}"]
    if issue.comments - old.comments > len(replies):
        lines.append(f"仅显示最近 {len(replies)} 条回复，请打开 Issue 查看全部。")
    for comment in replies:
        body = comment.body.strip()
        excerpt = body[:240] + "…" if len(body) > 240 else body
        lines.append(f"@{comment.author}：{excerpt}")
    lines.append(replies[-1].url if replies else url)
    return "\n\n".join(lines)


class Notifications:
    def __init__(self, cfg: Config, stores: list[Store], *, users: set[int] | None = None):
        self.repo = cfg.github_repo
        self.users = users if users is not None else cfg.chat_user_ids
        self.stores = stores
        self.primary = stores[0]
        self._after = 0
        self._resume = 0.0
        # Commands can change a subscription while a poll is awaiting GitHub or Telegram.
        self._changed: set[tuple[int, int]] = set()

    def subscribed(self, user_id: int, number: int) -> bool:
        if user_id not in self.users or not 0 < number < 2**63:
            return False
        enabled = self.primary.subscription(self.repo, number, user_id)
        if enabled is not None:
            return enabled
        url = f"https://github.com/{self.repo}/issues/{number}"
        return any(store.owns_issue(user_id, url) for store in self.stores)

    def created(self, user_id: int, number: int) -> None:
        if user_id in self.users and self.primary.subscription(self.repo, number, user_id) is None:
            self.primary.set_subscription(self.repo, number, user_id, IssueCursor("open", "", 0, 0))
            self._changed.add((user_id, number))

    async def set_subscription(self, github: GitHub, user_id: int, number: int, enabled: bool) -> bool:
        if user_id not in self.users or not 0 < number < 2**63:
            raise GitHubError("没有权限或 Issue 编号无效。")
        active = self.subscribed(user_id, number)
        # An existing subscription can always be muted, even if the issue was removed.
        if not enabled and active:
            self.primary.set_subscription(self.repo, number, user_id, None)
        else:
            issue = await github.get_issue(number)  # Also rejects pull requests and redirects.
            if not enabled or active:
                return self.subscribed(user_id, number)
            recent = await _recent(github, issue, baseline=True)
            cursor = IssueCursor(issue.state, issue.updated_at, issue.comments, recent[-1].id if recent else 0)
            self.primary.set_subscription(self.repo, number, user_id, cursor)
        self._changed.add((user_id, number))
        return enabled

    def _targets(self) -> dict[int, dict[int, IssueCursor | None]]:
        targets: dict[int, dict[int, IssueCursor | None]] = {}
        for store in self.stores:
            for number, user in store.issue_owners(self.repo):
                if user in self.users:
                    targets.setdefault(number, {})[user] = None  # Legacy owner: baseline silently.
        for number, user, cursor in self.primary.subscriptions(self.repo):
            if user not in self.users:
                continue
            if cursor:
                targets.setdefault(number, {})[user] = cursor
            elif number in targets:
                targets[number].pop(user, None)
                if not targets[number]:
                    del targets[number]
        return targets

    async def _notify(self, bot: Bot, github: GitHub, number: int, users: dict[int, IssueCursor | None]) -> None:
        issue = await github.get_issue(number)
        if all(old and (old.updated_at, old.comments, old.state) == (issue.updated_at, issue.comments, issue.state)
               for old in users.values()):
            return
        recent = await _recent(github, issue, baseline=not any(users.values()))
        last = recent[-1].id if recent else 0
        for user, old in users.items():
            if user not in self.users or (user, number) in self._changed:
                continue
            # Keep a high-water mark even when the latest comment has been deleted.
            cursor = IssueCursor(issue.state, issue.updated_at, issue.comments, max(last, old.last_comment if old else 0))
            if cursor == old:
                continue
            text = _message(self.repo, issue, old, recent) if old else ""
            if text:
                try:
                    await bot.send_message(chat_id=user, text=text, link_preview_options=_NO_PREVIEW)
                except RetryAfter:
                    raise
                except TelegramError as exc:
                    log.warning("Issue #%d 私聊通知失败：%s", number, type(exc).__name__)
                    continue
            if (user, number) not in self._changed:
                self.primary.set_subscription(self.repo, number, user, cursor)

    async def poll(self, bot: Bot, github: GitHub) -> None:
        if time.monotonic() < self._resume:
            return
        self._changed.clear()
        targets = self._targets()
        numbers = sorted(targets)
        start = bisect_right(numbers, self._after)
        for i in range(min(_BATCH, len(numbers))):
            number = numbers[(start + i) % len(numbers)]
            self._after = number
            try:
                await self._notify(bot, github, number, targets[number])
            except RetryAfter as exc:
                delay = exc.retry_after
                self._resume = time.monotonic() + (delay.total_seconds() if isinstance(delay, timedelta) else delay)
                return
            except (GitHubError, HTTPError) as exc:
                if isinstance(exc, GitHubError) and exc.retry_after is not None:
                    self._resume = time.monotonic() + exc.retry_after
                    return
                log.warning("Issue #%d 获取通知失败：%s", number, type(exc).__name__)

    async def run(self, bot: Bot, github: GitHub) -> None:
        while True:
            try:
                await self.poll(bot, github)
            except Exception:
                # A malformed response or storage failure must not permanently stop the worker.
                log.exception("Issue 通知轮询失败")
            await asyncio.sleep(max(_INTERVAL, self._resume - time.monotonic()))
