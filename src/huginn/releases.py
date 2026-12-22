"""Stable release announcements and private, evidence-backed fix notifications."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from bisect import bisect_right
from collections.abc import Iterable, Set
from dataclasses import dataclass
from datetime import datetime, timedelta
from html import escape
from operator import attrgetter
from sqlite3 import Row
from urllib.parse import quote

from httpx import HTTPError
from telegram import Bot, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions, Message
from telegram.error import RetryAfter, TelegramError

from .config import Config
from .github import GitHub, GitHubError, _json, _parse_issue
from .notifications import Notifications
from .store import Store

log = logging.getLogger("huginn")
_INTERVAL = 300
_FOLLOW_DELAY = 48 * 3600
_NO_PREVIEW = LinkPreviewOptions(is_disabled=True)
# chat_id = 0 is the private subscription feed, never a Telegram destination.
_SCHEMA = """
CREATE TABLE IF NOT EXISTS release_feeds (
    repo TEXT NOT NULL, chat_id INTEGER NOT NULL, topic INTEGER,
    published INTEGER, release_id INTEGER, tag TEXT,
    PRIMARY KEY (repo, chat_id)
);
CREATE TABLE IF NOT EXISTS release_pending (
    id INTEGER PRIMARY KEY AUTOINCREMENT, repo TEXT NOT NULL, recipient INTEGER NOT NULL,
    tag TEXT NOT NULL, number INTEGER NOT NULL, sha TEXT, attempts INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS release_queue ON release_pending(repo, attempts, id);
CREATE TABLE IF NOT EXISTS release_followups (
    id INTEGER PRIMARY KEY AUTOINCREMENT, repo TEXT NOT NULL, recipient INTEGER NOT NULL,
    number INTEGER NOT NULL, tag TEXT NOT NULL, due INTEGER NOT NULL, message_id INTEGER,
    feedback TEXT, answered_at INTEGER, UNIQUE(repo, recipient, number, tag)
);
CREATE INDEX IF NOT EXISTS release_due ON release_followups(repo, due) WHERE message_id IS NULL;
CREATE TABLE IF NOT EXISTS release_alerts (
    followup INTEGER NOT NULL, admin INTEGER NOT NULL, due INTEGER NOT NULL,
    PRIMARY KEY (followup, admin)
);
CREATE TRIGGER IF NOT EXISTS release_chat_changed AFTER UPDATE OF enabled, chat_id ON chats
WHEN NEW.enabled=0 OR OLD.chat_id<>NEW.chat_id
BEGIN
    DELETE FROM release_feeds WHERE chat_id=OLD.chat_id AND chat_id<0;
    DELETE FROM release_pending WHERE recipient=OLD.chat_id AND recipient<0;
END;
CREATE TRIGGER IF NOT EXISTS release_chat_removed AFTER DELETE ON chats
BEGIN
    DELETE FROM release_feeds WHERE chat_id=OLD.chat_id AND chat_id<0;
    DELETE FROM release_pending WHERE recipient=OLD.chat_id AND recipient<0;
END;
"""


@dataclass(frozen=True)
class _Release:
    published: int
    id: int
    tag: str
    body: str
    beta: bool
    assets: object

    @property
    def key(self) -> tuple[int, int]:
        return self.published, self.id


def _packages(assets: object) -> Iterable[str]:
    if not isinstance(assets, list):
        return
    count = 0
    for asset in assets:
        if not isinstance(asset, dict) or asset.get("state") != "uploaded":
            continue
        name = asset.get("name")
        if isinstance(name, str) and re.fullmatch(r"[\w.+-]{1,56}\.(?:app|hap|apk|zip)", name, re.I):
            yield name
            count += 1
            if count == 3:
                return


async def _page(github: GitHub, *, page: int = 1, stable_only: bool = False) -> tuple[list[_Release], bool]:
    response = await github.client.get(
        f"/repos/{github.repo}/releases", params={"per_page": 100, "page": page}, follow_redirects=False,
    )
    data = _json(response)
    if not isinstance(data, list):
        raise GitHubError("GitHub 返回的版本列表格式错误。")
    releases = []
    for item in data:
        if not isinstance(item, dict) or type(item.get("draft")) is not bool or type(item.get("prerelease")) is not bool:
            raise GitHubError("GitHub 返回的版本状态无效。")
        if item["draft"] or (stable_only and item["prerelease"]):
            continue
        tag, body, rid = item.get("tag_name"), item.get("body"), item.get("id")
        if (not isinstance(tag, str) or not tag or len(tag.encode()) > 512 or tag in (".", "..")
                or not tag.isprintable() or type(rid) is not int or not 0 < rid < 2**63
                or not isinstance(body, (str, type(None)))):
            raise GitHubError("GitHub 返回的版本信息无效。")
        try:
            published = datetime.fromisoformat(item.get("published_at"))
            if published.tzinfo is None:
                raise ValueError
        except (TypeError, ValueError) as exc:
            raise GitHubError("GitHub 返回的发布时间无效。") from exc
        releases.append(_Release(int(published.timestamp()), rid, tag, body or "", item["prerelease"],
                                 None if stable_only else item.get("assets")))
    releases.sort(key=attrgetter("key"))
    # Discovery treats a full window as incomplete even if no pagination header arrived.
    return releases, (stable_only and len(data) >= 100) or "next" in response.links


# Require the reference immediately after a closing keyword. In particular, a trailing
# PR number in a generated changelog ("fix: crash on startup (#123)") is not evidence.
_FIX = re.compile(
    r"(?<![\w/.-])(?:fix(?:es|ed)?|clos(?:e|es|ed)|resolv(?:e|es|ed)|修复了?|解决了?|关闭了?)"
    r"(?:[ \t]+(?:issue\b[ \t]*)?|[：:][ \t]*|(?=#))"
    r"(?:(?P<repo>[\w.-]+/[\w.-]+)?#|https://github\.com/(?P<url>[\w.-]+/[\w.-]+)/issues/)"
    r"(?P<number>[1-9][0-9]{0,18})(?![\w/#-])", re.I,
)
_NEGATED = re.compile(r"(?:\b(?:not|never|no|won't|doesn't|don't|cannot|revert(?:ed)?)\b|未|不|撤销)[ \t:\"']*$", re.I)


def _fixes(repo: str, text: str) -> set[int]:
    numbers = set()
    fenced = False
    for line in text.splitlines():
        line = line.strip()
        if line.startswith(("```", "~~~")):
            fenced = not fenced
        elif not fenced and not line.startswith(">"):
            for match in _FIX.finditer(line):
                target = match["repo"] or match["url"] or repo
                if target.lower() == repo.lower() and not _NEGATED.search(line[:match.start()]):
                    numbers.add(int(match["number"]))
    return numbers


async def _evidence(github: GitHub, previous: str, release: _Release, numbers: Set[int]) -> dict[int, str | None]:
    sources: dict[int, str | None] = dict.fromkeys(numbers & _fixes(github.repo, release.body))
    if not previous or len(sources) == len(numbers):
        return sources
    pair = f"{quote(previous, safe='')}...{quote(release.tag, safe='')}"
    # Without pagination GitHub returns at most 250 commits. Never follow links from release notes.
    response = await github.client.get(f"/repos/{github.repo}/compare/{pair}", follow_redirects=False)
    if response.status_code in (404, 409, 422):  # Deleted tag / no common history.
        return sources
    data = _json(response)
    if not isinstance(data, dict) or not isinstance(data.get("commits"), list):
        raise GitHubError("GitHub 返回的提交列表格式错误。")
    for item in data["commits"]:
        if not isinstance(item, dict) or not isinstance(item.get("commit"), dict):
            raise GitHubError("GitHub 返回的提交信息无效。")
        sha, message = item.get("sha"), item["commit"].get("message")
        if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha) or not isinstance(message, str):
            raise GitHubError("GitHub 返回的提交信息无效。")
        if message.lower().startswith("revert "):
            continue
        for number in numbers & _fixes(github.repo, message):
            sources.setdefault(number, sha)
    return sources


async def _closed(github: GitHub, number: int) -> bool:
    response = await github.client.get(f"/repos/{github.repo}/issues/{number}", follow_redirects=False)
    if response.is_redirect or response.status_code in (404, 410):
        return False
    data = _json(response)
    if isinstance(data, dict) and ("pull_request" in data or data.get("state_reason") not in (None, "completed")):
        return False
    return _parse_issue(data, github.repo, number).state == "closed"


class Releases:
    def __init__(self, cfg: Config, store: Store, notifications: Notifications):
        self.cfg = cfg
        self.repo = cfg.github_repo
        self.db = store.db
        self.notifications = notifications
        self._resume = 0.0
        self._github_resume = 0.0
        self.db.executescript(_SCHEMA)

    async def download(self, msg: Message, github: GitHub | None, arg: str) -> None:
        arg = arg.strip().lower()
        if arg not in ("", "stable", "beta"):
            await msg.reply_text("用法：/download [stable|beta]，不填则同时查看正式版和测试版。")
            return
        if not github or github.repo != self.repo or not re.fullmatch(r"[\w-]+/[\w-][\w.-]*", self.repo, re.ASCII):
            await msg.reply_text("请先配置 GitHub 仓库和 GITHUB_TOKEN。")
            return
        if time.monotonic() < self._github_resume:
            await msg.reply_text("GitHub 请求已限流，请稍后重试。")
            return
        channels = (False, True) if not arg else (arg == "beta",)
        latest: dict[bool, _Release] = {}
        try:
            page = 1
            while True:
                releases, more = await _page(github, page=page)
                for release in reversed(releases):
                    if release.beta in channels:
                        latest.setdefault(release.beta, release)
                if not more or len(latest) == len(channels) or page == 5:
                    break
                page += 1
        except (GitHubError, HTTPError) as exc:
            if isinstance(exc, GitHubError) and exc.retry_after is not None:
                self._github_resume = time.monotonic() + exc.retry_after
            await msg.reply_text("暂时无法获取 GitHub 版本信息，请稍后重试。")
            return
        base = f"https://github.com/{self.repo}/releases"
        lines, buttons = [], []
        for beta in channels:
            label = "测试版" if beta else "正式版"
            if beta not in latest:
                lines.append(f"最近 500 条发布记录中未找到{label}。" if more else f"暂无{label}。")
                continue
            release = latest[beta]
            tag = quote(release.tag, safe="")
            lines.append(f'{label} <code>{escape(release.tag)}</code> · <a href="{base}/tag/{tag}">版本说明与下载</a>')
            for name in _packages(release.assets):
                url = f"{base}/download/{tag}/{quote(name, safe='')}"
                buttons.append([InlineKeyboardButton(f"{label} · {name}", url=url)])
        await msg.reply_text("\n\n".join(lines), parse_mode="HTML", link_preview_options=_NO_PREVIEW,
                             reply_markup=InlineKeyboardMarkup(buttons) if buttons else None)

    def set_group(self, chat_id: int, topic: int | None, enabled: bool) -> None:
        if chat_id >= 0 or (topic is not None and topic <= 0):
            raise ValueError("群组或话题编号无效。")
        with self.db:
            self.db.execute("BEGIN")
            if enabled:
                changed = self.db.execute(
                    "INSERT INTO release_feeds(repo, chat_id, topic) "
                    "SELECT ?, chat_id, ? FROM chats WHERE chat_id=? AND enabled=1 "
                    "ON CONFLICT(repo, chat_id) DO UPDATE SET topic=excluded.topic, published=NULL, release_id=NULL, tag=NULL "
                    "WHERE topic IS NOT excluded.topic", (self.repo, topic, chat_id),
                ).rowcount
                if not changed:
                    return
            else:
                self.db.execute("DELETE FROM release_feeds WHERE repo=? AND chat_id=?", (self.repo, chat_id))
            self.db.execute("DELETE FROM release_pending WHERE repo=? AND recipient=?", (self.repo, chat_id))

    def _groups(self) -> list[Row]:
        return self.db.execute(
            "SELECT f.* FROM release_feeds f JOIN chats USING(chat_id) "
            "WHERE repo=? AND chat_id<0 AND enabled=1 ORDER BY chat_id", (self.repo,),
        ).fetchall()

    def groups_text(self) -> str:
        lines = [f"{row['chat_id']}" + (f" · 话题 {row['topic']}" if row['topic'] else "") for row in self._groups()]
        return "版本推送已开启：\n" + "\n".join(lines) if lines else "暂无开启版本推送的群组。"

    def _record(
        self, chat_id: int, release: _Release | None, deliveries: Iterable[tuple[int, int, str | None]] = (),
    ) -> None:
        # Atomically checkpoint discovery with its outbox; every recipient is acknowledged separately.
        with self.db:
            self.db.execute("BEGIN")
            self.db.execute(
                "UPDATE release_feeds SET published=?, release_id=?, tag=? WHERE repo=? AND chat_id=?",
                (*release.key, release.tag, self.repo, chat_id) if release else (0, 0, '', self.repo, chat_id),
            )
            if release:
                self.db.executemany(
                    "INSERT INTO release_pending(repo, recipient, tag, number, sha) VALUES (?, ?, ?, ?, ?)",
                    ((self.repo, user, release.tag, number, sha) for user, number, sha in deliveries),
                )

    async def _discover(self, github: GitHub) -> None:
        targets = self.notifications._targets()
        if not targets:
            self.db.execute("DELETE FROM release_feeds WHERE repo=? AND chat_id=0", (self.repo,))
            self.db.execute("DELETE FROM release_pending WHERE repo=? AND recipient>0", (self.repo,))
            if not self._groups():
                return
        releases, more = await _page(github, stable_only=True)
        complete = not more
        if not releases and not complete:
            return  # A page of only drafts and prereleases is not an empty baseline.
        if targets:
            self.db.execute("INSERT OR IGNORE INTO release_feeds(repo, chat_id) VALUES (?, 0)", (self.repo,))
        # Take a fresh snapshot after the HTTP request: commands can change the destination in flight.
        feeds = self._groups()
        if targets:
            feeds.append(self.db.execute("SELECT * FROM release_feeds WHERE repo=? AND chat_id=0", (self.repo,)).fetchone())
        for feed in feeds:
            chat_id = feed["chat_id"]
            if feed["published"] is None:
                self._record(chat_id, releases[-1] if releases else None)
                continue
            cursor = feed["published"], feed["release_id"]
            start = bisect_right(releases, cursor, key=attrgetter("key"))
            # Do not attribute commits spanning a gap outside the API window to the first visible tag.
            previous = feed["tag"] if complete or (start and releases[start - 1].key == cursor) else ""
            for release in releases[start:start + 5]:
                if chat_id:
                    self._record(chat_id, release, [(chat_id, 0, None)])
                else:
                    evidence = await _evidence(github, previous, release, targets.keys())
                    self._record(0, release, (
                        (user, number, sha) for number, sha in evidence.items() for user in targets[number]
                    ))
                previous = release.tag

    async def _deliver(self, bot: Bot, github: GitHub) -> None:
        rows = self.db.execute(
            "SELECT * FROM release_pending WHERE repo=? ORDER BY attempts, id LIMIT 40", (self.repo,),
        ).fetchall()
        closed = {}
        for row in rows:
            user, number, tag = row["recipient"], row["number"], row["tag"]
            base = f"https://github.com/{self.repo}"
            download = f"版本说明与下载：{base}/releases/tag/{quote(tag, safe='')}"
            try:
                if number:
                    if number not in closed and self.notifications.subscribed(user, number):
                        closed[number] = await _closed(github, number)
                    if closed.get(number) and self.notifications.subscribed(user, number):
                        source = f"\n修复提交：{base}/commit/{row['sha']}" if row["sha"] else ""
                        text = f"你关注的 Issue #{number} 已在 {tag} 标记为修复。\n{base}/issues/{number}{source}\n{download}"
                        await bot.send_message(chat_id=user, text=text, link_preview_options=_NO_PREVIEW)
                        # Start the clock at successful delivery, not at publication or discovery.
                        with self.db:
                            self.db.execute("BEGIN")
                            self.db.execute(
                                "INSERT OR IGNORE INTO release_followups(repo, recipient, number, tag, due) "
                                "VALUES (?, ?, ?, ?, ?)", (self.repo, user, number, tag, int(time.time()) + _FOLLOW_DELAY),
                            )
                            self.db.execute("DELETE FROM release_pending WHERE id=?", (row["id"],))
                        continue
                else:
                    # Both the opt-in and pending delivery must still exist after preceding awaits.
                    group = self.db.execute(
                        "SELECT topic FROM release_feeds f JOIN chats USING(chat_id) "
                        "JOIN release_pending p ON p.repo=f.repo AND p.recipient=f.chat_id WHERE p.id=? AND enabled=1",
                        (row["id"],),
                    ).fetchone()
                    if group:
                        await bot.send_message(
                            chat_id=user, message_thread_id=group["topic"], link_preview_options=_NO_PREVIEW,
                            text=f"{self.repo} 发布正式版 {tag}\n{download}",
                        )
            except RetryAfter:
                raise
            except (TelegramError, GitHubError, HTTPError) as exc:
                if isinstance(exc, GitHubError) and exc.retry_after is not None:
                    raise
                log.warning("版本通知失败：%s", type(exc).__name__)
                self.db.execute("UPDATE release_pending SET attempts=attempts+1 WHERE id=?", (row["id"],))
                continue
            self.db.execute("DELETE FROM release_pending WHERE id=?", (row["id"],))

    async def _followups(self, bot: Bot) -> None:
        rows = self.db.execute(
            "SELECT * FROM release_followups WHERE repo=? AND message_id IS NULL AND due<=? ORDER BY due, id LIMIT 40",
            (self.repo, int(time.time())),
        ).fetchall()
        for row in rows:
            key, user, number = row["id"], row["recipient"], row["number"]
            if not self.notifications.subscribed(user, number):
                self.db.execute("DELETE FROM release_followups WHERE id=?", (key,))
                continue
            keyboard = InlineKeyboardMarkup([[
                InlineKeyboardButton("已解决", callback_data=f"follow:yes:{key}"),
                InlineKeyboardButton("仍未解决", callback_data=f"follow:no:{key}"),
            ]])
            try:
                sent = await bot.send_message(
                    chat_id=user, reply_markup=keyboard, link_preview_options=_NO_PREVIEW, parse_mode="HTML",
                    text=f"版本回访 · Issue #{number}\n更新到 <code>{escape(row['tag'])}</code> 后，问题解决了吗？\n"
                         f"https://github.com/{self.repo}/issues/{number}\n"
                         "选择「仍未解决」会私聊通知管理员。不会自动在 GitHub 发言或更改状态。",
                )
            except RetryAfter:
                raise
            except TelegramError as exc:
                log.warning("版本回访发送失败：%s", type(exc).__name__)
                self.db.execute("UPDATE release_followups SET due=? WHERE id=?", (int(time.time()) + _INTERVAL, key))
                continue
            self.db.execute("UPDATE release_followups SET message_id=? WHERE id=?", (sent.message_id, key))

    async def callback(self, query: CallbackQuery, rest: str) -> None:
        match = re.fullmatch(r"(yes|no):([1-9][0-9]{0,18})", rest)
        user, msg = query.from_user.id, query.message
        if not match or not msg or msg.chat_id != user:
            await query.answer("无法操作。", show_alert=True)
            return
        row = self.db.execute(
            "SELECT * FROM release_followups WHERE id=? AND repo=? AND recipient=? AND message_id=? AND feedback IS NULL",
            (match[2], self.repo, user, msg.message_id),
        ).fetchone()
        if not row or not self.notifications.subscribed(user, row["number"]):
            await query.answer("回访已失效或已提交。", show_alert=True)
            return
        # No awaits until the answer and every private admin notification are durable.
        now, key, number = int(time.time()), row["id"], row["number"]
        solved = match[1] == "yes"
        with self.db:
            self.db.execute("BEGIN")
            self.db.execute("UPDATE release_followups SET feedback=?, answered_at=? WHERE id=?", (match[1], now, key))
            if not solved:
                self.db.executemany(
                    "INSERT INTO release_alerts(followup, admin, due) VALUES (?, ?, ?)",
                    ((key, admin, now) for admin in self.cfg.admin_ids),
                )
        await query.answer("已记录，谢谢反馈！")
        text = f"Issue #{number} · <code>{escape(row['tag'])}</code>：{'已解决' if solved else '仍未解决'}。谢谢反馈！"
        if not solved:
            text += (f"\n将私聊通知管理员。可发送 /comment {number} 版本、设备和复现步骤 补充说明。"
                     f"\n提交人或管理员也可发送 /reopen {number} 申请重新打开。"
                     "\n只有确认预览后才会提交到 GitHub。")
        await query.edit_message_text(text, link_preview_options=_NO_PREVIEW, parse_mode="HTML")

    async def _alerts(self, bot: Bot) -> None:
        rows = self.db.execute(
            "SELECT f.*, a.admin FROM release_alerts a JOIN release_followups f ON f.id=a.followup "
            "WHERE f.repo=? AND a.due<=? ORDER BY a.due, a.followup LIMIT 40", (self.repo, int(time.time())),
        ).fetchall()
        for row in rows:
            key, admin, number = row["id"], row["admin"], row["number"]
            if admin in self.cfg.admin_ids and self.notifications.subscribed(row["recipient"], number):
                try:
                    await bot.send_message(
                        chat_id=admin, link_preview_options=_NO_PREVIEW, parse_mode="HTML",
                        text=f"版本回访：有订阅者反馈 <code>{escape(row['tag'])}</code> 仍未解决 Issue #{number}。\n"
                             f"https://github.com/{self.repo}/issues/{number}\n可用 /detail {number} 查看讨论。",
                    )
                except RetryAfter:
                    raise
                except TelegramError as exc:
                    log.warning("版本回访提醒失败：%s", type(exc).__name__)
                    self.db.execute("UPDATE release_alerts SET due=? WHERE followup=? AND admin=?",
                                    (int(time.time()) + _INTERVAL, key, admin))
                    continue
            self.db.execute("DELETE FROM release_alerts WHERE followup=? AND admin=?", (key, admin))

    async def poll(self, bot: Bot, github: GitHub) -> None:
        if time.monotonic() < self._resume or github.repo != self.repo:
            return
        try:
            await self._alerts(bot)
            await self._followups(bot)
            if time.monotonic() < self._github_resume:
                return
            try:
                await self._discover(github)
            except (GitHubError, HTTPError) as exc:
                if isinstance(exc, GitHubError) and exc.retry_after is not None:
                    raise
                log.warning("版本获取失败：%s", type(exc).__name__)
            await self._deliver(bot, github)
        except GitHubError as exc:
            if exc.retry_after is None:
                raise
            self._github_resume = time.monotonic() + exc.retry_after
        except RetryAfter as exc:
            delay = exc.retry_after
            self._resume = time.monotonic() + (delay.total_seconds() if isinstance(delay, timedelta) else delay)

    async def run(self, bot: Bot, github: GitHub) -> None:
        while True:
            try:
                await self.poll(bot, github)
            except Exception:
                log.exception("版本推送轮询失败")
            await asyncio.sleep(max(_INTERVAL, self._resume - time.monotonic()))
