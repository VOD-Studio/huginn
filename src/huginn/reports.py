"""Private admin reports, grounded in GitHub issue search and commit history."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from datetime import UTC, date, datetime, timedelta
from urllib.parse import quote

from httpx import HTTPError
from telegram import Bot, LinkPreviewOptions, Message
from telegram.constants import ChatType
from telegram.error import RetryAfter, TelegramError

from .config import Config
from .github import GitHub, GitHubError, _json, _parse_issue
from .redact import redact
from .releases import _page
from .store import Store

log = logging.getLogger("huginn")
_NO_PREVIEW = LinkPreviewOptions(is_disabled=True)
_DAY = timedelta(days=1)
_SECOND = timedelta(seconds=1)
_USAGE = "用法：/changelog 或 /changelog 旧标签 新标签（例如 v1.0..v1.1）"
_CATEGORIES = {
    "新增功能": r"feat(?:ure)?\b|add\b|新增|添加|支持",
    "问题修复": r"(?:bug)?fix(?:es|ed)?\b|hotfix\b|修复|解决|纠正",
    "性能与体验": r"perf\b|improve\b|优化|改进|提升",
    "文档更新": r"docs?\b|文档",
    "工程维护": r"(?:build|ci|chore|test|refactor|deps|style)\b|重构|测试|构建|依赖",
}


class _InputError(ValueError):
    pass


def _stamp(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _subject(text: str) -> str:
    title = redact(text.partition("\n")[0]).strip() or "（无标题）"
    title = "".join(c if c.isprintable() else " " for c in title)
    return title if len(title) <= 100 else title[:99] + "…"


async def _issues(gh: GitHub, query: str, limit: int) -> tuple[int, list[str]]:
    data = _json(await gh.client.get("/search/issues", params={
        "q": f"repo:{gh.repo} is:issue {query}", "sort": "updated", "order": "desc", "per_page": limit,
    }, follow_redirects=False))
    if (not isinstance(data, dict) or type(data.get("total_count")) is not int
            or not isinstance(data.get("items"), list) or data.get("incomplete_results")
            or not 0 <= len(data["items"]) <= min(limit, data["total_count"])):
        raise GitHubError("Issue 搜索结果不完整。")
    lines = []
    for item in data["items"]:
        issue = _parse_issue(item, gh.repo)
        lines.append(f"• #{issue.number} {_subject(issue.title)} https://github.com/{gh.repo}/issues/{issue.number}")
    return data["total_count"], lines


def _commit(item: dict, repo: str) -> tuple[str, str]:
    if not isinstance(item, dict) or not isinstance(item.get("commit"), dict):
        raise GitHubError("提交格式无效。")
    sha, message = item.get("sha"), item["commit"].get("message")
    if not isinstance(sha, str) or not re.fullmatch("[0-9a-f]{40}", sha) or not isinstance(message, str):
        raise GitHubError("提交信息无效。")
    title = _subject(message)
    category = next((name for name, pattern in _CATEGORIES.items() if re.match(pattern, title, re.I)), "其他变更")
    return category, f"• {title} https://github.com/{repo}/commit/{sha}"


def _section(title: str, total: int, lines: list[str]) -> list[str]:
    note = f"（展示 {len(lines)} 条）" if total > len(lines) else ""
    return [f"\n{title}：{total}{note}", *lines]


async def _daily(gh: GitHub, start: datetime, end: datetime) -> str:
    # Both GitHub filters are inclusive at second precision; use disjoint calendar days.
    since, until = _stamp(start), _stamp(end.astimezone(UTC) - _SECOND)
    period = f"{since}..{until}"
    lines = [f"GitHub 日报 · {gh.repo}", f"{start:%Y-%m-%d %H:%M:%S} 至 {end:%Y-%m-%d %H:%M:%S}（{end.tzinfo}，不含结束时刻）"]
    for title, query in (("新建 Issue", f"created:{period}"), ("关闭 Issue", f"is:closed closed:{period}"),
                         ("当前待处理 Issue", "is:open")):
        lines.extend(_section(title, *await _issues(gh, query, 3)))
    response = await gh.client.get(f"/repos/{gh.repo}/commits", params={
        "since": since, "until": until, "per_page": 100,
    }, follow_redirects=False)
    commits = [] if response.status_code == 409 else _json(response)  # Empty repository.
    if not isinstance(commits, list) or len(commits) > 100:
        raise GitHubError("提交列表无效。")
    count = f"至少 {len(commits)}" if "next" in response.links else str(len(commits))
    note = "（展示最近 5 条）" if len(commits) > 5 else ""
    lines.append(f"\n默认分支提交：{count}{note}")
    lines.extend(_commit(item, gh.repo)[1] for item in commits[:5])
    return "\n".join(lines)


async def _tag_date(gh: GitHub, tag: str) -> datetime:
    path = f"/repos/{gh.repo}"
    escaped = quote(tag, safe="")
    response = await gh.client.get(f"{path}/releases/tags/{escaped}", follow_redirects=False)
    if response.status_code == 404:
        data = _json(await gh.client.get(f"{path}/commits/refs%2Ftags%2F{escaped}", follow_redirects=False))
        try:
            value = data["commit"]["committer"]["date"]
        except (KeyError, TypeError) as exc:
            raise GitHubError("标签提交时间无效。") from exc
    else:
        data = _json(response)
        if not isinstance(data, dict) or data.get("tag_name") != tag or data.get("draft") is not False:
            raise GitHubError("发布标签无效。")
        value = data.get("published_at")
    try:
        dt = datetime.fromisoformat(value)
        if dt.tzinfo is None:
            raise ValueError
        return dt.astimezone(UTC)
    except (TypeError, ValueError) as exc:
        raise GitHubError("标签时间无效。") from exc


def _valid_tag(tag: str) -> bool:
    return (bool(re.fullmatch(r"[\w-][\w.+/-]{0,127}", tag)) and ".." not in tag and "//" not in tag
            and "/." not in tag and not tag.endswith((".", "/")) and redact(tag) == tag)


async def _changelog(gh: GitHub, arg: str) -> str:
    if arg:
        tags = re.split(r"\s*\.{2,3}\s*|\s+", arg)
        if len(tags) != 2 or tags[0] == tags[1] or not all(map(_valid_tag, tags)):
            raise _InputError(_USAGE)
        old, new = tags
        start, end = await _tag_date(gh, old), await _tag_date(gh, new)
    else:
        stable, _ = await _page(gh, stable_only=True)
        if len(stable) < 2:
            raise _InputError("最近 100 条发布中不足两个正式版。" + _USAGE)
        base, head = stable[-2:]
        old, new = base.tag, head.tag
        if not _valid_tag(old) or not _valid_tag(new):
            raise _InputError("正式版标签格式不支持。" + _USAGE)
        start, end = datetime.fromtimestamp(base.published, UTC), datetime.fromtimestamp(head.published, UTC)
    if end <= start:
        raise _InputError("结束标签的时间须晚于起始标签。" + _USAGE)
    pair = f"{quote(old, safe='')}...{quote(new, safe='')}"
    data = _json(await gh.client.get(f"/repos/{gh.repo}/compare/{pair}", params={"per_page": 50}, follow_redirects=False))
    if (not isinstance(data, dict) or not isinstance(data.get("commits"), list)
            or type(data.get("total_commits")) is not int or not len(data["commits"]) <= min(data["total_commits"], 50)):
        raise GitHubError("版本对比无效。")
    groups = {}
    for item in data["commits"]:
        category, line = _commit(item, gh.repo)
        groups.setdefault(category, []).append(line)
    total = data["total_commits"]
    lines = [f"更新日志 · {gh.repo} · {old} → {new}", f"https://github.com/{gh.repo}/compare/{pair}",
             f"按提交标题归类，共 {total} 条提交" + (f"（展示 {len(data['commits'])} 条）" if total > len(data['commits']) else "")]
    for name in (*_CATEGORIES, "其他变更"):
        if name in groups:
            lines.extend([f"\n{name}", *groups[name]])
    period = f"{_stamp(start + _SECOND)}..{_stamp(end)}"
    lines.extend(_section("同期关闭的 Issue（不代表均在此版本修复）", *await _issues(gh, f"is:closed closed:{period}", 20)))
    lines.append(f"统计区间：{period}（按发布时间，无发布则按标签提交时间）")
    return "\n".join(lines)


class Reports:
    def __init__(self, cfg: Config, store: Store):
        self.cfg = cfg
        self.db = store.db
        self.db.execute("""CREATE TABLE IF NOT EXISTS daily_reports (
            repo TEXT NOT NULL, user_id INTEGER NOT NULL, next_day TEXT NOT NULL,
            PRIMARY KEY (repo, user_id))""")
        self._resume = 0.0

    def _due(self) -> date:
        now = datetime.now(self.cfg.tz)
        return now.date() - _DAY if now.hour >= 9 else now.date() - 2 * _DAY

    def _cursor(self, uid: int) -> str | None:
        row = self.db.execute("SELECT next_day FROM daily_reports WHERE repo=? AND user_id=?",
                              (self.cfg.github_repo, uid)).fetchone()
        return row[0] if row else None

    async def command(self, msg: Message, github: GitHub | None, command: str, arg: str, user_id: int) -> None:
        from .app import split_text

        if msg.chat.type != ChatType.PRIVATE or msg.chat_id != user_id or user_id not in self.cfg.admin_ids:
            await msg.reply_text("仅管理员可在私聊使用。")
            return
        arg = arg.strip()
        if command == "daily" and arg.lower() in ("on", "off", "status"):
            key = (self.cfg.github_repo, user_id)
            if arg.lower() == "off":
                self.db.execute("DELETE FROM daily_reports WHERE repo=? AND user_id=?", key)
            elif arg.lower() == "on" and github:
                self.db.execute("INSERT OR IGNORE INTO daily_reports VALUES (?,?,?)", (*key, (self._due() + _DAY).isoformat()))
            cursor = self._cursor(user_id)
            status = f"已开启，每天 09:00（{self.cfg.tz}）推送前一天的日报，下期统计 {cursor}" if cursor else "已关闭"
            await msg.reply_text(f"GitHub 日报：{status}。" + ("" if github else "尚未配置 GitHub，无法推送。"))
            return
        if not github:
            await msg.reply_text("尚未配置 GitHub。")
            return
        try:
            if command == "daily":
                if arg:
                    raise _InputError("用法：/daily 查看最近 24 小时，/daily on、off 或 status 管理推送。")
                end = datetime.now(UTC).replace(microsecond=0)
                text = await _daily(github, (end - _DAY).astimezone(self.cfg.tz), end.astimezone(self.cfg.tz))
            else:
                text = await _changelog(github, arg)
        except _InputError as exc:
            text = str(exc)
        except (GitHubError, HTTPError) as exc:
            log.warning("GitHub 报告生成失败：%s", type(exc).__name__)
            text = "无法生成报告，请检查仓库权限和标签，稍后再试。"
        for part in split_text(text, 2000):
            await msg.reply_text(part, link_preview_options=_NO_PREVIEW)

    async def poll(self, bot: Bot, github: GitHub) -> None:
        from .app import split_text

        if time.monotonic() < self._resume:
            return
        repo = self.cfg.github_repo
        rows = self.db.execute("SELECT user_id, next_day FROM daily_reports WHERE repo=? AND next_day<=? ORDER BY next_day",
                               (repo, self._due().isoformat())).fetchall()
        previous = None
        parts: list[str] = []
        for uid, day in rows:
            if uid not in self.cfg.admin_ids:
                continue
            if previous != day:
                start = datetime.fromisoformat(day).replace(tzinfo=self.cfg.tz)
                try:
                    parts = split_text(await _daily(github, start, start + _DAY), 2000)
                except (GitHubError, HTTPError) as exc:
                    if isinstance(exc, GitHubError) and exc.retry_after:
                        self._resume = time.monotonic() + exc.retry_after
                    log.warning("日报获取失败：%s", type(exc).__name__)
                    return
                previous = day
            try:
                for part in parts:
                    if self._cursor(uid) != day:
                        break  # Unsubscribed during a network call.
                    await bot.send_message(chat_id=uid, text=part, link_preview_options=_NO_PREVIEW)
                else:
                    self.db.execute("UPDATE daily_reports SET next_day=? WHERE repo=? AND user_id=? AND next_day=?",
                                    ((date.fromisoformat(day) + _DAY).isoformat(), repo, uid, day))
            except RetryAfter as exc:
                delay = exc.retry_after
                self._resume = time.monotonic() + (delay.total_seconds() if isinstance(delay, timedelta) else delay)
                return
            except TelegramError as exc:
                log.warning("日报私聊失败：%s", type(exc).__name__)

    async def run(self, bot: Bot, github: GitHub) -> None:
        while True:
            try:
                await self.poll(bot, github)
            except Exception as exc:
                log.warning("日报轮询失败：%s", type(exc).__name__)
            await asyncio.sleep(max(300, self._resume - time.monotonic()))
