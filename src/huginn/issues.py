"""Private, paginated views of issues submitted through Huginn."""

from __future__ import annotations

import asyncio
import heapq
import html
import re
from collections.abc import Iterable
from itertools import groupby, islice

from httpx import HTTPError
from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from .github import GitHub, GitHubError, GitHubIssue
from .store import Store

PAGE_SIZE = 5
_STATES = {"open": "开放中", "closed": "已关闭"}
SCOPES = frozenset({"mine", "all", "mine_open", "mine_closed", "all_open", "all_closed"})
_QUERY = re.compile(
    r"(?:请)?(?:帮我)?(?:列出|看看|查看|显示|查询|列一下|查一下)?"
    r"(我|所有人|大家|全部|所有)(?:提交过|提交|创建过|创建|提过)?的?(?:所有|全部)?"
    r"(?:(?P<open>(?:还没|尚未|未|没有|没)(?:解决|关闭)|开放中?|open)"
    r"|(?P<closed>已(?:经)?(?:解决|关闭)|closed))?的?"
    r"(?:(?:github)?issues?|问题)(?:列表|有哪些)?[？?。！!]*"
)


def _scope(owner: str, state: str | None) -> str:
    return f"{owner}_{state}" if state else owner


def parse_scope(args: list[str]) -> str | None:
    owner = "mine"
    if args and args[0].lower() in ("mine", "all"):
        owner = args[0].lower()
        args = args[1:]
    if not args:
        return owner
    if len(args) == 1 and args[0].lower() in _STATES:
        return _scope(owner, args[0].lower())
    return None


def issue_scope(text: str) -> str | None:
    match = _QUERY.fullmatch("".join(text.lower().split()))
    if not match:
        return None
    owner = "mine" if match[1] == "我" else "all"
    return _scope(owner, match.lastgroup)


async def issue_page(
    stores: Iterable[Store], github: GitHub | None, repo: str, user_id: int, scope: str, page: int, *, admin: bool,
) -> tuple[str, InlineKeyboardMarkup | None]:
    target, _, state = scope.partition("_")
    owner = None if admin and target == "all" else user_id
    streams = (store.issue_numbers(repo, owner) for store in stores)
    ordered = heapq.merge(*streams, reverse=True)
    unique = (number for number, _ in groupby(ordered))
    start = page * PAGE_SIZE
    limited = False

    async def fetch(number: int) -> GitHubIssue | None:
        nonlocal limited
        if github is None or limited:
            return None
        try:
            return await github.get_issue(number)
        except GitHubError as exc:
            if exc.retry_after is not None:
                limited = True
            return None
        except HTTPError:
            return None

    entries: list[tuple[int, GitHubIssue | None]] = []
    more = incomplete = False
    if not state:
        numbers = list(islice(unique, start, start + PAGE_SIZE + 1))
        more = len(numbers) > PAGE_SIZE
        if more:
            numbers.pop()
        entries.extend(zip(numbers, await asyncio.gather(*(fetch(n) for n in numbers))))
    elif github is not None:
        # State lives on GitHub. Count matching submissions, not raw local rows.
        while batch := list(islice(unique, PAGE_SIZE)):
            issues = await asyncio.gather(*(fetch(n) for n in batch))
            for issue in issues:
                if issue is None:
                    incomplete = True
                elif issue.state == state:
                    if start:
                        start -= 1
                    elif len(entries) == PAGE_SIZE:
                        more = True
                        break
                    else:
                        entries.append((issue.number, issue))
            if more or limited:
                break

    title = "我提交的 issue" if owner is not None else "全部提交的 issue"
    if state:
        title += f" · {_STATES[state]}"
    lines = [f"<b>{title}</b> · 第 {page + 1} 页"]
    for number, issue in entries:
        if issue is None:
            detail = "未配置 GitHub，无法获取详情" if github is None else "暂时无法获取详情"
        else:
            detail = f"{_STATES[issue.state]} · {html.escape(issue.title[:256])}"
        lines.append(f"#{number} · {detail}")
    if state and github is None:
        lines.append("未配置 GitHub，无法按状态筛选。")
    elif limited:
        lines.append("已达到 GitHub 请求上限，结果可能不完整，请稍后再试。")
    elif incomplete:
        lines.append("部分提交暂时无法获取状态，筛选结果可能不完整。")
    elif not entries:
        lines.append("没有符合条件的提交记录。" if state else "没有找到提交记录。")
    rows = [
        [
            InlineKeyboardButton(f"打开 #{n}", url=f"https://github.com/{repo}/issues/{n}"),
            InlineKeyboardButton(f"编辑 #{n}", callback_data=f"i:edit:{n}"),
            InlineKeyboardButton(f"详情 #{n}", callback_data=f"b:show:{n}"),
        ]
        for n, _ in entries
    ]
    rows.append([
        InlineKeyboardButton(label, callback_data=f"i:{_scope(target, key)}:0")
        for key, label in (("", "全部状态"), *_STATES.items()) if key != state
    ])
    nav = []
    if page:
        nav.append(InlineKeyboardButton("上一页", callback_data=f"i:{scope}:{page - 1}"))
    if more:
        nav.append(InlineKeyboardButton("下一页", callback_data=f"i:{scope}:{page + 1}"))
    if nav:
        rows.append(nav)
    if admin:
        label, target = ("全部提交", "all") if owner is not None else ("我的提交", "mine")
        rows.append([InlineKeyboardButton(label, callback_data=f"i:{_scope(target, state)}:0")])
    return "\n\n".join(lines), InlineKeyboardMarkup(rows)
