"""Live Telegram access and the private button panel shared by all admins."""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

from telegram import BotCommandScopeChat, CallbackQuery, ForceReply, InlineKeyboardButton, InlineKeyboardMarkup, Message
from telegram.constants import ChatType
from telegram.error import BadRequest, Forbidden, TelegramError
from telegram.ext import filters

from .config import Config
from .store import Store

if TYPE_CHECKING:
    from .app import Huginn

log = logging.getLogger("huginn")
_PERIODS = {"today": "今天", "month": "本月", "all": "累计"}
_PROMPTS = {
    "web": "输入公开检索词，联网搜索会将本次问题发给搜索服务，不要提供隐私信息",
    "buildlog": "输入 GitHub Actions 运行编号，脱敏错误片段会发给 AI 分析",
    "crash": "粘贴已移除隐私信息的崩溃堆栈，或直接上传 .crash / .ips 文件",
    "diagnose": "简述故障现象，不要提供密码或订阅链接",
    "remember": "输入一项简短资料，如「设备 Mate 70」「系统 HarmonyOS 6」「配置 规则模式」或「偏好 中文简答」",
    "forget": "输入要删除的项目（设备、系统、配置、偏好），或输入 all 清除全部长期记忆",
    "search": "输入要搜索的 Issue 关键词", "detail": "输入 Issue 编号", "issue": "描述要反馈的问题或需求",
    "kb": "输入想查询的项目问题", "grant": "输入要授权的 Telegram 数字 ID", "revoke": "输入要撤销的 Telegram 数字 ID",
}
_ADMIN = {
    "access", "grant", "revoke", "release", "status", "refresh", "team", "daily", "changelog", "all", "apply", "cancel",
    "builds", "buildlog",
}


class Access(filters.MessageFilter):
    """Admin identities are configuration-only. DB overrides affect chat access only."""

    def __init__(self, cfg: Config, store: Store):
        super().__init__()
        self.admins = cfg.admin_ids
        self.groups = store
        self.db = store.db
        self.db.execute("CREATE TABLE IF NOT EXISTS chat_access (user_id INTEGER PRIMARY KEY, allowed INTEGER NOT NULL)")
        # Never promote a group sender to the private chat / notification list.
        self.users = set(cfg.chat_user_ids)
        self.blocked: set[int] = set()
        for uid, allowed in self.db.execute("SELECT user_id, allowed FROM chat_access"):
            if uid not in self.admins:
                self._update(uid, allowed)

    def _update(self, uid: int, allowed: bool) -> None:
        if allowed:
            self.users.add(uid)
            self.blocked.discard(uid)
        else:
            self.users.discard(uid)
            self.blocked.add(uid)

    def allowed(self, uid: int, chat_id: int) -> bool:
        if chat_id > 0:
            return uid == chat_id and uid in self.users
        return uid in self.users or (uid not in self.blocked and self.groups.is_enabled(chat_id))

    def filter(self, message: Message) -> bool:
        sender = message.from_user
        return bool(sender and not sender.is_bot and not message.sender_chat
                    and message.chat.type in (ChatType.PRIVATE, ChatType.GROUP, ChatType.SUPERGROUP)
                    and self.allowed(sender.id, message.chat_id))

    def set(self, uid: int, allowed: bool) -> None:
        if uid in self.admins or not 0 < uid < 2**52:
            raise ValueError("不能修改此账号")
        self.db.execute("INSERT OR REPLACE INTO chat_access (user_id, allowed) VALUES (?, ?)", (uid, allowed))
        self._update(uid, allowed)


def _button(text: str, action: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text, callback_data="ui:" + action)


def _home(admin: bool) -> InlineKeyboardMarkup:
    rows = [
        [_button("我的提交", "issues"), _button("新建 Issue", "issue")],
        [_button("搜索 Issue", "search"), _button("查看详情", "detail")],
        [_button("项目知识库", "kb"), _button("我的用量", "usage:month")],
        [_button("故障诊断", "diagnose"), _button("检查配置", "check")],
        [_button("长期记忆", "memory"), _button("下载最新版本", "download")],
        [_button("联网搜索", "web"), _button("崩溃堆栈", "crash")],
        [_button("测试包", "artifacts"), _button("语音与投票", "guide")],
    ]
    if admin:
        rows.extend([
            [_button("聊天权限", "access"), _button("全员用量", "team:month")],
            [_button("发布通知", "release"), _button("更新知识库", "refresh")],
            [_button("运行状态", "status"), _button("全部提交", "all")],
            [_button("项目简报", "daily"), _button("更新日志", "changelog")],
            [_button("构建通知", "builds"), _button("分析构建日志", "buildlog")],
        ])
    return InlineKeyboardMarkup(rows)


class Panel:
    def __init__(self):
        self._prompts: dict[tuple[int, int], str] = {}
        self._changes: dict[tuple[int, int], tuple[int, bool]] = {}

    @staticmethod
    async def show(app: Huginn, msg: Message) -> None:
        user = msg.from_user.id
        admin = user in app.admins
        role = "管理员" if admin else "聊天用户"
        try:
            await msg.get_bot().send_message(
                user, f"Huginn · {role}\n{app.cfg.github_repo}\n{app.knowledge.stats()}", reply_markup=_home(admin),
            )
        except (Forbidden, BadRequest):
            await msg.reply_text("请先私聊我发送 /start，再打开 /panel。")
            return
        if msg.chat_id != user:
            await msg.reply_text("控制面板已发到私聊。")

    @staticmethod
    async def access_list(app: Huginn, msg: Message) -> None:
        from .app import split_text

        guests = sorted(app.access.users - app.access.admins)
        lines = ["已启用群的成员默认可在群内使用。",
                 "管理员（仅配置可改）：" + "、".join(map(str, sorted(app.access.admins))), f"私聊授权：{len(guests)} 人"]
        lines.extend(str(uid) for uid in guests)
        lines.append(f"已禁用（群聊和私聊）：{len(app.access.blocked)} 人")
        lines.extend(str(uid) for uid in sorted(app.access.blocked))
        rows = [[_button("授权用户", "grant"), _button("撤销授权", "revoke")]]
        parts = split_text("\n".join(lines))
        for part in parts[:-1]:
            await msg.reply_text(part)
        await msg.reply_text(parts[-1], reply_markup=InlineKeyboardMarkup(rows))

    async def request_access(self, app: Huginn, msg: Message, value: str, allowed: bool) -> None:
        from .app import reply_target

        user = msg.from_user.id
        if user not in app.admins:
            return
        reply = reply_target(msg)
        if value.isascii() and value.isdecimal() and len(value) <= 16:
            uid = int(value)
        elif (not value and reply and reply.from_user and not reply.sender_chat and not reply.forward_origin
              and not reply.from_user.is_bot):
            uid = reply.from_user.id
        else:
            await msg.reply_text("请提供 Telegram 数字 ID，或回复该用户本人在群里的消息。")
            return
        if not 0 < uid < 2**52 or uid == msg.get_bot().id or uid in app.admins:
            await msg.reply_text("不能修改管理员、机器人或无效账号。")
            return
        if uid in (app.access.users if allowed else app.access.blocked):
            await msg.reply_text("该用户已获私聊授权。" if allowed else "该用户已被禁用。")
            return
        label = "授予聊天和 Issue 权限" if allowed else "撤销聊天和 Issue 权限"
        try:
            preview = await msg.get_bot().send_message(
                user, f"{label}：{uid}\n对所有群和私聊生效，不改变管理员身份。请在 10 分钟内确认。",
                reply_markup=InlineKeyboardMarkup([[_button("确认", "apply"), _button("取消", "cancel")]]),
            )
        except (Forbidden, BadRequest):
            await msg.reply_text("请先私聊我发送 /start，再发起授权操作。")
            return
        key = (user, preview.message_id)
        self._changes[key] = uid, allowed
        asyncio.get_running_loop().call_later(600, self._changes.pop, key, None)
        if msg.chat_id != user:
            await msg.reply_text("请在私聊确认权限变更。")

    async def _apply(self, app: Huginn, query: CallbackQuery, action: str) -> None:
        user = query.from_user.id
        change = self._changes.pop((user, query.message.message_id), None)
        if change is None or user not in app.admins:
            await query.answer("确认已失效。", show_alert=True)
            return
        uid, allowed = change
        if action == "cancel":
            await query.answer()
            await query.edit_message_text("已取消权限变更。")
            return
        app.access.set(uid, allowed)
        if not allowed:
            app.streams.revoke(uid)
            app.diagnosis.clear(uid)
            app.memory.forget(uid, "all")
            for key in list(app._conversations):
                if key[2] == uid:
                    del app._conversations[key]
        await query.answer()
        bot = query.get_bot()
        if allowed:
            await app.set_commands(bot, uid)
        else:
            try:
                await bot.delete_my_commands(scope=BotCommandScopeChat(uid))
            except TelegramError as exc:
                log.warning("removing revoked user's command menu failed (%s)", type(exc).__name__)
        await query.edit_message_text(f"已授权 {uid}。" if allowed else f"已撤销 {uid} 的权限。")

    @staticmethod
    async def usage(app: Huginn, msg: Message, user: int, period: str, *, team: bool = False) -> None:
        from .app import split_text

        if msg.chat_id != user or (team and user not in app.admins) or period not in _PERIODS:
            await msg.reply_text("请在私聊使用 /usage [today|month|all]。管理员可用 /usage team month 查看全员用量。")
            return
        text = app.usage.report(None if team else user, period)
        scope = "team" if team else "usage"
        rows = [[_button(label, f"{scope}:{key}") for key, label in _PERIODS.items() if key != period]]
        if user in app.admins:
            rows.append([_button("我的用量" if team else "全员用量", f"{'usage' if team else 'team'}:{period}")])
        parts = split_text(text)
        for part in parts[:-1]:
            await msg.reply_text(part)
        await msg.reply_text(parts[-1], reply_markup=InlineKeyboardMarkup(rows))

    @staticmethod
    async def show_memory(app: Huginn, msg: Message, user: int) -> None:
        await msg.reply_text(
            app.memory.show(user),
            reply_markup=InlineKeyboardMarkup([[_button("保存或更新", "remember"), _button("删除记忆", "forget")]]),
        )

    async def callback(self, app: Huginn, query: CallbackQuery, rest: str) -> None:
        user, msg = query.from_user.id, query.message
        action, _, arg = rest.partition(":")
        if (msg.chat.type != ChatType.PRIVATE or msg.chat_id != user or user not in app.access.users
                or (action in _ADMIN and user not in app.admins)):
            await query.answer("没有权限。", show_alert=True)
            return
        if action in ("apply", "cancel"):
            await self._apply(app, query, action)
            return
        await query.answer()
        if action in _PROMPTS:
            prompt = await msg.reply_text(
                f"{_PROMPTS[action]}，请在 10 分钟内回复本消息。", reply_markup=ForceReply(),
            )
            key = (user, prompt.message_id)
            self._prompts[key] = action
            asyncio.get_running_loop().call_later(600, self._prompts.pop, key, None)
        elif action == "memory":
            await self.show_memory(app, msg, user)
        elif action == "check":
            await msg.reply_text(
                "直接在私聊发送 .yaml 或 .yml 文件（UTF-8，最多 1 MiB）。本地检查，不会上传给 AI。"
                "\n回复文件发 /repair 获取修复副本，或发 /match example.org 模拟规则。"
            )
        elif action == "guide":
            await msg.reply_text(
                "私聊发送语音即可提问。回复语音发 /transcribe 转写，/issue 起草。语音会发给识别服务。"
                "\n在目标群或话题用 /vote 需求 发起投票，/rank 查看当前会话的排行。"
            )
        elif action in ("artifacts", "builds") and arg in ("", "on", "off", "status"):
            await app.builds.command(msg, app.github, app.llm, user, action, arg)
            if not arg:
                label = "构建通知（失败时自动将脱敏日志片段发给 AI）" if action == "builds" else "测试包下载链接"
                await msg.reply_text(label, reply_markup=InlineKeyboardMarkup([[
                    _button("订阅", f"{action}:on"), _button("退订", f"{action}:off"), _button("状态", f"{action}:status"),
                ]]))
        elif action == "download":
            await app.releases.download(msg, app.github, "")
        elif action == "changelog":
            await app.reports.command(msg, app.github, action, "", user)
        elif action == "daily" and arg in ("", "on", "off", "status"):
            await app.reports.command(msg, app.github, action, arg, user)
            if not arg:
                await msg.reply_text("每日简报 · 私聊推送", reply_markup=InlineKeyboardMarkup([[
                    _button("订阅", "daily:on"), _button("退订", "daily:off"), _button("查看状态", "daily:status"),
                ]]))
        elif action in ("usage", "team"):
            await self.usage(app, msg, user, arg, team=action == "team")
        elif action == "access":
            await self.access_list(app, msg)
        elif action == "status":
            await app.show_status(msg)
        elif action == "refresh":
            await app.refresh_knowledge(msg)
        elif action == "release":
            await msg.reply_text(app.releases.groups_text() + "\n在目标群或话题中发送 /release on 开启推送，/release off 关闭。")
        elif action in ("issues", "all"):
            text, keyboard = await app._issue_page(user, "all" if action == "all" else "mine", 0)
            await msg.reply_text(text, parse_mode="HTML", reply_markup=keyboard)

    async def reply(self, app: Huginn, msg: Message) -> bool:
        if not msg.reply_to_message or not msg.text:
            return False
        action = self._prompts.pop((msg.chat_id, msg.reply_to_message.message_id), None)
        if action is None:
            return False
        text = msg.text.strip()
        if action in ("grant", "revoke"):
            await self.request_access(app, msg, text, action == "grant")
        elif action == "kb":
            await app.ask_knowledge(msg, text)
        elif action == "diagnose":
            await app.diagnosis.start(app, msg, text)
        elif action == "web":
            await app.ask_web(msg, text)
        elif action == "buildlog":
            await app.builds.command(msg, app.github, app.llm, msg.from_user.id, action, text)
        elif action == "crash":
            from .crash import handle_crash

            await handle_crash(app, msg, None, text)
        elif action in ("remember", "forget"):
            await app.manage_memory(msg, action, text)
        elif action == "issue":
            await app.create_issue_draft(msg, text, include_reply=False)
        else:
            await app.browser.handle(app, msg, action, text)
        return True
