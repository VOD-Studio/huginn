"""Short-lived confirmations for public comments and issue state changes."""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from httpx import HTTPError
from telegram import CallbackQuery, ForceReply, InlineKeyboardButton, InlineKeyboardMarkup, Message
from telegram.constants import ChatType

from .github import GitHubError, GitHubIssue, IssueConflict
from .redact import redact

if TYPE_CHECKING:
    from .app import Huginn


_LABEL = {"comment": "发表评论", "close": "关闭", "reopen": "重新打开"}
_STATE = {"close": "closed", "reopen": "open"}
_NUMBER = r"([1-9][0-9]{0,9})(?![0-9])"
_COMMAND = re.compile(r"^/(comment|close|reopen)(?:@\w+)?(?:\s+|$)", re.I)
_ARG = re.compile(r"#?" + _NUMBER + r"(?=$|[\s:：,，])")
_PREFIX = r"^(?:请\s*)?(?:帮我\s*)?"
_VERB = r"((?:补充|追加|添加|发表|发|写)?(?:一条)?评论|关闭|重新打开|重开)"
_TARGET = r"(?:issue\s*)?#" + _NUMBER
_DIRECT = re.compile(_PREFIX + _VERB + r"\s*" + _TARGET, re.I)
_AFTER = re.compile(_PREFIX + r"(?:给|为|把|将|在)\s*" + _TARGET + r"\s*" + _VERB, re.I)
_PROMPT = "请回复这条消息，输入评论内容"


def _request(text: str) -> tuple[str, int, str] | None:
    if command := _COMMAND.match(text):
        action = command[1].lower()
        match = _ARG.match(text, command.end())
        if not match:
            return action, 0, ""
        number = match[1]
    else:
        if match := _DIRECT.match(text):
            verb, number = match.groups()
        elif match := _AFTER.match(text):
            number, verb = match.groups()
        else:
            return None
        action = "comment" if verb.endswith("评论") else "close" if verb == "关闭" else "reopen"
    return action, int(number), text[match.end():].lstrip(" \n\t：:，,")


@dataclass(frozen=True)
class _Preview:
    user_id: int
    action: str
    original: GitHubIssue
    body: str


class IssueActions:
    def __init__(self):
        self._prompts: dict[tuple[int, int], tuple[int, int]] = {}
        self._previews: dict[tuple[int, int], _Preview] = {}

    async def handle(self, app: Huginn, msg: Message, text: str) -> bool:
        text = text.strip()
        request = None
        reply = msg.reply_to_message
        if reply and not text.startswith("/"):
            key = (msg.chat_id, reply.message_id)
            if prompt := self._prompts.get(key):
                user_id, number = prompt
                if not app._can_draft_issue(msg) or msg.from_user.id != user_id:
                    await msg.reply_text("只有发起人可以回复此评论提示。")
                    return True
                if not text:
                    await msg.reply_text("评论不能为空，请回复原提示并输入文字。")
                    return True
                del self._prompts[key]
                request = "comment", number, text
            elif reply.from_user and reply.from_user.id == msg.get_bot().id and (reply.text or "").startswith(_PROMPT):
                await msg.reply_text("评论提示已失效，请重新发起评论。")
                return True
        if not request:
            request = _request(text)
        if not request:
            return False
        action, number, body = request
        if not app._can_draft_issue(msg):
            await msg.reply_text("无法执行此操作，请使用自己的账号直接发送。")
        elif not number:
            suffix = "评论内容" if action == "comment" else "[原因]"
            await msg.reply_text(f"用法：/{action} 123 {suffix}")
        else:
            await self._start(app, msg, msg.from_user.id, action, number, body)
        return True

    async def _start(self, app: Huginn, msg: Message, user_id: int, action: str, number: int, body: str) -> None:
        from .app import NO_PREVIEW, split_text

        if action != "comment" and not app._can_edit_issue(user_id, number):
            await msg.reply_text(f"只有提交人或管理员可以{_LABEL[action]} #{number}。")
            return
        if not app.github:
            await msg.reply_text("还没配置 GITHUB_TOKEN，暂时无法操作。")
            return
        if action == "comment" and not body:
            prompt = await msg.reply_text(
                f"{_PROMPT}（#{number}）。15 分钟内有效，预览确认后才会公开发布。",
                reply_markup=ForceReply(input_field_placeholder="输入评论内容"),
            )
            key = (msg.chat_id, prompt.message_id)
            self._prompts[key] = user_id, number
            asyncio.get_running_loop().call_later(900, self._prompts.pop, key, None)
            return
        try:
            issue = await app.github.get_issue(number)
        except (GitHubError, HTTPError, ValueError):
            await msg.reply_text(f"无法读取 #{number}，请检查编号和 GitHub 权限。")
            return
        if _STATE.get(action) == issue.state:
            await msg.reply_text(f"#{number} 已关闭。" if action == "close" else f"#{number} 已处于打开状态。")
            return

        body = redact(body)
        label = _LABEL[action]
        text = f"{label}预览 · #{number} {redact(issue.title)}\n{app._issue_url(number)}"
        if body:
            heading = "将公开发布的评论" if action == "comment" else "变更状态后将公开发布以下原因作为评论"
            text += f"\n\n{heading}：\n{body}"
        parts = split_text(text)
        for part in parts[:-1]:
            await msg.reply_text(part, link_preview_options=NO_PREVIEW)
        sent = await msg.reply_text(
            parts[-1] + "\n\n仅发起人可确认，15 分钟内有效。",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton(f"确认{label} #{number}", callback_data="a:apply"),
                InlineKeyboardButton("取消", callback_data="a:cancel"),
            ]]), link_preview_options=NO_PREVIEW,
        )
        key = (sent.chat_id, sent.message_id)
        self._previews[key] = _Preview(user_id, action, issue, body)
        asyncio.get_running_loop().call_later(900, self._previews.pop, key, None)

    async def callback(self, app: Huginn, query: CallbackQuery, rest: str) -> None:
        from .app import NO_PREVIEW

        msg, user_id = query.message, query.from_user.id
        if (
            not isinstance(msg, Message) or user_id not in app.access.users or msg.forward_origin
            or (msg.chat.type == ChatType.PRIVATE and msg.chat_id != user_id)
        ):
            await query.answer("无法操作这条消息。", show_alert=True)
            return
        action, _, value = rest.partition(":")
        if action in _LABEL and re.fullmatch(_NUMBER, value):
            await query.answer()
            await self._start(app, msg, user_id, action, int(value), "")
            return

        key = (msg.chat_id, msg.message_id)
        preview = self._previews.get(key)
        if not preview or rest not in ("apply", "cancel"):
            await query.answer("预览已失效，请重新发起操作。", show_alert=True)
            return
        number = preview.original.number
        if user_id != preview.user_id or (preview.action != "comment" and not app._can_edit_issue(user_id, number)):
            await query.answer("仅限发起人操作，且需保留相应权限。", show_alert=True)
            return
        if rest == "apply" and number in app._editing:
            await query.answer("正在更新，请稍后再试。")
            return
        # Consume before awaiting: concurrent clicks must not post the same comment twice.
        del self._previews[key]
        if rest == "cancel":
            await query.answer()
            await query.edit_message_text(f"已取消对 #{number} 的操作。")
            return
        app._editing.add(number)
        try:
            await query.answer("正在提交…")
            result = await self._apply(app, preview)
        finally:
            app._editing.discard(number)
        await query.edit_message_text(result, link_preview_options=NO_PREVIEW)

    @staticmethod
    async def _apply(app: Huginn, preview: _Preview) -> str:
        issue, action = preview.original, preview.action
        number = issue.number
        url = app._issue_url(number)
        github = app.github
        if not github:
            return "还没配置 GITHUB_TOKEN，暂时无法操作。"
        changed = ""
        try:
            if action != "comment":
                await github.set_issue_state(issue, _STATE[action])
                changed = f"已{_LABEL[action]} #{number}。"
            elif await github.get_issue(number) != issue:
                raise IssueConflict("issue changed")
            if preview.body:
                link = await github.add_comment(number, preview.body)
                return f"{changed}已发表评论：{link}"
            return f"{changed}{url}"
        except IssueConflict:
            return f"#{number} 已发生变化，请核对后重新操作：{url}"
        except (GitHubError, HTTPError, ValueError):
            operation = "发表评论" if changed else _LABEL[action]
            return f"{changed}未能确认{operation}成功，请先检查 GitHub：{url}"
