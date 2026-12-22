"""Feature votes shared within one Telegram chat and topic, never across them."""

from __future__ import annotations

import re
import sqlite3
import unicodedata

from telegram import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions, Message
from telegram.constants import ChatType

from .config import Config
from .control import Access
from .redact import redact
from .store import Store

_PAGE = 8
_MAX_OPEN = 100
_NO_PREVIEW = LinkPreviewOptions(is_disabled=True)
_HELP = "用 /vote 需求标题 发起投票，/rank 查看本话题排行。发起人或管理员可用 /vote close 编号 结束投票。"
_SCHEMA = """
-- Never recycle a closed proposal's ID: its buttons may still exist in Telegram.
CREATE TABLE IF NOT EXISTS proposals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat INTEGER NOT NULL,
    topic INTEGER NOT NULL,
    creator INTEGER NOT NULL,
    title TEXT NOT NULL,
    normalized TEXT NOT NULL,
    UNIQUE(chat, topic, normalized)
);
CREATE TABLE IF NOT EXISTS ballots (
    proposal INTEGER NOT NULL REFERENCES proposals(id) ON DELETE CASCADE,
    voter INTEGER NOT NULL,
    PRIMARY KEY(proposal, voter)
) WITHOUT ROWID;
"""
_SELECT = """
SELECT id, title, creator, (SELECT COUNT(*) FROM ballots WHERE proposal = proposals.id) AS votes
FROM proposals WHERE chat = ? AND topic = ?
"""


def _scope(msg: Message) -> tuple[int, int]:
    return msg.chat_id, (msg.message_thread_id or 0) if msg.is_topic_message else 0


def _button(label: str, action: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(label, callback_data=f"vote:{action}")


def _card(row: sqlite3.Row, delta: int = 0) -> tuple[str, InlineKeyboardMarkup]:
    number = row["id"]
    text = (f"功能需求 #{number} · {row['votes'] + delta} 票\n{row['title']}\n\n"
            f"每人一票，再点撤回。发起人或管理员可用 /vote close {number} 结束投票。")
    return text, InlineKeyboardMarkup([[
        _button("支持 / 撤回", f"toggle:{number}"), _button("查看排行", "page:0"),
    ]])


class Votes:
    def __init__(self, cfg: Config, store: Store, access: Access):
        self.admins = cfg.admin_ids
        self.access = access
        self.db = store.db
        self.db.executescript(_SCHEMA)

    def _allowed(self, msg: Message, user: int) -> bool:
        return (self.access.allowed(user, msg.chat_id) and not msg.forward_origin and (
            msg.chat.type in (ChatType.GROUP, ChatType.SUPERGROUP)
            or (msg.chat.type == ChatType.PRIVATE and msg.chat_id == user)
        ))

    def _page(self, msg: Message, page: int) -> tuple[str, InlineKeyboardMarkup | None]:
        rows = self.db.execute(
            _SELECT + " ORDER BY votes DESC, id LIMIT ? OFFSET ?", (*_scope(msg), _PAGE + 1, page * _PAGE),
        ).fetchall()
        if not rows:
            if page:
                return self._page(msg, 0)
            return "这里还没有进行中的功能投票。\n" + _HELP, None
        lines = [f"功能需求排行 · 第 {page + 1} 页"]
        buttons = []
        for rank, row in enumerate(rows[:_PAGE], page * _PAGE + 1):
            number, title = row["id"], row["title"]
            lines.append(f"{rank}. #{number} · {row['votes']} 票 · {title}")
            buttons.append([_button(f"查看 #{number} · {title[:22]}", f"open:{number}")])
        nav = []
        if page:
            nav.append(_button("上一页", f"page:{page - 1}"))
        if len(rows) > _PAGE:
            nav.append(_button("下一页", f"page:{page + 1}"))
        if nav:
            buttons.append(nav)
        return "\n".join([*lines, "", _HELP]), InlineKeyboardMarkup(buttons)

    async def rank(self, msg: Message, user: int) -> None:
        if self._allowed(msg, user):
            text, keyboard = self._page(msg, 0)
            await msg.reply_text(text, reply_markup=keyboard, link_preview_options=_NO_PREVIEW)

    async def command(self, msg: Message, command: str, arg: str) -> None:
        if not msg.from_user or msg.sender_chat or not self._allowed(msg, msg.from_user.id):
            return
        user = msg.from_user.id
        arg = arg.strip()
        if command == "rank" or not arg or arg.casefold() == "list":
            await self.rank(msg, user)
            return
        scope = _scope(msg)
        if arg.split(maxsplit=1)[0].casefold() == "close":
            match = re.fullmatch(r"close\s+#?([1-9][0-9]{0,18})", arg, re.I)
            if not match:
                await msg.reply_text("用法：/vote close 编号")
                return
            row = self.db.execute(_SELECT + " AND id = ?", (*scope, match[1])).fetchone()
            if not row:
                await msg.reply_text("这里没有这项投票，或投票已结束。")
            elif user != row["creator"] and user not in self.admins:
                await msg.reply_text("只有发起人或管理员可以结束投票。")
            else:
                self.db.execute("DELETE FROM proposals WHERE id = ?", (row["id"],))
                await msg.reply_text(f"投票 #{row['id']} 已结束 · {row['votes']} 票\n{row['title']}",
                                     link_preview_options=_NO_PREVIEW)
            return

        title = " ".join(arg.split())
        if len(title) > 120 or not title.isprintable():
            await msg.reply_text("请用 1 至 120 个可显示字符描述需求。")
            return
        normalized = unicodedata.normalize("NFKC", title)
        if redact(normalized) != normalized:
            await msg.reply_text("请移除标题中的敏感信息后再发起投票。")
            return
        key = normalized.casefold()
        row = self.db.execute(_SELECT + " AND normalized = ?", (*scope, key)).fetchone()
        if not row:
            total, mine = self.db.execute(
                "SELECT COUNT(*), SUM(creator = ?) FROM proposals WHERE chat = ? AND topic = ?",
                (user, *scope),
            ).fetchone()
            if total >= _MAX_OPEN or (mine or 0) >= 5:
                await msg.reply_text("这里同时最多开放 100 项投票，每人最多发起 5 项。请先结束旧投票。")
                return
            row = self.db.execute(
                "INSERT INTO proposals(chat, topic, creator, title, normalized) VALUES (?, ?, ?, ?, ?) "
                "RETURNING id, title, 0 AS votes", (*scope, user, title, key),
            ).fetchone()
        text, keyboard = _card(row)
        await msg.reply_text(text, reply_markup=keyboard, link_preview_options=_NO_PREVIEW)

    async def callback(self, query: CallbackQuery, rest: str) -> None:
        msg, user = query.message, query.from_user.id
        if not isinstance(msg, Message) or not self._allowed(msg, user):
            await query.answer("没有权限。", show_alert=True)
            return
        # Telegram clients can supply data other than the buttons on this message.
        match = re.fullmatch(r"(toggle|open|page):([0-9]{1,19})", rest)
        if not match or not msg.reply_markup or not any(
            button.callback_data == f"vote:{rest}" for line in msg.reply_markup.inline_keyboard for button in line
        ):
            await query.answer("按钮已失效，请重新发送 /rank。", show_alert=True)
            return
        action, value = match.groups()
        notice = None
        if action == "page":
            if int(value) * _PAGE >= _MAX_OPEN:
                await query.answer("页码无效。", show_alert=True)
                return
            text, keyboard = self._page(msg, int(value))
        else:
            row = self.db.execute(_SELECT + " AND id = ?", (*_scope(msg), value)).fetchone()
            if not row:
                await query.answer("投票已结束或不属于这里。", show_alert=True)
                return
            delta = 0
            if action == "toggle":
                # No await between the scope check and mutation on the event loop's single connection.
                ballot = (row["id"], user)
                if self.db.execute("DELETE FROM ballots WHERE proposal = ? AND voter = ?", ballot).rowcount:
                    delta, notice = -1, "已撤回支持。"
                else:
                    self.db.execute("INSERT INTO ballots(proposal, voter) VALUES (?, ?)", ballot)
                    delta, notice = 1, "已支持。"
            text, keyboard = _card(row, delta)
        await query.answer(notice)
        if msg.text != text or msg.reply_markup != keyboard:
            await query.edit_message_text(text, reply_markup=keyboard, link_preview_options=_NO_PREVIEW)
