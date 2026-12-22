"""Owner-only Telegram profile changes. A model request can only create a preview."""

from __future__ import annotations

import asyncio
import io
import logging
import re
import secrets
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

from openai import OpenAIError
from PIL import Image, ImageOps
from telegram import (
    Bot,
    BotCommand,
    BotCommandScopeChat,
    CallbackQuery,
    Document,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputFile,
    InputProfilePhotoStatic,
    LinkPreviewOptions,
    Message,
    PhotoSize,
    Update,
)
from telegram.constants import ChatType
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from .config import Config
from .media import (
    IMAGE_FORMATS,
    MAX_IMAGE_BYTES,
    MAX_IMAGE_PIXELS,
    download_image,
    image_attachment,
)
from .redact import redact
from .store import Store

if TYPE_CHECKING:
    from .llm import Summarizer

log = logging.getLogger("huginn")
NO_PREVIEW = LinkPreviewOptions(is_disabled=True)
TTL = 600
MAX_BYTES = MAX_IMAGE_BYTES
PROFILE_COMMANDS = {
    "profile": "查看机器人资料",
    "setname": "修改显示名称",
    "setbio": "修改个人简介",
    "setdescription": "修改欢迎介绍",
    "setavatar": "回复图片设置头像",
    "removeavatar": "删除头像",
    "genavatar": "用 AI 生成头像",
    "menu": "查看或调整私聊命令菜单",
    "leave": "选择要退出的群",
}
COMMANDS = {
    "chat": "向 AI 提问", "new": "开始新对话", "s": "总结群聊或收件箱",
    "panel": "打开控制面板", "stop": "停止当前回答", "kb": "查询项目知识库", "usage": "查看 AI 用量",
    "diagnose": "逐步排查 ArkClash 故障", "check": "回复 Clash YAML 文件检查配置", "download": "下载最新正式版或测试版",
    "repair": "私聊回复 YAML 生成修复副本", "match": "私聊回复配置模拟域名或 IP 规则",
    "crash": "分析崩溃堆栈", "web": "联网搜索并提供来源", "vote": "发起功能需求投票", "rank": "查看需求排行榜",
    "voice": "回复语音提问或起草 Issue", "transcribe": "回复语音转写文字",
    "builds": "查看或订阅 GitHub 构建通知", "buildlog": "分析指定构建的失败日志", "artifacts": "查看或订阅测试包",
    "memory": "查看私聊长期记忆", "remember": "保存设备、系统、配置或偏好", "forget": "删除长期记忆",
    "daily": "查看或订阅项目简报", "changelog": "整理版本更新日志",
    "access": "查看聊天权限", "grant": "授权聊天用户", "revoke": "撤销聊天权限", "release": "管理版本推送",
    "issue": "直接起草 GitHub issue", "issues": "查看我提交的 issue", "edit": "编辑已提交的 GitHub issue",
    "log": "回复运行日志，分析并起草 issue",
    "search": "搜索 GitHub issue", "detail": "查看 issue 与讨论", "comment": "追加评论",
    "close": "关闭 issue", "reopen": "重新打开 issue",
    "subscribe": "订阅 issue 通知", "unsubscribe": "取消订阅",
    "status": "查看状态", "clear": "清空收件箱", "help": "使用说明",
    **PROFILE_COMMANDS,
}
DEFAULT_MENU = (
    "panel", "chat", "stop", "new", "kb", "usage", "access", "grant", "revoke", "release",
    "diagnose", "check", "download", "memory", "remember", "forget", "daily", "changelog",
    "repair", "match", "crash", "web", "voice", "transcribe", "vote", "rank", "artifacts", "builds", "buildlog",
    "s", "issue", "issues", "edit", "log", "search", "detail", "comment", "close", "reopen",
    "subscribe", "unsubscribe", "status", "clear", "profile", "help",
)
TEXT_FIELDS = {
    "setname": ("显示名称", 64),
    "setbio": ("个人简介", 120),
    "setdescription": ("欢迎介绍", 512),
}


@dataclass(frozen=True)
class ProfileRequest:
    action: str
    value: str = ""


@dataclass(frozen=True)
class Pending:
    request: ProfileRequest
    message_id: int
    expires: float
    photo: bytes | None = None


def owner_private(msg: Message, owner: int) -> bool:
    return bool(
        msg.chat.type == ChatType.PRIVATE and msg.chat_id == owner
        and msg.from_user and msg.from_user.id == owner and not msg.sender_chat and not msg.forward_origin
    )


def attachment(msg: Message) -> PhotoSize | Document | None:
    return image_attachment(msg)


def avatar_caption(msg: Message) -> bool:
    caption = (msg.caption or "").strip()
    if not caption or not attachment(msg):
        return False
    if caption.startswith("/"):
        return caption.split()[0].lower() in ("/setavatar", f"/setavatar@{msg.get_bot().username}".lower())
    return bool(re.search(
        r"^头像$|(?:换|设为|设置|当|做|用这|改成|作为).{0,25}头像|头像.{0,8}(?:换成|改成|设为|用这)"
        r"|^(?:(?:use|set|change|replace)\b.*)?\b(?:avatar|profile photo|profile picture)\b",
        caption, re.IGNORECASE,
    ))


def square_jpeg(raw: bytes | bytearray) -> bytes:
    """Strip metadata, handle phone orientation and show the exact crop before publishing."""
    if len(raw) > MAX_BYTES:
        raise ValueError("请发 10 MB 以内的图片。")
    try:
        with Image.open(io.BytesIO(raw), formats=IMAGE_FORMATS) as image:
            if image.width * image.height > MAX_IMAGE_PIXELS or getattr(image, "is_animated", False):
                raise ValueError("请发 1600 万像素以内的静态图片。")
            image.draft("RGB", (640, 640))
            square = ImageOps.fit(ImageOps.exif_transpose(image), (640, 640), Image.Resampling.LANCZOS)
            rgba = square.convert("RGBA")
            rgb = Image.new("RGB", square.size, "white")
            rgb.paste(rgba, mask=rgba.getchannel("A"))
            output = io.BytesIO()
            rgb.save(output, "JPEG", quality=92)
            return output.getvalue()
    except (OSError, SyntaxError, Image.DecompressionBombError) as exc:
        raise ValueError("请发有效的 JPG、PNG 或 WebP 静态图片。") from exc


def menu_names(value: str) -> list[str]:
    names = [s.removeprefix("/").lower() for s in re.split(r"[\s,，]+", value) if s]
    if not names or len(names) != len(set(names)) or any(name not in COMMANDS for name in names):
        raise ValueError("请从以下命令中选择，每个只写一次。\n" + " ".join(COMMANDS))
    return names


class ProfileManager:
    def __init__(self, cfg: Config, store: Store, llm: Summarizer):
        self.cfg = cfg
        self.store = store
        self.llm = llm
        self.pending: dict[str, Pending] = {}
        self._recent: dict[int | None, tuple[PhotoSize | Document, asyncio.TimerHandle]] = {}
        self._images = asyncio.Lock()
        self._writes = asyncio.Lock()

    def remember_photo(self, msg: Message) -> None:
        media = attachment(msg)
        if media and owner_private(msg, self.cfg.owner_id):
            topic = msg.message_thread_id if msg.is_topic_message else None
            self.forget_photo(topic)
            timer = asyncio.get_running_loop().call_later(TTL, self._recent.pop, topic, None)
            self._recent[topic] = media, timer

    def forget_photo(self, topic: int | None) -> None:
        previous = self._recent.pop(topic, None)
        if previous:
            previous[1].cancel()

    def photo_source(self, msg: Message) -> PhotoSize | Document | None:
        if media := attachment(msg):
            return media
        topic = msg.message_thread_id if msg.is_topic_message else None
        if msg.reply_to_message and msg.reply_to_message.message_id != topic:
            return attachment(msg.reply_to_message)
        recent = self._recent.get(topic)
        return recent[0] if recent else None

    async def restore_menu(self, bot: Bot) -> None:
        async with self._writes:
            await self.set_menu(bot, self.store.command_menu(self.cfg.owner_id))

    async def set_menu(self, bot: Bot, names: list[str] | None) -> None:
        commands = [BotCommand(name, COMMANDS[name]) for name in names or DEFAULT_MENU if name in COMMANDS]
        await bot.set_my_commands(commands, scope=BotCommandScopeChat(self.cfg.owner_id))

    async def command(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        msg = update.message
        action = msg.text.split()[0][1:].partition("@")[0].lower()
        value = msg.text[msg.entities[0].length:].strip()
        await self.handle(msg, ProfileRequest(action, value), self.photo_source(msg))

    async def show(self, msg: Message) -> None:
        bot = msg.get_bot()
        name, bio, description, photos = await asyncio.gather(
            bot.get_my_name(), bot.get_my_short_description(), bot.get_my_description(),
            bot.get_user_profile_photos(bot.id, limit=1),
        )
        await msg.reply_text(
            f"默认显示名称：{name.name}  (@{bot.username})\n个人简介：{bio.short_description or '未设置'}"
            f"\n欢迎介绍：{description.description or '未设置'}\n头像：{'已设置' if photos.total_count else '未设置'}"
            "\n\n/setname 名称 · /setbio 简介 · /setdescription 欢迎介绍\n简介和介绍可填 - 清空。"
            "\n回复图片发 /setavatar，或 /genavatar 描述。/removeavatar 删除头像。"
            "\n/menu 管理命令菜单，/leave 选择要退出的群。",
            link_preview_options=NO_PREVIEW,
        )

    async def handle(
        self, msg: Message, request: ProfileRequest, media: PhotoSize | Document | None,
        *, raw_photo: bytes | None = None,
    ) -> str:
        if not owner_private(msg, self.cfg.owner_id):
            return ""
        try:
            return await self._prepare(msg, request, media, raw_photo=raw_photo)
        except ValueError as e:
            answer = str(e)
        except TelegramError as e:
            log.warning("profile preview failed (%s)", type(e).__name__)
            answer = "暂时无法从 Telegram 读取或预览资料，请稍后重试。"
        await msg.reply_text(answer)
        return answer

    async def _prepare(
        self, msg: Message, request: ProfileRequest, media: PhotoSize | Document | None,
        *, raw_photo: bytes | None = None,
    ) -> str:
        action, value = request.action, request.value.strip()
        if action == "profile":
            await self.show(msg)
            return "已在私聊显示当前 Telegram 资料。"
        if action == "menu" and not value:
            commands = await msg.get_bot().get_my_commands(scope=BotCommandScopeChat(self.cfg.owner_id))
            current = " ".join(c.command for c in commands) or "空"
            await msg.reply_text(
                f"当前菜单：{current}\n可选命令：{' '.join(COMMANDS)}\n"
                "按顺序列出要显示的命令，例如 /menu chat s profile help\n/menu reset 恢复默认。隐藏后仍可手动输入。"
            )
            return f"当前菜单：{current}"
        if action == "leave":
            chats = self.store.enabled_chats()
            if not chats:
                raise ValueError("没有正在记录的群。")
            buttons = [[InlineKeyboardButton(c.title or str(c.chat_id), callback_data=f"p:group:{c.chat_id}")] for c in chats]
            await msg.reply_text("选择要退出的群，下一步需要确认。", reply_markup=InlineKeyboardMarkup(buttons))
            return "已发送选群按钮，尚未退群。"

        photo = None
        if action in TEXT_FIELDS:
            field, limit = TEXT_FIELDS[action]
            if not value or len(value) > limit or (action == "setname" and "\n" in value):
                raise ValueError(f"请用 /{action} 加上{field}，最多 {limit} 个字符。")
            if action != "setname" and value == "-":
                value = ""
            preview = f"将默认{field}改为\n\n{value}" if value else f"将清空默认{field}。"
        elif action == "setavatar":
            if not media and raw_photo is None:
                raise ValueError("请回复要用的图片发 /setavatar，或发图片时配文「用这张当头像」。")
            if raw_photo is None and media.file_size and media.file_size > MAX_BYTES:
                raise ValueError("请发 10 MB 以内的图片。")
            async with self._images:
                raw = raw_photo if raw_photo is not None else await download_image(
                    msg.get_bot(), media.file_id, file_size=media.file_size,
                )
                photo = await asyncio.to_thread(square_jpeg, raw)
            preview = "将这张图片设为我的 Telegram 头像。"
        elif action == "removeavatar":
            preview = "将删除我当前的 Telegram 头像。"
        elif action == "genavatar":
            value = redact(value)
            if not value or len(value) > 1000:
                raise ValueError("请用 /genavatar 描述头像，最多 1000 个字符。")
            preview = f"用 {self.cfg.image_model} 生成一张头像，可能产生费用。生成后还需确认才能换上。\n\n{value}"
        elif action == "menu":
            names = DEFAULT_MENU if value == "reset" else menu_names(value)
            preview = "将你的私聊命令菜单设为\n" + "  ".join(f"/{name}" for name in names)
        else:
            raise ValueError("不支持这项操作。用 /profile 查看可用操作。")
        await self.preview(msg, ProfileRequest(action, value), preview, photo)
        return preview + "\n已发送预览，等待点击确认，尚未执行。"

    async def preview(self, msg: Message, request: ProfileRequest, text: str, photo: bytes | None = None) -> None:
        token = secrets.token_urlsafe(12)
        label = "确认生成" if request.action == "genavatar" else "确认执行"
        markup = InlineKeyboardMarkup([[
            InlineKeyboardButton(label, callback_data=f"p:apply:{token}"),
            InlineKeyboardButton("取消", callback_data=f"p:cancel:{token}"),
        ]])
        text += "\n\n请在 10 分钟内确认。"
        if photo:
            sent = await msg.reply_photo(photo, filename="avatar.jpg", caption=text, reply_markup=markup)
        else:
            sent = await msg.reply_text(text, reply_markup=markup, link_preview_options=NO_PREVIEW)
        if len(self.pending) >= 16:
            self.pending.pop(next(iter(self.pending)))
        self.pending[token] = Pending(request, sent.message_id, time.monotonic() + TTL, photo)
        asyncio.get_running_loop().call_later(TTL, self.pending.pop, token, None)

    async def callback(self, query: CallbackQuery, data: str) -> None:
        msg = query.message
        owner = self.cfg.owner_id
        if (query.from_user.id != owner or not isinstance(msg, Message)
                or msg.chat.type != ChatType.PRIVATE or msg.chat_id != owner):
            await query.answer()
            return
        action, _, token = data.partition(":")
        if action == "group":
            chat = next((c for c in self.store.enabled_chats() if str(c.chat_id) == token), None)
            if not chat:
                await query.answer("该群已不在记录列表。")
                return
            await query.answer()
            await self.preview(msg, ProfileRequest("leave", token), f"将退出「{chat.title}」({token}) 并停止记录。")
            return
        pending = self.pending.get(token)
        if (action not in {"apply", "cancel"} or not pending or msg.message_id != pending.message_id
                or time.monotonic() >= pending.expires):
            await query.answer("预览已过期或已经处理，请重新发起。", show_alert=True)
            return
        # Consume before the first await: Telegram can deliver concurrent duplicate clicks.
        del self.pending[token]
        cancelled = action == "cancel"
        try:
            await query.answer("已取消" if cancelled else "正在处理…")
            await query.edit_message_reply_markup(None)
        except TelegramError:
            pass
        if cancelled:
            await msg.reply_text("已取消。")
            return
        if pending.request.action == "genavatar":
            await self.generate(msg, pending.request.value)
            return
        try:
            async with self._writes:
                answer = await self.apply(msg.get_bot(), pending)
        except TelegramError as e:
            log.warning("profile change failed (%s)", type(e).__name__)
            answer = "未能确认 Telegram 操作成功，请先检查当前状态再重试。"
        await msg.reply_text(answer)

    async def generate(self, msg: Message, prompt: str) -> None:
        if self._images.locked():
            await msg.reply_text("正在处理另一张图片，请稍后重新发起。")
            return
        try:
            async with self._images:
                raw = await self.llm.generate_avatar(prompt)
                photo = await asyncio.to_thread(square_jpeg, raw)
        except (OpenAIError, RuntimeError, ValueError) as e:
            log.warning("avatar generation failed (%s)", type(e).__name__)
            await msg.reply_text("生成头像失败，请检查图片模型及 API 权限，或回复图片发 /setavatar。")
            return
        try:
            await self.preview(msg, ProfileRequest("setavatar"), "已生成。将这张图片设为我的 Telegram 头像。", photo)
        except TelegramError as e:
            log.warning("generated avatar preview failed (%s)", type(e).__name__)
            await msg.reply_text("图片已生成，但 Telegram 预览发送失败。未更换头像，重新生成可能再次收费。")

    async def apply(self, bot: Bot, pending: Pending) -> str:
        action, value = pending.request.action, pending.request.value
        if action == "setname":
            await bot.set_my_name(value)
        elif action == "setbio":
            await bot.set_my_short_description(value)
        elif action == "setdescription":
            await bot.set_my_description(value)
        elif action == "setavatar" and pending.photo:
            upload = InputFile(pending.photo, filename="avatar.jpg", attach=True)
            await bot.set_my_profile_photo(InputProfilePhotoStatic(upload))
            return "已更换头像。"
        elif action == "removeavatar":
            await bot.remove_my_profile_photo()
            return "已删除头像。"
        elif action == "menu":
            names = None if value == "reset" else menu_names(value)
            await self.set_menu(bot, names)
            self.store.set_command_menu(self.cfg.owner_id, names)
            return "已更新你的私聊命令菜单。"
        elif action == "leave":
            chat_id = int(value)
            if not self.store.is_enabled(chat_id):
                return "该群已不在记录列表，未执行退群。"
            await bot.leave_chat(chat_id)
            self.store.disable_chat(chat_id)
            return "已退出该群并停止记录。"
        else:
            return "无法执行这项操作。"
        return f"已{'更新' if value else '清空'}默认{TEXT_FIELDS[action][0]}。"
