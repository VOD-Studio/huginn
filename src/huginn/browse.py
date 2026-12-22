"""GitHub search, discussion pages and private subscription controls."""

from __future__ import annotations

import asyncio
import re
import secrets
from typing import TYPE_CHECKING
from urllib.parse import urlencode

from httpx import HTTPError
from telegram import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions, Message
from telegram.error import BadRequest, Forbidden

from .github import GitHubError
from .redact import redact

if TYPE_CHECKING:
    from .app import Huginn

NO_PREVIEW = LinkPreviewOptions(is_disabled=True)
COMMANDS = ("search", "detail", "subscribe", "unsubscribe")
_SEARCH = re.compile(r"(?:请)?(?:帮我)?(?:搜索|搜一下|查找|搜搜)\s*(?:和|与|关于)?\s*(.+?)(?:\s*(?:有关|相关)?的?\s*(?:问题|issues?))?[。？?]*", re.I)
_TARGET = re.compile(
    r"(?:请)?(?:帮我)?(查看|看看|打开|订阅|关注|取消订阅|取消关注)\s*(?:issue\s*)?#([1-9][0-9]{0,9})"
    r"(?:\s*的?\s*(?:详情|讨论进度|讨论|进度|评论|最新进展|回复))?[。？?]*", re.I,
)


def browse_request(text: str) -> tuple[str, str] | None:
    text = text.strip()
    if match := _SEARCH.fullmatch(text):
        if re.search(r"issue|问题", text, re.I):
            return "search", match[1].strip()
    if match := _TARGET.fullmatch(text):
        action = {"订阅": "subscribe", "关注": "subscribe", "取消订阅": "unsubscribe", "取消关注": "unsubscribe"}
        return action.get(match[1], "detail"), match[2]
    return None


class IssueBrowser:
    def __init__(self):
        self.searches: dict[tuple[int, str], str] = {}

    async def handle(self, app: Huginn, msg: Message, action: str, arg: str) -> None:
        user = msg.from_user.id
        if user not in app.access.users:
            # Never publish the private discussion view or personal subscription state to a group.
            term = arg.strip()
            if action == "search" and 0 < len(term) <= 150:
                query = urlencode({"q": f"is:issue {redact(term)}"})
                url = f"https://github.com/{app.cfg.github_repo}/issues?{query}"
            elif action == "detail" and re.fullmatch(r"#?[1-9][0-9]{0,9}", term):
                url = app._issue_url(int(term.lstrip("#")))
            elif action in ("subscribe", "unsubscribe"):
                await msg.reply_text("订阅通知需要私聊权限，请联系管理员授权。")
                return
            else:
                await msg.reply_text("用法：/search 关键词（最多 150 字）或 /detail 123。")
                return
            await msg.reply_text(url, link_preview_options=NO_PREVIEW)
            return
        if not app.github:
            await msg.reply_text("还没配置 GITHUB_TOKEN，暂时无法查询。")
            return
        arg = arg.strip()
        keyboard = None
        try:
            if action == "search":
                if not arg or len(arg) > 150:
                    await msg.reply_text("用法：/search 关键词（最多 150 字）")
                    return
                token = secrets.token_urlsafe(8)
                key = (user, token)
                self.searches[key] = redact(arg)
                asyncio.get_running_loop().call_later(900, self.searches.pop, key, None)
                text, keyboard = await self._search(app, user, token, 1)
            else:
                if not re.fullmatch(r"#?[1-9][0-9]{0,9}", arg):
                    await msg.reply_text(f"用法：/{action} 123")
                    return
                number = int(arg.lstrip("#"))
                if action == "detail":
                    text, keyboard = await self._detail(app, user, number)
                else:
                    enabled = await app.notifications.set_subscription(app.github, user, number, action == "subscribe")
                    text = self._notice(number, enabled)
        except (GitHubError, HTTPError):
            await msg.reply_text("GitHub 请求失败，请检查编号、搜索词或稍后重试。")
            return
        try:
            await msg.get_bot().send_message(user, text, reply_markup=keyboard, link_preview_options=NO_PREVIEW)
        except (Forbidden, BadRequest):
            await msg.reply_text("无法发送私聊消息，请先私聊我发送 /start 再试。")
            return
        if msg.chat_id != user:
            await msg.reply_text("结果已发到私聊。")

    @staticmethod
    def _notice(number: int, enabled: bool) -> str:
        return f"已订阅 #{number}，新评论和状态变化会通过私聊通知。" if enabled else f"已取消订阅 #{number}。"

    async def _search(self, app: Huginn, user: int, token: str, page: int):
        term = self.searches[user, token]
        issues, more = await app.github.search_issues(term, page=page)
        lines = [f"搜索「{term}」 · 第 {page} 页"]
        rows = []
        for issue in issues:
            n = issue.number
            state = "已关闭" if issue.state == "closed" else "开放中"
            lines.append(f"#{n} · {state} · {issue.title[:256]}")
            rows.append([
                InlineKeyboardButton(f"详情 #{n}", callback_data=f"b:show:{n}"),
                InlineKeyboardButton("GitHub", url=app._issue_url(n)),
            ])
        if not issues:
            lines.append("没有匹配的 issue。")
        nav = []
        if page > 1:
            nav.append(InlineKeyboardButton("上一页", callback_data=f"b:search:{token}:{page - 1}"))
        if more:
            nav.append(InlineKeyboardButton("下一页", callback_data=f"b:search:{token}:{page + 1}"))
        if nav:
            rows.append(nav)
        return "\n\n".join(lines), InlineKeyboardMarkup(rows) if rows else None

    async def _detail(self, app: Huginn, user: int, n: int, page: int = 0):
        issue = await app.github.get_issue(n)
        closed = issue.state == "closed"
        state = "已关闭" if closed else "开放中"
        labels = ", ".join(issue.labels) or "无"
        lines = [f"#{n} · {state} · {redact(issue.title)[:256]}\n标签：{labels[:180]} · {issue.comments} 条评论"]
        rows = []
        if not page:
            body = redact(issue.body) or "（暂无正文）"
            lines.append(body[:1700] + ("…（完整正文见 GitHub）" if len(body) > 1700 else ""))
        if issue.comments:
            last = (issue.comments + 2) // 3
            current = min(page or last, last)
            comments = await app.github.issue_comments(n, page=current, per_page=3)
            lines.append(f"讨论 · {current}/{last} 页")
            for comment in comments:
                body = redact(comment.body)
                lines.append(f"{comment.author[:60]} · {comment.created_at[:10]}\n{body[:300]}{'…' if len(body) > 300 else ''}")
            nav = []
            if current > 1:
                nav.append(InlineKeyboardButton("较早评论", callback_data=f"b:show:{n}:{current - 1}"))
            if current < last:
                nav.append(InlineKeyboardButton("较新评论", callback_data=f"b:show:{n}:{current + 1}"))
            if page:
                nav.append(InlineKeyboardButton("正文", callback_data=f"b:body:{n}"))
            if nav:
                rows.append(nav)
        watching = app.notifications.subscribed(user, n)
        rows.append([
            InlineKeyboardButton("GitHub 原文", url=app._issue_url(n)),
            InlineKeyboardButton("追加评论", callback_data=f"a:comment:{n}"),
            InlineKeyboardButton("取消订阅" if watching else "订阅", callback_data=f"b:{'off' if watching else 'on'}:{n}"),
        ])
        if app._can_edit_issue(user, n):
            rows.append([
                InlineKeyboardButton("编辑", callback_data=f"i:edit:{n}"),
                InlineKeyboardButton("重新打开" if closed else "关闭", callback_data=f"a:{'reopen' if closed else 'close'}:{n}"),
            ])
        return "\n\n".join(lines), InlineKeyboardMarkup(rows)

    async def callback(self, app: Huginn, query: CallbackQuery, rest: str) -> None:
        user = query.from_user.id
        if query.message.chat_id != user or user not in app.access.users or not app.github:
            await query.answer("无法操作。", show_alert=True)
            return
        search = re.fullmatch(r"search:([\w-]+):([1-9][0-9]{0,2})", rest)
        target = re.fullmatch(r"(show|body|on|off):([1-9][0-9]{0,9})(?::([1-9][0-9]{0,8}))?", rest)
        if (search and (user, search[1]) not in self.searches) or not (search or target):
            await query.answer("搜索已过期，请重新查询。", show_alert=True)
            return
        await query.answer()
        try:
            if search:
                text, keyboard = await self._search(app, user, search[1], int(search[2]))
            else:
                action, n, page = target[1], int(target[2]), int(target[3] or 0)
                if action in ("on", "off"):
                    enabled = await app.notifications.set_subscription(app.github, user, n, action == "on")
                    await query.message.reply_text(self._notice(n, enabled))
                text, keyboard = await self._detail(app, user, n, page)
                if action == "show" and not page:
                    await query.message.reply_text(text, reply_markup=keyboard, link_preview_options=NO_PREVIEW)
                    return
            await query.edit_message_text(text, reply_markup=keyboard, link_preview_options=NO_PREVIEW)
        except (GitHubError, HTTPError):
            await query.message.reply_text("GitHub 请求失败，请检查编号或稍后重试。")
        except BadRequest as exc:
            if "not modified" not in str(exc).lower():
                raise
