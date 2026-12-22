"""Telegram handlers for AI chat, recording groups, summaries and draft buttons."""

from __future__ import annotations

import asyncio
import hashlib
import html
import logging
import secrets
import sys
import time
from collections import defaultdict, deque
from collections.abc import Sequence
from copy import copy
from dataclasses import dataclass, field, replace
from datetime import datetime

from httpx import HTTPError
from openai import OpenAIError
from telegram import (
    BotCommand,
    BotCommandScopeChat,
    CallbackQuery,
    Document,
    ForceReply,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LinkPreviewOptions,
    Message,
    MessageEntity,
    MessageOriginChannel,
    MessageOriginChat,
    MessageOriginHiddenUser,
    MessageOriginUser,
    PhotoSize,
    ReplyParameters,
    Update,
)
from telegram.constants import (
    ChatAction,
    ChatMemberStatus,
    ChatType,
    ParseMode,
    ReactionEmoji,
)
from telegram.error import BadRequest, Forbidden, TelegramError
from telegram.ext import (
    Application,
    ApplicationBuilder,
    ApplicationHandlerStop,
    CallbackQueryHandler,
    ChatMemberHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from .actions import IssueActions
from .browse import COMMANDS as BROWSE_COMMANDS, IssueBrowser, browse_request
from .builds import Builds
from .clash import config_tool, inspect_config, is_config
from .crash import handle_crash, is_crash
from .config import Config, ConfigError
from .control import Access, Panel
from .diagnosis import Diagnosis
from .duplicates import DuplicateChoice, similar_issues
from .edits import IssueEdit, edit_request
from .github import GitHub, GitHubError, IssueConflict
from .issues import SCOPES, issue_page, issue_scope, parse_scope
from .knowledge import Knowledge
from .llm import IssueDraft, Summarizer, privacy_warning
from .logs import handle_log, is_log
from .media import (
    SUMMARY_IMAGE_MAX_SIDE,
    download_image,
    encode_image_data_url,
    encode_jpeg_base64,
    image_attachment,
)
from .memory import Memory
from .notifications import Notifications
from .profile import (
    COMMANDS,
    PROFILE_COMMANDS,
    ProfileManager,
    ProfileRequest,
    avatar_caption,
    owner_private,
)
from .redact import redact
from .releases import Releases
from .reports import Reports
from .spec import Range, SpecError, parse_range
from .store import Draft, Store
from .streaming import Streams
from .usage import Usage, UsageLimit
from .transcript import ChatLine, build_entries
from .voice import handle_voice
from .votes import Votes
from .web import public_query

log = logging.getLogger("huginn")

TEXT_LIMIT = 3500  # Telegram allows 4096; leave room for headers and HTML escaping
MAX_CHAT_IMAGES = 6
MAX_HISTORY_IMAGES = 6
ALBUM_DELAY = 0.5
NO_PREVIEW = LinkPreviewOptions(is_disabled=True)
PRESENT = (ChatMemberStatus.MEMBER, ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER, ChatMemberStatus.RESTRICTED)
GONE = (ChatMemberStatus.LEFT, ChatMemberStatus.BANNED)
STATUS_TEXT = {
    "created": "已经创建过了",
    "commented": "已追加到已有 issue",
    "cancelled": "已经取消了",
    "creating": "正在创建",
    "revising": "正在重写",
}

CHAT_HELP = """<b>Huginn · AI 聊天与 issue</b>
/panel 打开私聊控制面板，/usage 查看个人用量。/kb 问题 查询项目资料。/stop 停止当前回答。
/web 关键词 — 联网搜索公开资料，结果附来源。私聊发语音提问，或回复语音用 /transcribe 转写、/issue 起草。
/repair — 私聊回复 YAML 返回修复副本。/match example.org — 私聊回复配置模拟规则。
/crash — 回复崩溃日志或附上堆栈分析。/vote 需求 — 发起投票，/rank 查看排行榜。
私聊 /artifacts 查看测试包，/artifacts on 或 off 订阅或退订自动分发。
/diagnose 故障描述 — 逐步排查。私聊发送 Clash YAML 文件或回复文件发 /check，在本地检查。
/download — 查看正式版、测试版下载。收到修复版本通知后约两天会私聊回访。
/memory — 查看或删除私聊长期记忆。只记住你用 /remember 明确指定的资料。
私聊直接发文字、图片或用 /chat 提问，也可以回复图片提问。群里 @我、回复我的消息，或发 /chat 问题（都可附带或回复图片），我会在原群公开回复。
在私聊或群里都可以直接说「创建一个 issue，…」，或发 /issue 需求描述（可附带或回复图片/消息）生成待确认的 GitHub issue 草稿卡片；草稿支持点按钮 ✅ 创建、🔄 重新生成或 ✖️ 取消，回复草稿卡片（可附图片）可继续修改。群里的草稿仅发起人本人和管理员可操作。
遇到故障时我会参考已解决的 issue。回复草稿可补充缺失信息。截图可能含隐私，请先自行遮挡。
/log — 回复日志文件分析故障并起草 issue。私聊也可直接发 .log 或 .txt（UTF-8，最多 2 MB）。
创建前会查找相似 issue，可选择追加评论或继续新建。
/issues — 私聊列出我的提交，加 open 或 closed 筛选。管理员可用 /issues all 查看全部提交。
/search 关键词 — 搜索仓库 issue。/detail 123 — 查看正文和讨论。
/comment 123 内容 — 追加评论。/close 123 原因、/reopen 123 — 关闭、重新打开自己的 issue（管理员不限）。
/subscribe 123、/unsubscribe 123 — 订阅或取消新评论和状态通知。自己的提交默认订阅。
/edit 123 修改说明 — 编辑自己通过我提交的 issue，管理员可编辑本仓库所有 issue。可附带或回复截图，预览后确认才会更新。也可以直接回复「已创建」卡片。
每个人的对话按私聊、群和话题分开。/new 只清空你在当前对话里的上下文。"""

HELP = CHAT_HELP + """

<b>权限和版本</b>
回复群成员消息用 /grant 或 /revoke，也可私聊加数字 ID。私聊确认后生效，/access 查看名单。
在已启用的群或话题用 /release on 开启正式版通知，/release off 关闭。/usage team 查看全员用量。
私聊 /daily 查看简报，/daily on 或 off 订阅或退订。/changelog 自动整理版本更新日志。
私聊 /builds 查看构建，/builds on 或 off 管理通知与失败分析。/buildlog 运行编号 分析失败日志。

<b>管理我（仅限私聊）</b>
/profile 查看资料和操作命令。也可以说「把你的名字改成渡鸦」「给自己写一段简介并设置」。
回复图片发 /setavatar，或发图片时配文「用这张当头像」。/genavatar 描述生成新头像。
/menu 调整命令菜单，/leave 选择要退出的群。修改前我会发预览，等你点按钮确认。

<b>群聊</b>
任一授权管理员把我拉进群后，我就开始记录之后的群消息（Telegram 不给机器人看历史记录）。其他人拉我进群我会自动退出。
• /s — 总结最近 {default} 条
• /s 300 — 最近 300 条；/s 6h、/s 2d — 最近 6 小时、2 天
• 在群里回复某条消息发 /s — 从那条消息开始总结
在这里发 /s 也行，有多个群时会让你选。群里的 /enable、/disable 用来开关记录。

<b>转发</b>
把任意聊天里的消息多选转发给我，它们会进收件箱，然后发 /s 总结收件箱。/clear 清空收件箱。

<b>草稿</b>
私聊或群里都可以直接说「创建一个 issue，…」，或发 /issue 需求描述（可附带或回复图片/消息）直接起草；总结群聊和收件箱后也会生成候选草稿。
每条草稿都可以 ✅ 创建、🔄 重新生成或 ✖️ 取消。<b>回复草稿</b>写修改意见（可附图片），我会照着改。群里的草稿仅发起人本人和管理员可操作。

/status 查看状态。"""


@dataclass
class Conversation:
    # Updates are concurrent. A follow-up must see the previous answer, even on a slow request.
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    turns: deque[tuple[str, str]] = field(default_factory=lambda: deque(maxlen=12))
    turn_images: deque[tuple[str, ...]] = field(default_factory=lambda: deque(maxlen=12))
    last_used: float = field(default_factory=time.time)

    def clear(self) -> None:
        self.turns.clear()
        self.turn_images.clear()

    def history(self) -> list[tuple[str, str, tuple[str, ...]]]:
        if not self.turns:
            return []
        missing = len(self.turns) - len(self.turn_images)
        imgs = ([()] * max(missing, 0)) + list(self.turn_images)[-len(self.turns) :]
        return [(q, a, im) for (q, a), im in zip(self.turns, imgs, strict=True)]

    def remember(
        self,
        question: str,
        answer: str,
        limit: int,
        images: Sequence[str] = (),
        max_images: int = MAX_HISTORY_IMAGES,
    ) -> None:
        self.last_used = time.time()
        self.turns.append((question, answer))
        self.turn_images.append(tuple(images))
        size = sum(len(q) + len(a) for q, a in self.turns)
        while self.turns and size > limit:
            q, a = self.turns.popleft()
            if self.turn_images:
                self.turn_images.popleft()
            size -= len(q) + len(a)
        total_images = sum(len(im) for im in self.turn_images)
        for i, im in enumerate(self.turn_images):
            if total_images <= max_images:
                break
            if im:
                excess = total_images - max_images
                if len(im) <= excess:
                    self.turn_images[i] = ()
                    total_images -= len(im)
                else:
                    self.turn_images[i] = im[excess:]
                    total_images -= excess


def topic_id(msg: Message) -> int | None:
    # Ordinary reply chains can also have a thread ID, but share the main chat.
    return msg.message_thread_id if msg.is_topic_message else None


def reply_target(msg: Message) -> Message | None:
    reply = msg.reply_to_message
    if reply and reply.message_id == topic_id(msg):
        return None  # the implicit reply to the topic root
    return reply


def _strip_mentions(text: str, mentions: list[MessageEntity]) -> str:
    # Telegram entity offsets are in UTF-16 units. Remove only our own mentions.
    encoded = text.encode("utf-16-le")
    for entity in reversed(mentions):
        encoded = encoded[: 2 * entity.offset] + encoded[2 * (entity.offset + entity.length) :]
    return encoded.decode("utf-16-le").strip()


def caption_command(msg: Message, bot) -> tuple[str | None, str]:
    caption = msg.caption or ""
    for entity, token in msg.parse_caption_entities([MessageEntity.BOT_COMMAND]).items():
        if entity.offset == 0:
            cmd, _, target = token[1:].partition("@")
            rest = caption[entity.length :].strip()
            if target and target.lower() != bot.username.lower():
                return "other_bot", rest
            return cmd.lower(), rest
    return None, caption.strip()


def private_caption_question(msg: Message, bot) -> str | None:
    """Returns question text for an image caption in private chat, or None for non-chat bot commands."""
    cmd, rest = caption_command(msg, bot)
    if cmd is None or cmd == "chat":
        return rest
    if cmd == "other_bot" or cmd in COMMANDS:
        return None
    return (msg.caption or "").strip()


def group_question(msg: Message, bot) -> str | None:
    """Only an explicit mention, /chat caption or a reply to us addresses the bot in a group."""
    if msg.text is not None:
        mentions = [
            entity for entity, name in msg.parse_entities([MessageEntity.MENTION]).items()
            if name.lower() == f"@{bot.username}".lower()
        ]
        if mentions:
            return _strip_mentions(msg.text, mentions)
        reply = reply_target(msg)
        if reply and reply.from_user and reply.from_user.id == bot.id:
            return msg.text.strip()
        return None
    if image_attachment(msg) is None:
        return None
    cmd, rest = caption_command(msg, bot)
    if cmd == "chat":
        return rest
    if cmd in ("other_bot", "issue"):
        return None
    mentions = [
        entity for entity, name in msg.parse_caption_entities([MessageEntity.MENTION]).items()
        if name.lower() == f"@{bot.username}".lower()
    ]
    if mentions:
        return _strip_mentions(msg.caption or "", mentions)
    reply = reply_target(msg)
    if reply and reply.from_user and reply.from_user.id == bot.id:
        return (msg.caption or "").strip()
    return None


def esc(text: object) -> str:
    return html.escape(str(text), quote=False)


def fmt_time(ts: int, cfg: Config) -> str:
    return datetime.fromtimestamp(ts, cfg.tz).strftime("%m-%d %H:%M")


def split_text(text: str, limit: int = TEXT_LIMIT) -> list[str]:
    parts = []
    while len(text) > limit:
        cut = text.rfind("\n", 0, limit)
        if cut <= 0:
            cut = limit
        parts.append(text[:cut])
        text = text[cut:].lstrip("\n")
    parts.append(text)
    return parts


def message_text(msg: Message, *, mark_forward: bool = True) -> str | None:
    """Text worth recording for a message, with placeholders for attachments; None for noise such as stickers."""
    tags = []
    if msg.photo:
        tags.append("[图片]")
    elif msg.video:
        tags.append("[视频]")
    elif msg.animation:
        tags.append("[动图]")
    elif msg.voice:
        tags.append("[语音]")
    elif msg.video_note:
        tags.append("[视频消息]")
    elif msg.audio:
        tags.append("[音频]")
    elif msg.document:
        tags.append(f"[文件 {msg.document.file_name or ''}]".replace(" ]", "]"))
    elif msg.poll:
        tags.append(f"[投票] {msg.poll.question} / " + " / ".join(o.text for o in msg.poll.options))
    body = (msg.text or msg.caption or "").strip()
    if not tags and not body:
        return None
    text = " ".join(part for part in [*tags, body] if part)
    if mark_forward and msg.forward_origin is not None:
        text = "[转发] " + text
    return text


def sender_key(msg: Message) -> str:
    if msg.sender_chat is not None:
        return f"c:{msg.sender_chat.id}"
    if msg.from_user is not None:
        return str(msg.from_user.id)
    return "unknown"


def forward_origin(msg: Message) -> tuple[str, int]:
    """(sender key, original timestamp) of a message forwarded to the bot."""
    origin = msg.forward_origin
    if origin is None:
        return sender_key(msg), int(msg.date.timestamp())
    date = int(origin.date.timestamp())
    if isinstance(origin, MessageOriginUser):
        return str(origin.sender_user.id), date
    if isinstance(origin, MessageOriginHiddenUser):
        digest = hashlib.sha256(origin.sender_user_name.encode()).hexdigest()[:12]
        return f"h:{digest}", date
    if isinstance(origin, MessageOriginChat):
        return f"c:{origin.sender_chat.id}", date
    if isinstance(origin, MessageOriginChannel):
        return f"c:{origin.chat.id}", date
    return "unknown", date


def _chat_issue_material(
    history: Sequence[tuple[str, str, Sequence[str]]],
    question: str,
    *,
    source_label: str = "维护者私聊直接创建（非用户群反馈）",
) -> str:
    lines = [f"来源：{source_label}"]
    if history:
        lines.append("\n对话上下文：")
        for user_text, assistant_text, _ in history[-6:]:
            lines.append(f"用户：{user_text}")
            lines.append(f"助手：{assistant_text}")
    lines.append(f"\n当前需求：\n{question or '[图片]'}")
    return "\n".join(lines)


def render_draft(draft: Draft, note: str = "", *, buttons: bool = True) -> str:
    """HTML for a draft message. `note` must already be HTML."""
    body = draft.body
    if len(body) > 3000:
        body = body[:3000] + "\n…（预览已截断，创建时使用完整正文）"
    labels = ", ".join(draft.labels) or "无"
    text = (
        f"<b>📝 草稿 #{draft.id}</b>\n"
        f"<b>标题：</b>{esc(draft.title)}\n"
        f"<b>标签：</b>{esc(labels)}\n"
        f"<blockquote expandable>{esc(body)}</blockquote>"
    )
    if buttons and draft.quoted_image_id:
        text += "\n<b>带图创建会公开保存引用图，图中文字不会打码。</b>"
    return text + (f"\n{note}" if note else "")


def draft_keyboard(draft: Draft) -> InlineKeyboardMarkup:
    prefix = f"d:{draft.id}:"
    actions = [
        InlineKeyboardButton("仅文字创建" if draft.quoted_image_id else "✅ 创建 issue", callback_data=prefix + "create"),
        InlineKeyboardButton("🔄 重新生成", callback_data=prefix + "regen"),
        InlineKeyboardButton("✖️ 取消", callback_data=prefix + "cancel"),
    ]
    rows = [actions]
    if draft.quoted_image_id:
        rows.append([InlineKeyboardButton("带引用图创建（图片将公开）", callback_data=prefix + "image")])
    return InlineKeyboardMarkup(rows)


class MeteredApplication(Application):
    def __init__(self, usage: Usage, **kwargs):
        super().__init__(**kwargs)
        self.usage = usage

    async def process_update(self, update: object) -> None:
        user = update.effective_user if isinstance(update, Update) else None
        with self.usage.actor(user.id if user else None):
            await super().process_update(update)


class Huginn:
    def __init__(self, cfg: Config, store: Store | None = None, llm: Summarizer | None = None, github: GitHub | None = None):
        self.cfg = cfg
        self.store = store or Store(cfg.db_path)
        self.groups = self.store
        self.llm = llm or Summarizer(cfg)
        self.profile = ProfileManager(cfg, self.store, self.llm)
        self.github = github or (GitHub(cfg.github_token, cfg.github_repo) if cfg.github_token else None)
        self._tasks: set[asyncio.Task] = set()
        self.access = Access(cfg, self.groups)
        self._welcome_after = 0.0
        self.panel = Panel()
        self.usage = Usage(self.groups, cfg)
        if isinstance(self.llm, Summarizer):
            self.llm.usage = self.usage
        self.knowledge = Knowledge(self.groups, cfg.github_repo)
        self.memory = Memory(self.groups)
        self.diagnosis = Diagnosis()
        self.reports = Reports(cfg, self.groups)
        self.builds = Builds(cfg, self.groups, self.access.users)
        self.votes = Votes(cfg, self.groups, self.access)
        self.streams = Streams()
        self._conversations: dict[tuple[int, int | None, int], Conversation] = defaultdict(Conversation)
        self._albums: dict[tuple[int, str], list[Message]] = {}
        self._album_delay = ALBUM_DELAY
        self._edits: dict[tuple[int, int], IssueEdit] = {}
        self._editing: set[int] = set()
        self._edit_prompts: dict[tuple[int, int], int] = {}
        self.browser = IssueBrowser()
        self.actions = IssueActions()
        self._duplicates: dict[tuple[int, int, str], DuplicateChoice] = {}

        # Bind each admin's handlers once. Shared clients, group records and chat
        # locks stay on the same event loop. Never swap the active user on an update.
        self.admins = {cfg.owner_id: self}
        for user_id in cfg.admin_ids - {cfg.owner_id}:
            admin = copy(self)
            admin.cfg = replace(cfg, owner_id=user_id, extra_admin_ids=cfg.admin_ids - {user_id})
            admin.store = self.groups.for_admin(user_id)
            admin.profile = ProfileManager(admin.cfg, self.groups, self.llm)
            self.admins[user_id] = admin
        notifications = Notifications(cfg, [admin.store for admin in self.admins.values()], users=self.access.users)
        releases = Releases(cfg, self.groups, notifications)
        for admin in self.admins.values():
            admin.notifications = notifications
            admin.releases = releases

    # wiring

    def build(self) -> Application:
        app = (
            ApplicationBuilder()
            .application_class(MeteredApplication, {"usage": self.usage})
            .token(self.cfg.bot_token)
            .concurrent_updates(True)
            .post_init(self._post_init)
            .post_shutdown(self._post_shutdown)
            .build()
        )
        chat_user = self.access & filters.UpdateType.MESSAGE & ~filters.FORWARDED
        private = filters.ChatType.PRIVATE
        groups = filters.ChatType.GROUPS
        app.add_handler(ChatMemberHandler(self.on_my_chat_member, ChatMemberHandler.MY_CHAT_MEMBER))
        if self.cfg.welcome_chat_id:
            app.add_handler(ChatMemberHandler(self.on_join, ChatMemberHandler.CHAT_MEMBER))
            app.add_handler(MessageHandler(groups & filters.UpdateType.MESSAGE & filters.StatusUpdate.NEW_CHAT_MEMBERS, self.on_join))
        for user_id, admin in self.admins.items():
            incoming = filters.User(user_id=user_id) & ~filters.SenderChat.ALL & filters.UpdateType.MESSAGE
            owner = incoming & ~filters.FORWARDED
            app.add_handler(CommandHandler(["s", "summarize"], admin.cmd_summarize, filters=owner))
            app.add_handler(CommandHandler(["grant", "revoke", "release"], admin.cmd_admin_control, filters=owner & (groups | private)))
            app.add_handler(CommandHandler(
                ["access", "daily", "changelog", "builds", "buildlog"], admin.cmd_admin_control, filters=owner & private,
            ))
            app.add_handler(CommandHandler("enable", admin.cmd_enable, filters=owner & groups))
            app.add_handler(CommandHandler("disable", admin.cmd_disable, filters=owner & groups))
            app.add_handler(CommandHandler("status", admin.cmd_status, filters=owner & private))
            app.add_handler(CommandHandler("clear", admin.cmd_clear, filters=owner & private))
            app.add_handler(CommandHandler(list(PROFILE_COMMANDS), admin.profile.command, filters=owner & private))
            # A forwarded command is inbox material, never an instruction to the bot.
            inbox = incoming & private & (~filters.COMMAND | filters.FORWARDED)
            app.add_handler(MessageHandler(inbox, admin.on_private))
        app.add_handler(CommandHandler(
            ["panel", "stop", "kb", "usage", "download", "check", "diagnose"],
            self.cmd_control, filters=chat_user & (private | groups),
        ))
        app.add_handler(CommandHandler(
            ["repair", "match", "crash", "web", "vote", "rank", "voice", "transcribe"],
            self.cmd_tools, filters=chat_user & (private | groups),
        ))
        app.add_handler(CommandHandler("artifacts", self.cmd_tools, filters=chat_user & private))
        app.add_handler(CommandHandler(["memory", "remember", "forget"], self.cmd_memory, filters=chat_user & private))
        app.add_handler(CommandHandler("chat", self.cmd_chat, filters=chat_user & (private | groups)))
        app.add_handler(CommandHandler("issue", self.cmd_issue, filters=chat_user & (private | groups)))
        app.add_handler(CommandHandler("log", self.cmd_log, filters=chat_user & (private | groups)))
        app.add_handler(CommandHandler("issues", self.cmd_issues, filters=chat_user & (private | groups)))
        app.add_handler(CommandHandler(
            [*BROWSE_COMMANDS, "comment", "close", "reopen"], self.cmd_issue_operation,
            filters=chat_user & (private | groups),
        ))
        app.add_handler(CommandHandler("edit", self.cmd_edit, filters=chat_user & (private | groups)))
        app.add_handler(CommandHandler("new", self.cmd_new, filters=chat_user & (private | groups)))
        app.add_handler(CommandHandler(["start", "help"], self.cmd_help, filters=chat_user & private))
        app.add_handler(CallbackQueryHandler(self.on_callback))
        chat_media = filters.PHOTO | filters.VOICE | (filters.Document.ALL & ~filters.ANIMATION)
        app.add_handler(
            MessageHandler(chat_user & private & ~filters.COMMAND & (filters.TEXT | chat_media), self.on_chat_message)
        )
        # Recording runs in its own group so it sees messages the handlers above also matched.
        app.add_handler(MessageHandler(groups & filters.StatusUpdate.MIGRATE, self.on_migrate), group=1)
        app.add_handler(MessageHandler(groups & ~filters.COMMAND & ~filters.StatusUpdate.ALL, self.on_group_message), group=1)
        app.add_error_handler(self.on_error)
        return app

    async def _post_init(self, app: Application) -> None:
        reset = sum(admin.store.reset_stuck_drafts() for admin in self.admins.values())
        if reset:
            log.info("reset %d drafts left mid-operation by the last run", reset)
        if not app.bot.can_read_all_group_messages:
            log.warning("privacy mode is on: the bot only sees group messages where it is an admin")
        for user_id in self.admins:
            await self.set_commands(app.bot, user_id)
        self._spawn(self._prune_loop())
        if self.github:
            self._spawn(self.notifications.run(app.bot, self.github))
            self._spawn(self.knowledge.run(self.github))
            self._spawn(self.releases.run(app.bot, self.github))
            self._spawn(self.reports.run(app.bot, self.github))
            self._spawn(self.builds.run(app.bot, self.github, self.llm))
        log.info("huginn started as @%s, owner %s, model %s", app.bot.username, self.cfg.owner_id, self.cfg.model)

    async def _post_shutdown(self, app: Application) -> None:
        for task in self._tasks:
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        if self.github:
            await self.github.close()
        for admin in self.admins.values():
            admin.store.close()

    async def set_commands(self, bot, user_id: int | None = None) -> None:
        try:
            if user_id is None or user_id in self.admins:
                await self.admins[user_id or self.cfg.owner_id].profile.restore_menu(bot)
            else:
                await bot.set_my_commands(
                    [BotCommand(name, COMMANDS[name]) for name in (
                        "panel", "stop", "kb", "usage",
                        "diagnose", "check", "memory", "remember", "forget", "download",
                        "repair", "match", "crash", "web", "voice", "transcribe", "vote", "rank", "artifacts",
                        "chat", "new", "issue", "issues", "edit", "log", *BROWSE_COMMANDS, "comment", "close", "reopen", "help",
                    )],
                    scope=BotCommandScopeChat(user_id),
                )
        except TelegramError as e:
            log.warning("could not set the private command menu (%s)", type(e).__name__)

    def _spawn(self, coro) -> None:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _prune_loop(self) -> None:
        while True:
            before = int(time.time()) - self.cfg.retention_days * 86400
            removed = sum(admin.store.prune(before) for admin in self.admins.values())
            for key, conversation in list(self._conversations.items()):
                if conversation.last_used < before and not conversation.lock.locked():
                    del self._conversations[key]
            if removed:
                log.info("pruned %d rows older than %d days", removed, self.cfg.retention_days)
            await asyncio.sleep(6 * 3600)

    async def on_error(self, update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
        if isinstance(context.error, UsageLimit) and isinstance(update, Update):
            if isinstance(msg := update.effective_message, Message):
                await msg.reply_text(str(context.error))
            raise ApplicationHandlerStop
        log.error("error while handling an update", exc_info=context.error)

    # helpers

    async def dm(self, bot, text: str, **kwargs) -> Message | None:
        try:
            return await bot.send_message(self.cfg.owner_id, text, link_preview_options=NO_PREVIEW, **kwargs)
        except Forbidden:
            log.warning("cannot message the owner; they need to open the bot and press Start")
            return None

    def _can_draft_issue(self, msg: Message) -> bool:
        return not msg.forward_origin and self.access.filter(msg)

    def _direct_issue_source_label(self, msg: Message) -> str:
        if msg.chat.type in (ChatType.GROUP, ChatType.SUPERGROUP):
            return "群聊直接创建（非用户群消息总结）"
        if msg.from_user and msg.from_user.id in self.admins:
            return "维护者私聊直接创建（非用户群反馈）"
        return "私聊直接创建（非用户群反馈）"

    def _draft_chat_id(self, draft: Draft) -> int:
        return draft.tg_chat_id if draft.tg_chat_id is not None else self.cfg.owner_id

    def _is_admin_private_draft(self, draft: Draft) -> bool:
        chat_id = self._draft_chat_id(draft)
        return chat_id > 0 and chat_id in self.admins

    def _can_manage_draft(self, draft: Draft, user_id: int) -> bool:
        chat_id = self._draft_chat_id(draft)
        if chat_id > 0:
            return user_id == chat_id and user_id in self.access.users
        if user_id in self.admins:
            return True
        return user_id == draft.creator_id and self.access.allowed(user_id, chat_id)

    def _draft_matches_message(self, draft: Draft, msg: Message) -> bool:
        if self._draft_chat_id(draft) != msg.chat_id:
            return False
        return draft.tg_message_id is None or draft.tg_message_id == msg.message_id

    def _reply_draft(self, msg: Message, bot, *, include_legacy: bool = False) -> Draft | None:
        reply = reply_target(msg)
        if not (reply and reply.from_user and reply.from_user.id == bot.id):
            return None
        return self.store.draft_by_message(reply.message_id, tg_chat_id=msg.chat_id, include_legacy=include_legacy)

    async def _send_to_draft_chat(
        self,
        bot,
        draft: Draft,
        text: str,
        *,
        reply_to_message_id: int | None = None,
        **kwargs,
    ) -> Message | None:
        chat_id = self._draft_chat_id(draft)
        if draft.tg_thread_id is not None:
            kwargs.setdefault("message_thread_id", draft.tg_thread_id)
        if reply_to_message_id is not None:
            kwargs.setdefault(
                "reply_parameters",
                ReplyParameters(message_id=reply_to_message_id, allow_sending_without_reply=True),
            )
        try:
            return await bot.send_message(chat_id, text, link_preview_options=NO_PREVIEW, **kwargs)
        except Forbidden:
            log.warning("cannot message chat %s for draft %s", chat_id, draft.id)
            return None
        except TelegramError as e:
            log.warning("could not send draft %s to chat %s: %s", draft.id, chat_id, e)
            return None

    async def notify_admins(self, bot, text: str) -> None:
        await asyncio.gather(*(admin.dm(bot, text, parse_mode=ParseMode.HTML) for admin in self.admins.values()))

    async def _try_delete(self, msg: Message) -> None:
        try:
            await msg.delete()
        except TelegramError:
            pass  # needs admin rights in groups; not important

    def parse(self, arg: str) -> Range:
        return parse_range(arg, default_count=self.cfg.default_count, max_count=self.cfg.max_count, now=int(time.time()))

    async def privacy_warning(self, bot, chat_id: int) -> str:
        if bot.can_read_all_group_messages:
            return ""
        try:
            me = await bot.get_chat_member(chat_id, bot.id)
            if me.status == ChatMemberStatus.ADMINISTRATOR:
                return ""
        except TelegramError:
            pass
        return (
            "\n\n⚠️ 我现在开着隐私模式，在这个群里只能看到命令，看不到普通消息。二选一："
            "\n• 把我设成这个群的管理员（不需要任何权限）"
            "\n• 或者在 @BotFather 里 /setprivacy → 选我 → Disable，然后把我移出群再拉回来"
        )

    # group membership

    async def on_join(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        chat = update.effective_chat
        if chat.id != self.cfg.welcome_chat_id or not self.groups.is_enabled(chat.id):
            return
        if change := update.chat_member:
            old, new = change.old_chat_member, change.new_chat_member
            was_present = old.status in PRESENT and (old.status != ChatMemberStatus.RESTRICTED or old.is_member)
            present = new.status in PRESENT and (new.status != ChatMemberStatus.RESTRICTED or new.is_member)
            if was_present or not present or new.user.is_bot:
                return
        elif not any(not user.is_bot for user in update.message.new_chat_members):
            return

        # A single join may produce both a membership transition and a service
        # message. Reserve the window before awaiting Telegram, also covering bursts.
        now = time.monotonic()
        if now < self._welcome_after:
            return
        self._welcome_after = now + 30
        repo = f"https://github.com/{self.cfg.github_repo}"
        await context.bot.send_message(
            chat.id,
            "欢迎加入 ArkClash 用户群！\n\n"
            "刚开始用？点下方按钮下载，或发 /download 查看正式版和测试版。\n"
            "遇到问题？发 /diagnose 加上故障描述，我会带你逐步排查。\n"
            "想反馈 Bug 或建议？发 /issue 加上具体情况，确认草稿后才会公开提交。\n\n"
            "反馈时请注明设备型号、HarmonyOS 和 ArkClash 版本。截图请先打码，"
            "不要在群里发订阅链接、节点密码或完整配置。",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("下载 ArkClash", url=f"{repo}/releases"),
                InlineKeyboardButton("查看已有问题", url=f"{repo}/issues"),
            ]]),
            link_preview_options=NO_PREVIEW,
            disable_notification=True,
        )

    async def on_my_chat_member(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        change = update.my_chat_member
        chat = change.chat
        if chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
            return
        old, new = change.old_chat_member.status, change.new_chat_member.status
        title = chat.title or str(chat.id)
        if new in PRESENT and old in GONE:
            if change.from_user.id in self.admins:
                self.groups.enable_chat(chat.id, title)
                warning = await self.privacy_warning(context.bot, chat.id)
                await self.admins[change.from_user.id].dm(context.bot, f"已加入「{esc(title)}」，开始记录之后的消息。{warning}", parse_mode=ParseMode.HTML)
            elif not self.groups.is_enabled(chat.id):
                who = change.from_user.full_name
                log.info("left chat %s (%s): added by %s (%s)", chat.id, title, who, change.from_user.id)
                try:
                    await context.bot.leave_chat(chat.id)
                except TelegramError as e:
                    log.warning("could not leave chat %s: %s", chat.id, e)
                await self.notify_admins(context.bot, f"有人（{esc(who)}，ID {change.from_user.id}）把我拉进了「{esc(title)}」，已经自动退出。")
        elif new in PRESENT:
            if self.groups.is_enabled(chat.id):
                self.groups.set_title(chat.id, title)
        elif new in GONE and self.groups.is_enabled(chat.id):
            self.groups.disable_chat(chat.id)
            await self.notify_admins(context.bot, f"我已经不在「{esc(title)}」里了，停止记录。")

    async def on_migrate(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        msg = update.effective_message
        if msg.migrate_to_chat_id and self.groups.chat_title(msg.chat_id) is not None:
            self.groups.migrate_chat(msg.chat_id, msg.migrate_to_chat_id)
            log.info("chat %s became supergroup %s", msg.chat_id, msg.migrate_to_chat_id)

    async def _collect_album(self, msg: Message) -> list[Message] | None:
        """Batches photos in one Telegram media group; returns the sorted list only to the first update."""
        if not msg.media_group_id:
            return [msg]
        key = (msg.chat_id, msg.media_group_id)
        bucket = self._albums.get(key)
        if bucket is not None:
            bucket.append(msg)
            return None
        bucket = [msg]
        self._albums[key] = bucket
        try:
            await asyncio.sleep(self._album_delay)
        finally:
            self._albums.pop(key, None)
        bucket.sort(key=lambda m: m.message_id)
        return bucket

    def _record_group_message(self, msg: Message) -> None:
        if not self.groups.is_enabled(msg.chat_id):
            return
        text = message_text(msg)
        if text is None:
            return
        reply = reply_target(msg)
        media = image_attachment(msg)
        line = ChatLine(
            msg.message_id,
            int(msg.date.timestamp()),
            sender_key(msg),
            reply.message_id if reply else None,
            text,
            media.file_id if media else None,
        )
        self.groups.add_message(msg.chat_id, line, topic_id(msg))

    async def _maybe_group_album_chat(self, album: list[Message], bot) -> bool:
        anchor = None
        questions = []
        for item in album:
            q = group_question(item, bot)
            if q is not None:
                anchor = anchor or item
                if q:
                    questions.append(q)
        if anchor is None:
            return False
        media = [a for item in album if (a := image_attachment(item))]
        await self.chat(anchor, "\n".join(questions), media=media)
        return True

    async def on_group_message(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        msg = update.effective_message
        if msg is None:
            return
        if (
            msg.media_group_id
            and update.message
            and msg.forward_origin is None
            and image_attachment(msg) is not None
            and self.access.check_update(update)
        ):
            album = await self._collect_album(msg)
            if album is None:
                return
            if issue_req := self._album_issue(album, context.bot):
                anchor, prompt, media = issue_req
                await self._issue_caption(anchor, prompt, media)
                return
            for item in album:
                if (draft := self._reply_draft(item, context.bot)) is not None:
                    feedback = "\n".join(c for m in album if (c := (m.caption or "").strip()))
                    photos = [a for m in album if (a := image_attachment(m))]
                    await self._handle_draft_reply(context.bot, item, draft, feedback, photos)
                    return
            if await self._maybe_group_album_chat(album, context.bot):
                return
            for item in album:
                self._record_group_message(item)
            return
        if msg.forward_origin is None and self.access.check_update(update):
            if update.message and msg.text and msg.reply_to_message and await self.diagnosis.reply(self, msg):
                return
            if update.message and await self._maybe_document(msg):
                return
            if (photo := image_attachment(msg)) is not None:
                cmd, rest = caption_command(msg, context.bot)
                if cmd in ("issue", "edit"):
                    if update.message:
                        await self._issue_caption(msg, rest, [photo])
                    return
            if (draft := self._reply_draft(msg, context.bot)) is not None:
                if update.message:  # never re-run a draft revision on edit
                    feedback = (msg.text or msg.caption or "").strip()
                    photos = [m] if (m := image_attachment(msg)) else ()
                    await self._handle_draft_reply(context.bot, msg, draft, feedback, photos)
                return
            question = group_question(msg, context.bot)
            if question is not None:
                if update.message:  # never re-run a prompt on edit
                    media = [m] if (m := image_attachment(msg)) else None
                    await self.chat(msg, question, media=media)
                return
        self._record_group_message(msg)

    async def cmd_enable(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        chat = update.effective_chat
        await self._try_delete(update.effective_message)
        self.groups.enable_chat(chat.id, chat.title or str(chat.id))
        warning = await self.privacy_warning(context.bot, chat.id)
        await self.dm(context.bot, f"开始记录「{esc(chat.title)}」，已开放群成员使用机器人。{warning}", parse_mode=ParseMode.HTML)

    async def cmd_disable(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        chat = update.effective_chat
        await self._try_delete(update.effective_message)
        self.groups.disable_chat(chat.id)
        await self.dm(context.bot, f"停止记录「{esc(chat.title)}」，不再默认开放群成员使用。已经记下的消息会按保留期自动删除。", parse_mode=ParseMode.HTML)

    async def cmd_admin_control(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        msg = update.effective_message
        command = msg.text[1:msg.entities[0].length].partition("@")[0].lower()
        arg = msg.text[msg.entities[0].length:].strip()
        if command == "access":
            await self.panel.access_list(self, msg)
        elif command in ("daily", "changelog"):
            await self.reports.command(msg, self.github, command, arg, msg.from_user.id)
        elif command in ("builds", "buildlog"):
            await self.builds.command(msg, self.github, self.llm, msg.from_user.id, command, arg)
        elif command in ("grant", "revoke"):
            await self.panel.request_access(self, msg, arg, command == "grant")
        elif msg.chat.type == ChatType.PRIVATE:
            await msg.reply_text(self.releases.groups_text() + "\n在目标群或话题中发送 /release on 开启推送，/release off 关闭。")
        elif arg not in ("on", "off"):
            await msg.reply_text("用 /release on 在这里接收正式版推送，/release off 关闭本群推送。")
        elif arg == "on" and not self.github:
            await msg.reply_text("尚未配置 GitHub，无法开启版本推送。")
        elif arg == "on" and not self.groups.is_enabled(msg.chat_id):
            await msg.reply_text("请先用 /enable 启用本群。")
        else:
            self.releases.set_group(msg.chat_id, topic_id(msg), arg == "on")
            await msg.reply_text("将在这里推送新的正式版，不补发历史版本。" if arg == "on" else "已关闭本群版本推送。")

    async def cmd_control(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        msg = update.effective_message
        user = msg.from_user.id
        command = msg.text[1:msg.entities[0].length].partition("@")[0].lower()
        if command == "panel" and user not in self.access.users:
            await msg.reply_text(
                "本群成员可用 /chat 提问、/issue 反馈、/diagnose 排查、/web 联网、/download 下载、"
                "/vote 投票和 /rank 查看排行。私聊控制面板需要管理员授权。"
            )
        elif command == "panel":
            await self.panel.show(self, msg)
        elif command == "download":
            await self.releases.download(msg, self.github, msg.text[msg.entities[0].length:].strip())
        elif command == "check":
            target = reply_target(msg)
            if target and is_config(target):
                await inspect_config(msg, target.document)
            else:
                await msg.reply_text("请回复未转发、未受保护的 .yaml 或 .yml 文件发送 /check。建议直接私聊上传，不要在群里发布配置。")
        elif command == "diagnose":
            app = self.admins.get(user, self) if msg.chat.type == ChatType.PRIVATE else self
            await self.diagnosis.start(app, msg, msg.text[msg.entities[0].length:].strip())
        elif command == "usage":
            args = context.args or []
            team = args[:1] == ["team"]
            period = " ".join(args[1:] if team else args) or "month"
            await self.panel.usage(self, msg, user, period, team=team)
        elif command == "stop":
            stopped = self.streams.stop(user, msg.chat_id, topic_id(msg))
            await msg.reply_text("已停止生成。" if stopped else "当前没有正在生成的回答。")
        elif command == "kb":
            await self.ask_knowledge(msg, msg.text[msg.entities[0].length:].strip())

    async def cmd_tools(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        msg = update.effective_message
        end = msg.entities[0].length
        command = msg.text[1:end].partition("@")[0].lower()
        arg = msg.text[end:].strip()
        reply = reply_target(msg)
        if command in ("vote", "rank"):
            await self.votes.command(msg, command, arg)
        elif command == "artifacts":
            await self.builds.command(msg, self.github, self.llm, msg.from_user.id, command, arg)
        elif command == "web":
            await self.ask_web(msg, arg)
        elif command in ("repair", "match"):
            if msg.chat.type != ChatType.PRIVATE:
                await msg.reply_text("为保护配置隐私，请私聊我使用此命令。")
            elif not reply or not is_config(reply):
                await msg.reply_text("请在私聊回复未转发、未受保护的 YAML 文件发送 /repair 或 /match example.org。")
            else:
                await config_tool(msg, reply.document, command, arg)
        elif command == "crash":
            if reply and (reply.forward_origin or reply.has_protected_content or is_config(reply)):
                await msg.reply_text("请提供未转发、未受保护的崩溃日志，不要发送配置文件。")
                return
            text = "\n".join(filter(None, (reply.text if reply else None, arg)))
            await handle_crash(self, msg, reply.document if reply else None, text)
        elif command in ("voice", "transcribe"):
            mode = "transcribe" if command == "transcribe" else arg.lower() or "chat"
            await self._voice_reply(msg, mode)

    async def _voice_reply(self, msg: Message, mode: str) -> None:
        reply = reply_target(msg)
        if (not reply or not reply.voice or reply.forward_origin or reply.has_protected_content
                or mode not in {"chat", "transcribe", "issue"}):
            await msg.reply_text("请回复未转发、未受保护的语音，使用 /voice、/voice issue 或 /transcribe。")
            return
        target = self.admins.get(msg.from_user.id, self) if msg.chat.type == ChatType.PRIVATE else self
        await handle_voice(target, msg, reply.voice, mode)

    async def ask_web(self, msg: Message, arg: str) -> None:
        try:
            query = public_query(arg)
        except ValueError as exc:
            await msg.reply_text(str(exc))
            return
        async with self.conversation(msg).lock:
            if not self.access.filter(msg):
                return
            try:
                await self.streams.generate(msg, topic_id(msg), lambda emit: self.llm.search_web(query))
            except (OpenAIError, RuntimeError, ValueError) as exc:
                log.warning("web search failed (%s)", type(exc).__name__)
                await msg.reply_text("联网搜索暂不可用，请确认当前服务和模型支持 Responses 的 web_search 工具。")

    async def cmd_memory(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        msg = update.effective_message
        command = msg.text[1:msg.entities[0].length].partition("@")[0].lower()
        arg = msg.text[msg.entities[0].length:].strip()
        await self.manage_memory(msg, command, arg)

    async def manage_memory(self, msg: Message, command: str, arg: str) -> None:
        uid = msg.from_user.id
        if command == "remember":
            text = self.memory.save(uid, arg)
        elif command == "forget":
            try:
                text = self.memory.forget(uid, arg)
            except ValueError as exc:
                await msg.reply_text(str(exc))
                return
            # Previously personalized answers may still be present in private turn history.
            for (chat, topic, user), conversation in self._conversations.items():
                if chat == user == uid:
                    self.streams.stop(uid, chat, topic)
                    conversation.clear()
            self.diagnosis.clear(uid)
        else:
            await self.panel.show_memory(self, msg, uid)
            return
        await msg.reply_text(text, link_preview_options=NO_PREVIEW)

    async def refresh_knowledge(self, msg: Message) -> None:
        if not self.github:
            await msg.reply_text("未配置 GitHub，无法更新知识库。")
            return
        await msg.reply_text(await self.knowledge.refresh(self.github))

    async def ask_knowledge(self, msg: Message, question: str) -> None:
        if not question:
            await msg.reply_text(f"{self.knowledge.stats()}\n用 /kb 问题 查询项目资料。")
            return
        async with self.conversation(msg).lock:
            if not self.access.filter(msg):
                return
            try:
                await self.streams.generate(
                    msg, topic_id(msg), lambda emit: self.knowledge.answer(self.llm, redact(question)),
                )
            except (OpenAIError, RuntimeError, ValueError) as exc:
                log.warning("knowledge query failed (%s)", type(exc).__name__)
                await msg.reply_text("暂时无法查询项目资料，请稍后再试。")

    # AI chat

    def conversation(self, msg: Message) -> Conversation:
        return self._conversations[msg.chat_id, topic_id(msg), msg.from_user.id]

    @staticmethod
    def _album_issue(
        album: list[Message], bot,
    ) -> tuple[Message, str, list[PhotoSize | Document]] | None:
        anchor = None
        prompts: list[str] = []
        for item in album:
            if item.caption:
                cmd, rest = caption_command(item, bot)
                if cmd in ("issue", "edit"):
                    anchor = anchor or item
                    if rest:
                        prompts.append(rest)
                elif anchor is not None and cmd is None:
                    prompts.append(rest)
        if anchor is None:
            return None
        media = [a for item in album if (a := image_attachment(item))]
        return anchor, "\n".join(prompts), media

    @staticmethod
    def _private_album_request(
        album: list[Message], bot,
    ) -> tuple[Message, str, list[PhotoSize | Document]] | None:
        anchor = album[0]
        questions: list[str] = []
        had_non_chat_cmd = False
        for item in album:
            if item.caption:
                q = private_caption_question(item, bot)
                if q is None:
                    had_non_chat_cmd = True
                else:
                    if not questions:
                        anchor = item
                    if q:
                        questions.append(q)
        if had_non_chat_cmd and not questions:
            return None
        media = [a for item in album if (a := image_attachment(item))]
        return anchor, "\n".join(questions), media

    async def on_chat_message(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        msg = update.effective_message
        if await self._maybe_document(msg):
            return
        if msg.text is not None:
            if (draft := self._reply_draft(msg, context.bot)) is not None:
                await self._handle_draft_reply(context.bot, msg, draft, msg.text.strip())
                return
            await self.chat(msg, msg.text.strip())
            return
        if image_attachment(msg) is None:
            return
        album = await self._collect_album(msg)
        if album is None:
            return
        if issue_req := self._album_issue(album, context.bot):
            anchor, prompt, media = issue_req
            await self._issue_caption(anchor, prompt, media)
            return
        for item in album:
            if (draft := self._reply_draft(item, context.bot)) is not None:
                feedback = "\n".join(c for m in album if (c := (m.caption or "").strip()))
                photos = [a for m in album if (a := image_attachment(m))]
                await self._handle_draft_reply(context.bot, item, draft, feedback, photos)
                return
        req = self._private_album_request(album, context.bot)
        if req is None:
            return
        anchor, question, media = req
        await self.chat(anchor, question, media=media)

    async def cmd_new(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        msg = update.effective_message
        admin = self.admins.get(msg.from_user.id)
        if admin and owner_private(msg, admin.cfg.owner_id):
            admin.profile.forget_photo(topic_id(msg))
        conversation = self.conversation(msg)
        async with conversation.lock:
            conversation.clear()
            await msg.reply_text("已开始新对话。")

    async def cmd_chat(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        msg = update.effective_message
        # Only the command is ASCII. Keep line breaks and indentation in the question.
        target = self.admins.get(msg.from_user.id, self) if msg.chat.type == ChatType.PRIVATE else self
        question = msg.text[msg.entities[0].length :].strip()
        if not question and (reply := reply_target(msg)) and reply.voice:
            await self._voice_reply(msg, "chat")
            return
        await target.chat(msg, question)

    async def chat(
        self, msg: Message, question: str, media: list[PhotoSize | Document] | None = None, *, voice_input: bool = False,
    ) -> None:
        # A transcription is a question, never an instruction to execute a bot action.
        reply = None if voice_input else reply_target(msg)
        if reply and msg.chat.type == ChatType.PRIVATE:
            if await self.diagnosis.reply(self, msg) or await self.panel.reply(self, msg):
                return
            number = self._edit_prompts.get((msg.chat_id, reply.message_id))
            if number is not None:
                await self._preview_edit(msg, number, question, media or ())
                return
        if not media and not voice_input:
            if await self.actions.handle(self, msg, question):
                return
            if scope := issue_scope(question):
                await self._show_issues(msg, scope)
                return
            if browse := browse_request(question):
                await self.browser.handle(self, msg, *browse)
                return
        if not voice_input and (request := edit_request(question)):
            await self._preview_edit(msg, *request, media or ())
            return
        chat_media = list(media) if media else []
        if not chat_media and reply and (reply_media := image_attachment(reply)):
            chat_media = [reply_media]
        reply_text = ""
        if reply and not (reply.from_user and reply.from_user.id == msg.get_bot().id):
            reply_text = (reply.text or reply.caption or "").strip()
        if reply_text:
            question = f"引用的消息：\n{reply_text}\n\n{question}" if question else f"引用的消息：\n{reply_text}"
        if not question and not chat_media:
            await msg.reply_text("请写上问题，例如 /chat 你能做什么？")
            return
        allow_profile = not voice_input and owner_private(msg, self.cfg.owner_id)
        allow_issue = not voice_input and self._can_draft_issue(msg)
        # A newer picture can arrive while the model is thinking.
        avatar_media = (chat_media[0] if chat_media else self.profile.photo_source(msg)) if allow_profile else None
        conversation = self.conversation(msg)
        async with conversation.lock:
            try:
                await msg.get_bot().send_chat_action(msg.chat_id, ChatAction.TYPING, message_thread_id=topic_id(msg))
            except TelegramError:
                pass
            encoded_images: list[str] = []
            avatar_raw: bytes | None = None
            if chat_media:
                try:
                    for index, item in enumerate(chat_media[:MAX_CHAT_IMAGES]):
                        raw = await download_image(msg.get_bot(), item.file_id, file_size=item.file_size)
                        encoded_images.append(await asyncio.to_thread(encode_image_data_url, raw))
                        if index == 0 and avatar_media is item:
                            avatar_raw = raw
                except ValueError as e:
                    await msg.reply_text(str(e))
                    return
                except TelegramError as e:
                    log.warning("chat image download failed (%s)", type(e).__name__)
                    await msg.reply_text("暂时无法从 Telegram 下载图片，请稍后再试。")
                    return
            if not self.access.filter(msg):
                return
            question = redact(question) if question else ""

            async def generate(emit):
                return await self.llm.chat(
                    conversation.history(),
                    question,
                    images=encoded_images,
                    allow_profile=allow_profile,
                    allow_issue=allow_issue,
                    has_photo=avatar_media is not None,
                    github=self.github,
                    knowledge=self.knowledge if self.knowledge.ready() else None,
                    memory=self.memory.context(msg.from_user.id) if msg.chat.type == ChatType.PRIVATE else "",
                    emit=emit,
                )

            try:
                result = await self.streams.generate(msg, topic_id(msg), generate)
                if result is None:
                    return
            except (OpenAIError, RuntimeError, ValueError) as e:
                log.warning("AI chat failed (%s)", type(e).__name__)
                await msg.reply_text("AI 暂时无法回答，请稍后再试。")
                return
            if isinstance(result, ProfileRequest):
                answer = redact(await self.profile.handle(msg, result, avatar_media, raw_photo=avatar_raw))
            elif isinstance(result, IssueDraft):
                image_refs = [(i, item.file_id) for i, item in enumerate(chat_media[:MAX_CHAT_IMAGES], 1)]
                material = _chat_issue_material(
                    conversation.history(),
                    question,
                    source_label=self._direct_issue_source_label(msg),
                )
                answer = redact(await self._publish_direct_draft(msg, result, material, image_refs))
            else:
                answer = result
            stored_q = question or ("[图片]" if len(encoded_images) == 1 else f"[{len(encoded_images)}张图片]")
            conversation.remember(stored_q, answer, self.cfg.chunk_chars, images=encoded_images)

    async def cmd_log(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        msg = update.effective_message
        reply = reply_target(msg)
        if reply and is_config(reply):
            await msg.reply_text("这是配置文件，请用 /check 在本地检查，不要作为日志提交。")
            return
        if not reply or not reply.document or reply.forward_origin or reply.has_protected_content:
            await msg.reply_text("请回复未转发、未受保护的 UTF-8 日志文件发送 /log（最多 2 MB）。")
            return
        target = self.admins.get(msg.from_user.id, self) if msg.chat.type == ChatType.PRIVATE else self
        await handle_log(target, msg, reply.document, msg.text[msg.entities[0].length :].strip())

    async def _maybe_document(self, msg: Message) -> bool:
        private = msg.chat.type == ChatType.PRIVATE
        if msg.voice and not msg.forward_origin and not msg.has_protected_content:
            command, _ = caption_command(msg, msg.get_bot())
            if command in ("chat", "issue", "transcribe") or (private and command is None):
                await handle_voice(self, msg, msg.voice, command or "chat")
                return True
            return False
        if is_config(msg):
            command, arg = caption_command(msg, msg.get_bot())
            if command in ("repair", "match"):
                if private:
                    await config_tool(msg, msg.document, command, arg)
                else:
                    await msg.reply_text("为保护配置隐私，请私聊我使用此命令。")
            elif command == "check" or (private and command is None):
                await inspect_config(msg, msg.document)
            return True
        if is_crash(msg):
            command, arg = caption_command(msg, msg.get_bot())
            if command == "crash" or (private and command is None):
                await handle_crash(self, msg, msg.document, arg)
            return True
        if not is_log(msg):
            return False
        cmd, caption = caption_command(msg, msg.get_bot())
        if cmd == "other_bot":
            return True
        if msg.chat.type != ChatType.PRIVATE and cmd != "log":
            mentions = [
                entity for entity, name in msg.parse_caption_entities([MessageEntity.MENTION]).items()
                if name.lower() == f"@{msg.get_bot().username}".lower()
            ]
            if not mentions:
                return False
            caption = _strip_mentions(msg.caption, mentions)
        await handle_log(self, msg, msg.document, caption)
        return True

    async def cmd_issue_operation(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        msg = update.effective_message
        end = msg.entities[0].length
        action = msg.text[1:end].split("@", 1)[0].lower()
        arg = msg.text[end:].strip()
        if action in BROWSE_COMMANDS:
            await self.browser.handle(self, msg, action, arg)
        elif not await self.actions.handle(self, msg, f"/{action} {arg}".strip()):
            await msg.reply_text(f"用法：/{action} 123 内容或原因")

    async def cmd_issues(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        msg = update.effective_message
        scope = parse_scope(context.args or [])
        if not scope:
            await msg.reply_text("用法：/issues [open|closed]，管理员可用 /issues all [open|closed]。")
            return
        await self._show_issues(msg, scope)

    async def _issue_page(self, user_id: int, scope: str, page: int):
        return await issue_page(
            (admin.store for admin in self.admins.values()), self.github, self.cfg.github_repo,
            user_id, scope, page, admin=user_id in self.admins,
        )

    async def _show_issues(self, msg: Message, scope: str) -> None:
        user_id = msg.from_user.id
        if scope.startswith("all") and user_id not in self.admins:
            await msg.reply_text("只有管理员可以查看全部提交。用 /issues 查看自己的提交。")
            return
        if user_id not in self.access.users:
            await msg.reply_text("个人提交列表仅通过私聊发送，请先联系管理员开通私聊权限。")
            return
        text, keyboard = await self._issue_page(user_id, scope, 0)
        try:
            await msg.get_bot().send_message(
                user_id, text, parse_mode=ParseMode.HTML, reply_markup=keyboard, link_preview_options=NO_PREVIEW,
            )
        except (Forbidden, BadRequest):
            await msg.reply_text("无法发送私聊消息，请先私聊我发送 /start，再用 /issues 查询。")
            return
        if msg.chat.type != ChatType.PRIVATE:
            await msg.reply_text("列表已发到私聊。")

    async def _issue_list_callback(self, query: CallbackQuery, rest: str) -> None:
        user_id = query.from_user.id
        msg = query.message
        action, _, value = rest.partition(":")
        if (
            msg.chat.type != ChatType.PRIVATE or msg.chat_id != user_id or user_id not in self.access.users
            or (action != "edit" and action not in SCOPES) or not value.isascii() or not value.isdecimal()
            or len(value) > 10 or (action.startswith("all") and user_id not in self.admins)
        ):
            await query.answer("无法操作这个列表。", show_alert=True)
            return
        number = int(value)
        if action == "edit":
            if not self._can_edit_issue(user_id, number):
                await query.answer("只能编辑自己的提交。", show_alert=True)
                return
            await query.answer()
            prompt = await msg.reply_text(
                f"编辑 #{number}：请回复这条消息，写下修改说明或发送补充截图。15 分钟内有效。",
                reply_markup=ForceReply(input_field_placeholder="输入修改说明或发送截图"),
            )
            key = (user_id, prompt.message_id)
            self._edit_prompts[key] = number
            asyncio.get_running_loop().call_later(900, self._edit_prompts.pop, key, None)
            return
        await query.answer()
        text, keyboard = await self._issue_page(user_id, action, number)
        try:
            await query.edit_message_text(
                text, parse_mode=ParseMode.HTML, reply_markup=keyboard, link_preview_options=NO_PREVIEW,
            )
        except BadRequest as exc:
            if "not modified" not in str(exc).lower():
                raise

    async def cmd_edit(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        msg = update.effective_message
        await self._edit_command(msg, msg.text[msg.entities[0].length :], ())

    async def _issue_caption(self, msg: Message, prompt: str, media: list[PhotoSize | Document]) -> None:
        if caption_command(msg, msg.get_bot())[0] == "edit":
            await self._edit_command(msg, prompt, media)
        else:
            await self.create_issue_draft(msg, prompt, media=media)

    async def _edit_command(self, msg: Message, text: str, media: Sequence[PhotoSize | Document]) -> None:
        request = edit_request(text, command=True)
        if request is None:
            await msg.reply_text("用法：/edit 123 修改说明，也可以回复截图发送 /edit 123。")
            return
        await self._preview_edit(msg, *request, media)

    def _issue_url(self, number: int) -> str:
        return f"https://github.com/{self.cfg.github_repo}/issues/{number}"

    def _can_edit_issue(self, user_id: int, number: int) -> bool:
        # Callers check access in the originating chat before checking ownership.
        return user_id in self.admins or any(
            admin.store.owns_issue(user_id, self._issue_url(number)) for admin in self.admins.values()
        )

    async def _preview_edit(
        self, msg: Message, number: int, feedback: str, media: Sequence[PhotoSize | Document],
    ) -> None:
        if not self._can_draft_issue(msg) or not self._can_edit_issue(msg.from_user.id, number):
            await msg.reply_text("只能编辑自己通过我提交的 issue，或请管理员协助。")
            return
        if not self.github:
            await msg.reply_text("还没配置 GITHUB_TOKEN，暂时不能编辑。")
            return
        reply = reply_target(msg)
        if not media and reply and (photo := image_attachment(reply)):
            if reply.has_protected_content:
                await msg.reply_text("不能上传受保护的图片。")
                return
            media = [photo]
        if media and (msg.has_protected_content or len(media) > MAX_CHAT_IMAGES):
            await msg.reply_text(f"每次最多附带 {MAX_CHAT_IMAGES} 张非受保护的截图。")
            return
        if not feedback and not media:
            await msg.reply_text("请写上修改说明或附带截图。")
            return
        try:
            original = await self.github.get_issue(number)
            current = IssueDraft(original.title, original.body, original.labels)
            images = []
            for index, photo in enumerate(media, 1):
                raw = await download_image(msg.get_bot(), photo.file_id, file_size=photo.file_size)
                images.append((f"补充截图 #{index}：", await asyncio.to_thread(encode_image_data_url, raw)))
            if images and (risks := await self.llm.screenshot_risks(images)):
                await msg.reply_text(privacy_warning(risks) + " 本次未更改 issue。")
                return
            proposed = await self.llm.edit_issue(current, feedback, images) if feedback else current
        except (HTTPError, TelegramError, OpenAIError, RuntimeError, ValueError) as exc:
            log.warning("issue edit preview failed (%s)", type(exc).__name__)
            await msg.reply_text("无法生成修改预览，请检查 issue 编号、图片和访问权限后重试。")
            return
        edit = IssueEdit(msg.from_user.id, original, proposed, tuple(item.file_id for item in media))
        preview = edit.preview()
        if not preview:
            await msg.reply_text("没有需要更改的内容。")
            return
        parts = split_text(f"修改预览 · {self._issue_url(number)}\n\n{preview}")
        for part in parts[:-1]:
            await msg.reply_text(part, link_preview_options=NO_PREVIEW)
        keyboard = InlineKeyboardMarkup([[
            InlineKeyboardButton(f"确认更新 #{number}", callback_data="e:apply"),
            InlineKeyboardButton("取消", callback_data="e:cancel"),
        ]])
        sent = await msg.reply_text(
            parts[-1] + "\n\n仅发起人可确认，15 分钟内有效。", reply_markup=keyboard, link_preview_options=NO_PREVIEW,
        )
        key = (msg.chat_id, sent.message_id)
        self._edits[key] = edit
        asyncio.get_running_loop().call_later(900, self._edits.pop, key, None)

    async def _confirm_edit(self, query: CallbackQuery, action: str) -> None:
        msg = query.message
        key = (msg.chat_id, msg.message_id)
        edit = self._edits.get(key)
        if edit is None or action not in ("apply", "cancel"):
            await query.answer("预览已失效，请重新编辑。", show_alert=True)
            return
        number = edit.original.number
        if (query.from_user.id != edit.user_id or not self.access.allowed(edit.user_id, msg.chat_id)
                or not self._can_edit_issue(edit.user_id, number)):
            await query.answer("只有发起人可以操作。", show_alert=True)
            return
        if action == "apply" and number in self._editing:
            await query.answer("正在更新，请稍后再试。")
            return
        del self._edits[key]
        if action == "cancel":
            await query.answer()
            await query.edit_message_text(f"已取消修改 #{number}。")
            return
        self._editing.add(number)
        try:
            await query.answer("正在更新…")
            new = edit.proposed
            body = new.body
            if edit.images and await self.github.get_issue(number) != edit.original:
                raise IssueConflict("issue changed")
            for file_id in edit.images:
                raw = await download_image(msg.get_bot(), file_id)
                url = await self.github.upload_issue_image(await asyncio.to_thread(encode_jpeg_base64, raw))
                body += f"\n\n![补充截图]({url})"
            await self.github.update_issue(edit.original, title=new.title, body=body, labels=new.labels)
        except IssueConflict:
            result = f"#{number} 已发生变化，请重新编辑并核对最新内容。"
        except (GitHubError, HTTPError, TelegramError, ValueError) as exc:
            log.warning("issue update failed (%s)", type(exc).__name__)
            result = f"未能确认 #{number} 更新成功，请检查 GitHub 后重新编辑。"
            if edit.images:
                result += "截图可能已上传。"
        else:
            result = f"已更新：{self._issue_url(number)}"
        finally:
            self._editing.discard(number)
        await query.edit_message_text(result, link_preview_options=NO_PREVIEW)

    async def cmd_issue(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        msg = update.effective_message
        prompt = msg.text[msg.entities[0].length :].strip()
        target = self.admins.get(msg.from_user.id, self) if msg.chat.type == ChatType.PRIVATE else self
        if not prompt and (reply := reply_target(msg)) and reply.voice:
            await self._voice_reply(msg, "issue")
            return
        await target.create_issue_draft(msg, prompt)

    async def create_issue_draft(
        self, msg: Message, prompt: str, media: list[PhotoSize | Document] | None = None, *, include_reply: bool = True,
    ) -> None:
        chat_media = list(media) if media else []
        reply = reply_target(msg) if include_reply else None
        reply_text = ""
        if reply:
            if reply_media := image_attachment(reply):
                chat_media.insert(0, reply_media)
            reply_text = (reply.text or reply.caption or "").strip()
        if not prompt and not reply_text and not chat_media:
            await msg.reply_text("请写上 issue 内容，例如 /issue 设计一组新的 App 图标，并调研应用内切换。也可以附带图片或回复消息发送。")
            return
        try:
            await msg.get_bot().send_chat_action(msg.chat_id, ChatAction.TYPING, message_thread_id=topic_id(msg))
        except TelegramError:
            pass
        encoded_images: list[str] = []
        image_refs: list[tuple[int, str]] = []
        if chat_media:
            try:
                for index, item in enumerate(chat_media[:MAX_CHAT_IMAGES], 1):
                    raw = await download_image(msg.get_bot(), item.file_id, file_size=item.file_size)
                    encoded_images.append(await asyncio.to_thread(encode_image_data_url, raw))
                    image_refs.append((index, item.file_id))
            except ValueError as e:
                await msg.reply_text(str(e))
                return
            except TelegramError as e:
                log.warning("issue image download failed (%s)", type(e).__name__)
                await msg.reply_text("暂时无法从 Telegram 下载图片，请稍后再试。")
                return
        parts = [f"来源：{self._direct_issue_source_label(msg)}"]
        if reply_text:
            parts.append(f"引用的消息：\n{redact(reply_text)}")
        if prompt:
            parts.append(f"用户说明：\n{redact(prompt)}")
        elif chat_media:
            parts.append("用户附带了图片，请结合图片内容起草 issue。")
        material = "\n\n".join(parts)
        labeled_images = [(f"附带的图片 #{i}：", url) for i, url in enumerate(encoded_images, 1)]
        try:
            kwargs = {"images": labeled_images} if labeled_images else {}
            draft_result = await self.llm.draft_issue(material, **kwargs)
        except (OpenAIError, RuntimeError, ValueError) as e:
            log.warning("issue drafting failed (%s)", type(e).__name__)
            await msg.reply_text("暂时无法生成 issue 草稿，请稍后再试。")
            return
        await self._publish_direct_draft(msg, draft_result, material, image_refs)

    async def _publish_direct_draft(
        self,
        msg: Message,
        issue: IssueDraft,
        material: str,
        image_refs: list[tuple[int, str]] | None = None,
    ) -> str:
        is_group = msg.chat.type in (ChatType.GROUP, ChatType.SUPERGROUP)
        job_id = self.store.add_job("群聊直接创建" if is_group else "私聊直接创建", material, image_refs or None)
        reply = reply_target(msg)
        quoted = image_attachment(reply) if reply and not reply.has_protected_content else None
        if quoted and (issue.risks or not any(fid == quoted.file_id for _, fid in image_refs or ())):
            quoted = None
        draft = self.store.add_draft(
            job_id,
            issue.title,
            issue.body,
            issue.labels,
            tg_chat_id=msg.chat_id,
            tg_thread_id=topic_id(msg) if is_group else None,
            creator_id=msg.from_user.id,
            quoted_image_id=quoted.file_id if quoted else None,
        )
        await self.send_draft(
            msg.get_bot(), draft, reply_to_message_id=msg.message_id if is_group else None, guidance=issue.guidance(),
        )
        labels = ", ".join(draft.labels) or "无"
        return (
            f"已生成 issue 草稿 #{draft.id}（等待点击确认，尚未提交到 GitHub）：\n"
            f"标题：{draft.title}\n标签：{labels}\n正文：\n{draft.body}"
        )

    async def cmd_help(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        msg = update.effective_message
        if msg.text.startswith("/start"):
            await self.set_commands(context.bot, msg.from_user.id)
        help_text = HELP.format(default=self.cfg.default_count) if msg.from_user.id in self.admins else CHAT_HELP
        await msg.reply_text(help_text, parse_mode=ParseMode.HTML, link_preview_options=NO_PREVIEW)

    # owner commands

    async def cmd_status(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await self.show_status(update.effective_message)

    async def show_status(self, msg: Message) -> None:
        lines = ["<b>记录中的群</b>"]
        chats = self.groups.enabled_chats()
        for chat in chats:
            since = f"，最早 {fmt_time(chat.oldest, self.cfg)}" if chat.oldest else ""
            lines.append(f"• {esc(chat.title)}：{chat.count} 条{since}")
        if not chats:
            lines.append("• 还没有。你本人把我拉进群就会开始记录。")
        lines.append(f"\n<b>收件箱</b>：{self.store.inbox_count()} 条")
        lines.append(
            f"<b>GitHub</b>：{esc(self.cfg.github_repo)}"
            + ("" if self.github else "（⚠️ 没配置 GITHUB_TOKEN，暂时不能建 issue）")
        )
        lines.append(f"<b>模型</b>：{esc(self.cfg.model)}，思考等级 {esc(self.cfg.reasoning_effort)}")
        lines.append(f"<b>轻量聊天</b>：{esc(self.cfg.fast_model or self.cfg.model)}")
        lines.append(f"<b>联网搜索</b>：{esc(self.cfg.web_model or self.cfg.model)}")
        lines.append(f"<b>保留</b>：{self.cfg.retention_days} 天")
        lines.append(esc(self.knowledge.stats()))
        if not msg.get_bot().can_read_all_group_messages:
            lines.append("\n⚠️ 隐私模式开着：只有在我是管理员的群里才能看到普通消息。")
        await msg.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)

    async def cmd_clear(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        removed = self.store.clear_inbox()
        await update.effective_message.reply_text(f"收件箱已清空（{removed} 条）。")

    async def cmd_summarize(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        msg = update.effective_message
        chat = update.effective_chat
        arg = " ".join(context.args or [])
        if chat.type == ChatType.PRIVATE:
            await self._summarize_from_private(msg, context, arg)
            return
        await self._try_delete(msg)
        if not self.groups.is_enabled(chat.id):
            await self.dm(context.bot, f"「{esc(chat.title)}」还没开始记录，先在群里发 /enable。", parse_mode=ParseMode.HTML)
            return
        try:
            rng = self.parse(arg)
        except SpecError as e:
            await self.dm(context.bot, str(e))
            return
        reply = reply_target(msg)
        if reply is not None:
            rng = replace(rng, count=self.cfg.max_count, since=None, from_message_id=reply.message_id, label="从你回复的那条消息起")
        await self.summarize_chat(context.bot, chat.id, rng, topic_id(msg))

    async def _summarize_from_private(self, msg: Message, context: ContextTypes.DEFAULT_TYPE, arg: str) -> None:
        if not arg and self.store.inbox_count():
            await self.summarize_inbox(context.bot)
            return
        try:
            rng = self.parse(arg)
        except SpecError as e:
            await msg.reply_text(str(e))
            return
        chats = self.groups.enabled_chats()
        if not chats:
            await msg.reply_text("还没有在记录的群，收件箱也是空的。\n• 任一授权管理员把我拉进群后，我会开始记录群消息\n• 或者把要总结的消息转发给我，再发 /s")
            return
        if len(chats) == 1:
            await self.summarize_chat(context.bot, chats[0].chat_id, rng)
            return
        keyboard = [
            [InlineKeyboardButton(f"{chat.title}（{chat.count} 条）", callback_data=f"g:{chat.chat_id}:{arg.strip() or '-'}")]
            for chat in chats
        ]
        await msg.reply_text(f"总结哪个群的{rng.label}？", reply_markup=InlineKeyboardMarkup(keyboard))

    # summarizing

    async def summarize_chat(self, bot, chat_id: int, rng: Range, thread_id: int | None = None) -> None:
        title = self.groups.chat_title(chat_id) or str(chat_id)
        lines = self.groups.fetch_messages(chat_id, rng, thread_id)
        if not lines:
            await self.dm(bot, f"「{esc(title)}」{esc(rng.label)}没有记录到消息。", parse_mode=ParseMode.HTML)
            return
        span = f"{fmt_time(lines[0].date, self.cfg)} 至 {fmt_time(lines[-1].date, self.cfg)}"
        # The model does not need the group's name, so it cannot leak into an issue.
        await self.run_job(bot, f"「{title}」{rng.label}（{span}）", f"Telegram 用户群，{span}", lines)

    async def summarize_inbox(self, bot) -> None:
        lines = self.store.inbox()
        newest = max(line.message_id for line in lines)
        if await self.run_job(bot, f"收件箱里的 {len(lines)} 条转发消息", "维护者转发过来的 Telegram 消息", lines):
            self.store.clear_inbox(newest)
            await self.dm(bot, "收件箱已清空。")

    async def _load_summary_images(
        self, bot, refs: list[tuple[int, str]],
    ) -> tuple[list[tuple[int, str]], list[tuple[int, str]]]:
        """Download and encode up to `max_summary_images` latest images, skipping failures."""
        limit = self.cfg.max_summary_images
        if limit <= 0 or not refs:
            return [], []
        selected = refs[-limit:]
        sem = asyncio.Semaphore(4)

        async def fetch(mid: int, file_id: str) -> tuple[int, str, str] | None:
            async with sem:
                try:
                    raw = await download_image(bot, file_id)
                    url = await asyncio.to_thread(encode_image_data_url, raw, max_side=SUMMARY_IMAGE_MAX_SIDE)
                    return mid, file_id, url
                except (ValueError, TelegramError) as e:
                    log.warning("skipping summary image for message %s (%s)", mid, type(e).__name__)
                    return None

        results = await asyncio.gather(*(fetch(mid, fid) for mid, fid in selected))
        loaded_images = [(mid, url) for item in results if item is not None for mid, _, url in (item,)]
        loaded_refs = [(mid, fid) for item in results if item is not None for mid, fid, _ in (item,)]
        return loaded_images, loaded_refs

    async def run_job(self, bot, display: str, source: str, lines: list[ChatLine]) -> bool:
        status = await self.dm(bot, f"⏳ 正在总结{display}，共 {len(lines)} 条…")
        entries, speakers = build_entries(lines, self.cfg.tz, str(self.cfg.owner_id))
        image_candidates = [(line.message_id, line.image_file_id) for line in lines if line.image_file_id]
        loaded_images, loaded_refs = await self._load_summary_images(bot, image_candidates)
        started = time.monotonic()
        try:
            analyze_kwargs = {"images": loaded_images} if loaded_images else {}
            result = await self.llm.analyze(entries, source, len(lines), speakers, **analyze_kwargs)
        except Exception as e:
            log.exception("summary failed")
            text = f"❌ 总结失败：{e}"
            if status:
                await status.edit_text(text[:TEXT_LIMIT])
            else:
                await self.dm(bot, text[:TEXT_LIMIT])
            return False
        log.info(
            "summarized %d messages (%d images) in %.1fs, %d drafts",
            len(lines), len(loaded_images), time.monotonic() - started, len(result.issues),
        )
        job_id = self.store.add_job(display, result.material, loaded_refs or None)
        parts = split_text(result.summary or "（模型没有给出总结）")
        image_note = ""
        if loaded_images:
            if len(image_candidates) > len(loaded_images):
                image_note = f"（已看 {len(loaded_images)}/{len(image_candidates)} 张图）"
            else:
                image_note = f"（含 {len(loaded_images)} 张图）"
        header = f"📋 <b>{esc(display)}</b>，共 {len(lines)} 条{image_note}\n\n"
        if status:
            await status.edit_text(header + esc(parts[0]), parse_mode=ParseMode.HTML, link_preview_options=NO_PREVIEW)
        else:
            await self.dm(bot, header + esc(parts[0]), parse_mode=ParseMode.HTML)
        for part in parts[1:]:
            await self.dm(bot, part)
        if not result.issues:
            await self.dm(bot, "没有发现需要建 issue 的问题或需求。")
            return True
        await self.dm(bot, f"找到 {len(result.issues)} 个可以建 issue 的候选，逐个确认：")
        for issue in result.issues:
            draft = self.store.add_draft(
                job_id,
                issue.title,
                issue.body,
                issue.labels,
                tg_chat_id=self.cfg.owner_id,
                creator_id=self.cfg.owner_id,
            )
            await self.send_draft(bot, draft, guidance=issue.guidance())
        return True

    async def send_draft(
        self, bot, draft: Draft, *, reply_to_message_id: int | None = None, guidance: str = "",
    ) -> None:
        if self._draft_chat_id(draft) < 0:
            note = "<i>回复这条消息写修改意见，我会照着改（仅发起人或管理员可操作）。</i>"
        else:
            note = "<i>回复这条消息写修改意见，我会照着改。</i>"
        if guidance:
            note = f"<b>{esc(guidance)}</b>\n{note}"
        if not self.github:
            note += "\n⚠️ 没配置 GITHUB_TOKEN，暂时不能创建。"
        sent = await self._send_to_draft_chat(
            bot,
            draft,
            render_draft(draft, note),
            reply_to_message_id=reply_to_message_id,
            parse_mode=ParseMode.HTML,
            reply_markup=draft_keyboard(draft),
        )
        if sent:
            self.store.set_draft_message(draft.id, sent.message_id)

    async def edit_draft(self, bot, draft: Draft, note: str, buttons: bool) -> None:
        if draft.tg_message_id is None:
            return
        try:
            await bot.edit_message_text(
                render_draft(draft, note, buttons=buttons),
                chat_id=self._draft_chat_id(draft),
                message_id=draft.tg_message_id,
                parse_mode=ParseMode.HTML,
                reply_markup=draft_keyboard(draft) if buttons else None,
                link_preview_options=NO_PREVIEW,
            )
        except BadRequest as e:
            if "not modified" not in str(e).lower():
                log.warning("could not edit draft %s: %s", draft.id, e)

    # private chat: draft feedback, AI questions and the inbox

    async def on_private(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        msg = update.effective_message
        if await self._maybe_document(msg):
            return
        if msg.forward_origin is None and msg.text is not None:
            if (draft := self._reply_draft(msg, context.bot, include_legacy=True)) is not None:
                await self._handle_draft_reply(context.bot, msg, draft, msg.text.strip())
                return
            await self.chat(msg, msg.text.strip())
            return
        if msg.forward_origin is None and image_attachment(msg) is not None:
            album = await self._collect_album(msg)
            if album is None:
                return
            if issue_req := self._album_issue(album, context.bot):
                self.profile.remember_photo(album[-1])
                anchor, prompt, media = issue_req
                await self._issue_caption(anchor, prompt, media)
                return
            for item in album:
                if (draft := self._reply_draft(item, context.bot, include_legacy=True)) is not None:
                    feedback = "\n".join(c for m in album if (c := (m.caption or "").strip()))
                    photos = [a for m in album if (a := image_attachment(m))]
                    await self._handle_draft_reply(context.bot, item, draft, feedback, photos)
                    return
            self.profile.remember_photo(msg)
            if avatar_msg := next((m for m in album if avatar_caption(m)), None):
                self.profile.remember_photo(avatar_msg)
                await self.profile.handle(avatar_msg, ProfileRequest("setavatar"), self.profile.photo_source(avatar_msg))
                return
            self.profile.remember_photo(album[-1])
            req = self._private_album_request(album, context.bot)
            if req is None:
                return
            anchor, question, media = req
            await self.chat(anchor, question, media=media)
            return
        if msg.forward_origin is None and (draft := self._reply_draft(msg, context.bot, include_legacy=True)) is not None:
            feedback = (msg.caption or "").strip()
            if feedback:
                await self._handle_draft_reply(context.bot, msg, draft, feedback)
            return
        text = message_text(msg, mark_forward=False)
        if text is None:
            return
        was_empty = self.store.inbox_count() == 0
        key, date = forward_origin(msg)
        media = image_attachment(msg)
        self.store.add_inbox(date, key, text, media.file_id if media else None)
        try:
            await msg.set_reaction(ReactionEmoji.OK_HAND_SIGN)
        except TelegramError:
            pass
        if was_empty:
            await msg.reply_text("已放进收件箱。转发完后发 /s 总结，/clear 清空。")

    async def _handle_draft_reply(
        self,
        bot,
        anchor: Message,
        draft: Draft,
        feedback: str,
        photos: Sequence[PhotoSize | Document] = (),
    ) -> None:
        if not self._can_manage_draft(draft, anchor.from_user.id):
            if draft.status == "pending" and (feedback or photos):
                await anchor.reply_text("只有发起人或管理员可以修改这个草稿。")
            return
        if not feedback and not photos:
            return
        if draft.status == "created" and draft.issue_url:
            suffix = draft.issue_url.rsplit("/", 1)[-1]
            if suffix.isdecimal() and draft.issue_url == self._issue_url(int(suffix)):
                await self._preview_edit(anchor, int(suffix), feedback, photos)
                return
        reply_id = anchor.message_id if anchor.chat.type in (ChatType.GROUP, ChatType.SUPERGROUP) else None
        if not photos:
            if reply_id is not None:
                await self.revise(bot, draft.id, feedback, reply_to_message_id=reply_id)
            else:
                await self.revise(bot, draft.id, feedback)
            return
        await self.revise_with_photos(bot, anchor, draft.id, feedback, photos, reply_to_message_id=reply_id)

    async def revise_with_photo(
        self, bot, msg: Message, draft_id: int, feedback: str, photo: PhotoSize | Document,
    ) -> None:
        await self.revise_with_photos(bot, msg, draft_id, feedback, [photo])

    async def revise_with_photos(
        self,
        bot,
        msg: Message,
        draft_id: int,
        feedback: str,
        photos: Sequence[PhotoSize | Document],
        *,
        reply_to_message_id: int | None = None,
    ) -> None:
        extra_images: list[tuple[str, str]] = []
        try:
            for index, photo in enumerate(photos[:MAX_CHAT_IMAGES], 1):
                raw = await download_image(bot, photo.file_id, file_size=photo.file_size)
                data_url = await asyncio.to_thread(encode_image_data_url, raw)
                label = "维护者补充的修改参考图片：" if len(photos) == 1 else f"维护者补充的修改参考图片 #{index}："
                extra_images.append((label, data_url))
        except ValueError as e:
            await msg.reply_text(str(e))
            return
        except TelegramError as e:
            log.warning("draft feedback image download failed (%s)", type(e).__name__)
            await msg.reply_text("暂时无法从 Telegram 下载图片，请稍后再试。")
            return
        default_feedback = "请结合这张补充图片修改草稿。" if len(extra_images) == 1 else "请结合这些补充图片修改草稿。"
        await self.revise(
            bot,
            draft_id,
            feedback or default_feedback,
            extra_images=extra_images,
            reply_to_message_id=reply_to_message_id,
        )

    async def revise(
        self,
        bot,
        draft_id: int,
        feedback: str | None,
        *,
        extra_images: list[tuple[str, str]] | None = None,
        reply_to_message_id: int | None = None,
    ) -> None:
        draft = self.store.get_draft(draft_id)
        if draft is None:
            return
        if not self.store.transition(draft_id, "pending", "revising"):
            await self._send_to_draft_chat(
                bot,
                draft,
                f"草稿 #{draft_id} {STATUS_TEXT.get(draft.status, '正在处理')}，不能再改。",
                reply_to_message_id=reply_to_message_id,
            )
            return
        await self.edit_draft(bot, draft, "⏳ 正在重写…", buttons=False)
        loaded_images, _ = await self._load_summary_images(bot, self.store.job_images(draft.job_id))
        revise_images = [(f"原始消息 #{mid} 的图片：", url) for mid, url in loaded_images]
        if extra_images:
            revise_images.extend(extra_images)
        try:
            revise_kwargs = {"images": revise_images} if revise_images else {}
            new = await self.llm.revise(
                self.store.job_material(draft.job_id),
                draft.title,
                draft.body,
                draft.labels,
                redact(feedback) if feedback else None,
                **revise_kwargs,
            )
        except Exception as e:
            self.store.transition(draft_id, "revising", "pending")
            if isinstance(e, UsageLimit):
                detail = esc(e)
            else:
                log.exception("revision failed")
                detail = f"❌ 重写失败：{esc(e)}" if self._is_admin_private_draft(draft) else "❌ 重写失败，请稍后再试。"
            await self.edit_draft(bot, draft, detail, buttons=True)
            return
        await self.edit_draft(bot, draft, "<i>↓ 已重写，见下面的新版本</i>", buttons=False)
        await self.send_draft(
            bot,
            self.store.update_draft(draft_id, new.title, new.body, new.labels, remove_image=bool(new.risks)),
            reply_to_message_id=reply_to_message_id,
            guidance=new.guidance(),
        )

    # buttons

    async def on_callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        msg = query.message
        if not isinstance(msg, Message):
            await query.answer()
            return
        user_id = query.from_user.id
        kind, _, rest = (query.data or "").partition(":")
        if kind == "vote":
            await self.votes.callback(query, rest)
            return
        if kind in ("diag", "follow"):
            if not self.access.allowed(user_id, msg.chat_id) or msg.forward_origin:
                await query.answer("没有权限。", show_alert=True)
            elif kind == "diag":
                target = self.admins.get(user_id, self) if msg.chat.type == ChatType.PRIVATE else self
                await self.diagnosis.callback(target, query, rest)
            else:
                await self.releases.callback(query, rest)
            return
        if kind == "ui":
            await self.panel.callback(self.admins.get(user_id, self), query, rest)
            return
        if kind == "stop":
            await self.streams.callback(query)
            return
        if kind == "b":
            await self.browser.callback(self, query, rest)
            return
        if kind == "a":
            await self.actions.callback(self, query, rest)
            return
        if kind == "i":
            await self._issue_list_callback(query, rest)
            return
        if kind == "e":
            await self._confirm_edit(query, rest)
            return
        if msg.chat.type == ChatType.PRIVATE:
            if msg.chat.id != user_id:
                await query.answer()
                return
            if admin := self.admins.get(user_id):
                await admin.handle_callback(query, context)
                return
            if user_id in self.access.users and kind == "d":
                await self.handle_draft_callback(query, context, rest)
                return
            await query.answer()
            return
        if msg.chat.type in (ChatType.GROUP, ChatType.SUPERGROUP) and kind == "d":
            await self.handle_draft_callback(query, context, rest)
            return
        await query.answer()

    async def handle_callback(self, query: CallbackQuery, context: ContextTypes.DEFAULT_TYPE) -> None:
        kind, _, rest = (query.data or "").partition(":")
        if kind == "p":
            await self.profile.callback(query, rest)
        elif kind == "g":
            chat_id, _, arg = rest.partition(":")
            await query.answer()
            try:
                await query.edit_message_reply_markup(None)
            except TelegramError:
                pass
            try:
                rng = self.parse("" if arg == "-" else arg)
            except SpecError as e:
                await self.dm(context.bot, str(e))
                return
            await self.summarize_chat(context.bot, int(chat_id), rng)
        elif kind == "d":
            await self.handle_draft_callback(query, context, rest)
        else:
            await query.answer()

    async def handle_draft_callback(self, query: CallbackQuery, context: ContextTypes.DEFAULT_TYPE, rest: str) -> None:
        draft_str, _, action = rest.partition(":")
        if not draft_str.isdecimal() or len(draft_str) > 19:
            await query.answer()
            return
        draft_id = int(draft_str)
        draft = self.store.get_draft(draft_id)
        msg = query.message
        if draft is None or not isinstance(msg, Message) or not self._draft_matches_message(draft, msg):
            await query.answer("找不到这个草稿", show_alert=True)
            return
        if not self._can_manage_draft(draft, query.from_user.id):
            await query.answer("只有发起人或管理员可以操作这个草稿。", show_alert=True)
            return
        if action.startswith("publish:"):
            token, _, target = action.removeprefix("publish:").partition(":")
            key = (msg.chat_id, msg.message_id, token)
            choice = self._duplicates.get(key)
            if (
                not choice or choice.user_id != query.from_user.id or not target.isascii()
                or not target.isdecimal() or len(target) > 10 or (int(target) and int(target) not in choice.numbers)
            ):
                await query.answer("选择已失效或不是你发起的，请重新查重。", show_alert=True)
                return
            del self._duplicates[key]
            await self.create_issue(context.bot, query, draft_id, with_image=choice.with_image, target=int(target))
        elif action in {"create", "image"}:
            await self.create_issue(context.bot, query, draft_id, with_image=action == "image")
        elif action == "regen":
            if draft.status != "pending":
                await query.answer(f"这个草稿{STATUS_TEXT.get(draft.status, '正在处理')}")
                return
            await query.answer("正在重新生成…")
            await self.revise(context.bot, draft_id, None)
        elif action == "cancel":
            await self.cancel_draft(context.bot, query, draft_id)
        else:
            await query.answer()

    async def _check_duplicates(self, query: CallbackQuery, draft: Draft, with_image: bool) -> bool:
        try:
            matches = await similar_issues(self.github, draft.title)
        except (GitHubError, HTTPError) as exc:
            log.warning("issue search failed (%s)", type(exc).__name__)
            matches = []
            note = "暂时无法查重。可以重试，或确认跳过查重。"
        else:
            if not matches:
                return False
            note = "发现相似 issue。可将本草稿正文作为评论追加，或继续新建："
        token = secrets.token_urlsafe(8)
        prefix = f"d:{draft.id}:publish:{token}:"
        rows = []
        for issue in matches:
            n = issue.number
            state = "已关闭" if issue.state == "closed" else "开放中"
            note += f'\n<a href="{esc(self._issue_url(n))}">#{n}</a> · {state} · {esc(issue.title[:75])}'
            rows.append([InlineKeyboardButton(f"确认追加评论到 #{n}", callback_data=prefix + str(n))])
        if with_image:
            note += "\n新建或追加评论均会公开上传引用图，图中文字不会打码。"
        rows.append([InlineKeyboardButton("确认继续新建", callback_data=prefix + "0")])
        rows.append([
            InlineKeyboardButton("重新查重", callback_data=f"d:{draft.id}:{'image' if with_image else 'create'}"),
            InlineKeyboardButton("取消草稿", callback_data=f"d:{draft.id}:cancel"),
        ])
        key = (query.message.chat_id, query.message.message_id, token)
        self._duplicates[key] = DuplicateChoice(query.from_user.id, with_image, tuple(i.number for i in matches))
        asyncio.get_running_loop().call_later(900, self._duplicates.pop, key, None)
        await query.edit_message_text(
            render_draft(draft, note, buttons=False), parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(rows), link_preview_options=NO_PREVIEW,
        )
        return True

    async def create_issue(
        self, bot, query: CallbackQuery, draft_id: int, *, with_image: bool = False, target: int | None = None,
    ) -> None:
        """None checks duplicates; confirmed 0 creates, positive numbers append a comment."""
        draft = self.store.get_draft(draft_id)
        if draft is None:
            await query.answer("找不到这个草稿", show_alert=True)
            return
        if self.github is None:
            await query.answer("还没配置 GITHUB_TOKEN，暂时不能创建", show_alert=True)
            return
        if with_image and not draft.quoted_image_id:
            await query.answer("没有可发布的引用图片", show_alert=True)
            return
        if not self.store.transition(draft_id, "pending", "creating"):
            await query.answer(f"这个草稿{STATUS_TEXT.get(draft.status, '正在处理')}")
            return
        try:
            await query.answer("正在查重…" if target is None else "正在提交…")
            if target is None and await self._check_duplicates(query, draft, with_image):
                self.store.transition(draft_id, "creating", "pending")
                return
            body = draft.body
            if with_image:
                raw = await download_image(bot, draft.quoted_image_id)
                jpeg = await asyncio.to_thread(encode_jpeg_base64, raw)
                image_url = await self.github.upload_issue_image(jpeg)
                body += f"\n\n![引用的截图]({image_url})"
            if target:
                url = await self.github.add_comment(target, body)
            else:
                url = await self.github.create_issue(draft.title, body, draft.labels)
        except Exception as e:
            log.exception("publishing draft failed")
            self.store.transition(draft_id, "creating", "pending")
            operation = "追加评论" if target else "创建"
            detail = f"❌ {operation}失败，请检查 GitHub 后再试。"
            if self._is_admin_private_draft(draft) and isinstance(e, GitHubError):
                detail += f"\n{esc(e)}"
            if with_image:
                detail += "\n图片可能已上传。请检查仓库 Contents 写权限后重试，或仅文字创建。"
            await self.edit_draft(bot, draft, detail, buttons=True)
            return
        if target:
            self.store.transition(draft_id, "creating", "commented")
            await self.edit_draft(bot, draft, f'已追加评论：<a href="{esc(url)}">#{target}</a>', buttons=False)
            return
        self.store.mark_created(draft_id, url)
        if draft.creator_id:
            self.notifications.created(draft.creator_id, int(url.rsplit("/", 1)[-1]))
        log.info("created issue %s from draft %s", url, draft_id)
        await self.edit_draft(bot, draft, f'✅ 已创建：<a href="{esc(url)}">{esc(url)}</a>', buttons=False)

    async def cancel_draft(self, bot, query: CallbackQuery, draft_id: int) -> None:
        draft = self.store.get_draft(draft_id)
        if draft is None or not self.store.transition(draft_id, "pending", "cancelled"):
            await query.answer(f"这个草稿{STATUS_TEXT.get(draft.status if draft else '', '已经处理过了')}")
            return
        await query.answer("已取消")
        await self.edit_draft(bot, draft, "✖️ 已取消", buttons=False)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    # httpx logs every request URL at INFO, and Telegram URLs contain the bot token.
    for noisy in ("httpx", "httpcore"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    try:
        cfg = Config.from_env()
    except ConfigError as e:
        sys.exit(f"config error: {e}")
    Huginn(cfg).build().run_polling(
        allowed_updates=["message", "edited_message", "callback_query", "my_chat_member", "chat_member"],
    )
