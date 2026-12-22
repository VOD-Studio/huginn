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

from .github import GitHub, GitHubError
from .store import Store

PAGE_SIZE = 5
_QUERY = re.compile(
    r"(?:请)?(?:帮我)?(?:列出|看看|查看|显示|查询|列一下|查一下)?"
    r"(我|所有人|大家|全部)(?:提交过|提交|创建过|创建|提过)?的?(?:所有|全部)?(?:github)?issues?(?:列表|有哪些)?[？?。！!]*"
)


def issue_scope(text: str) -> str | None:
    match = _QUERY.fullmatch("".join(text.lower().split()))
    if match:
        return "mine" if match[1] == "我" else "all"
    return None


async def issue_page(
    stores: Iterable[Store], github: GitHub | None, repo: str, user_id: int, scope: str, page: int, *, admin: bool,
) -> tuple[str, InlineKeyboardMarkup | None]:
    owner = None if admin and scope == "all" else user_id
    streams = (store.issue_numbers(repo, owner) for store in stores)
    ordered = heapq.merge(*streams, reverse=True)
    unique = (number for number, _ in groupby(ordered))
    start = page * PAGE_SIZE
    numbers = list(islice(unique, start, start + PAGE_SIZE + 1))
    more = len(numbers) > PAGE_SIZE
    if more:
        numbers.pop()

    async def describe(number: int) -> str:
        if github is None:
            return f"#{number} · 未配置 GitHub，无法获取详情"
        try:
            issue = await github.get_issue(number)
        except (GitHubError, HTTPError):
            return f"#{number} · 暂时无法获取详情"
        state = "已关闭" if issue.state == "closed" else "开放中"
        return f"#{number} · {state} · {html.escape(issue.title[:256])}"

    title = "我提交的 issue" if owner is not None else "全部提交的 issue"
    lines = [f"<b>{title}</b> · 第 {page + 1} 页"]
    if numbers:
        lines.extend(await asyncio.gather(*(describe(n) for n in numbers)))
    else:
        lines.append("没有找到提交记录。")
    rows = [
        [
            InlineKeyboardButton(f"打开 #{n}", url=f"https://github.com/{repo}/issues/{n}"),
            InlineKeyboardButton(f"编辑 #{n}", callback_data=f"i:edit:{n}"),
        ]
        for n in numbers
    ]
    nav = []
    if page:
        nav.append(InlineKeyboardButton("上一页", callback_data=f"i:{scope}:{page - 1}"))
    if more:
        nav.append(InlineKeyboardButton("下一页", callback_data=f"i:{scope}:{page + 1}"))
    if nav:
        rows.append(nav)
    if admin:
        label, target = ("全部提交", "all") if owner is not None else ("我的提交", "mine")
        rows.append([InlineKeyboardButton(label, callback_data=f"i:{target}:0")])
    return "\n\n".join(lines), InlineKeyboardMarkup(rows) if rows else None
