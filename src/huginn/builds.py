"""Private GitHub Actions notifications and authenticated artifact links."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Set
from dataclasses import dataclass
from datetime import timedelta

from httpx import HTTPError
from telegram import Bot, LinkPreviewOptions, Message
from telegram.error import RetryAfter, TelegramError

from .buildlogs import analyze_build
from .config import Config
from .github import GitHub, GitHubError, _json
from .llm import Summarizer
from .redact import redact
from .store import Store
from .usage import UsageLimit

log = logging.getLogger("huginn")
_INTERVAL = 300
_NO_PREVIEW = LinkPreviewOptions(is_disabled=True)
_RESULTS = {"success": "成功", "failure": "失败", "timed_out": "超时", "cancelled": "取消",
            "neutral": "中立", "skipped": "跳过", "action_required": "需要操作", "stale": "过时"}
_SCHEMA = """
CREATE TABLE IF NOT EXISTS build_feeds (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    repo TEXT NOT NULL, user INTEGER NOT NULL, kind TEXT NOT NULL,
    ready INTEGER NOT NULL DEFAULT 0,
    UNIQUE(repo, user, kind)
);
CREATE TABLE IF NOT EXISTS build_seen (
    repo TEXT NOT NULL, run INTEGER NOT NULL, attempt INTEGER NOT NULL,
    PRIMARY KEY(repo, run)
);
CREATE TABLE IF NOT EXISTS build_events (
    id INTEGER PRIMARY KEY,
    repo TEXT NOT NULL, run INTEGER NOT NULL, attempt INTEGER NOT NULL,
    task TEXT NOT NULL, started TEXT NOT NULL, text TEXT NOT NULL,
    queued INTEGER NOT NULL,
    due INTEGER NOT NULL DEFAULT 0, errors INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS build_pending (
    event INTEGER NOT NULL REFERENCES build_events(id) ON DELETE CASCADE,
    feed INTEGER NOT NULL REFERENCES build_feeds(id) ON DELETE CASCADE,
    due INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(event, feed)
);
"""


def _id(value: object) -> bool:
    return type(value) is int and 0 < value < 2**63


def _name(value: object) -> str:
    # Titles are not trusted links, even on the configured repository.
    if not isinstance(value, str) or "://" in value:
        return ""
    return re.sub(r"[^\w +()#-]", " ", redact(value[:512]))[:64].strip()


@dataclass(frozen=True)
class _Run:
    id: int
    attempt: int
    result: str
    title: str
    trusted: bool
    started: str


async def _list(github: GitHub, path: str, key: str, **params: str) -> list:
    response = await github.client.get(f"/repos/{github.repo}/actions/{path}", follow_redirects=False,
                                       params={"per_page": 100, **params})
    data = _json(response)
    if not isinstance(data, dict) or not isinstance(data.get(key), list):
        raise GitHubError("GitHub Actions 列表格式错误。")
    return data[key][:100]


async def _runs(github: GitHub) -> list[_Run]:
    runs = []
    for item in await _list(github, "runs", "workflow_runs", status="completed"):
        if not isinstance(item, dict) or item.get("status") != "completed":
            continue
        number, attempt, result = item.get("id"), item.get("run_attempt"), item.get("conclusion")
        if not _id(number) or not _id(attempt) or not isinstance(result, str) or result not in _RESULTS:
            continue
        head = item.get("head_repository")
        trusted = (result == "success" and item.get("event") in ("push", "workflow_dispatch", "schedule")
                   and isinstance(head, dict) and str(head.get("full_name")).lower() == github.repo.lower())
        name = _name(item.get("name")) or "Actions"
        branch = _name(item.get("head_branch"))
        title = f"{name} · {branch + ' · ' if branch else ''}{_RESULTS[result]} #{number}（第 {attempt} 次）"
        started = item.get("run_started_at")
        runs.append(_Run(number, attempt, result, title, trusted, started if isinstance(started, str) else ""))
    return runs


async def _links(github: GitHub, run: int, attempt: int, started: str) -> str:
    links = []
    for item in await _list(github, f"runs/{run}/artifacts", "artifacts"):
        if not isinstance(item, dict) or not _id(item.get("id")) or item.get("expired") is not False:
            continue
        source = item.get("workflow_run")
        if source is not None and (not isinstance(source, dict) or source.get("id") != run):
            continue
        # The run endpoint can also return artifacts from earlier, failed attempts.
        created = item.get("created_at")
        if attempt > 1 and (not started or not isinstance(created, str) or created < started):
            continue
        name = _name(item.get("name")) or "构建产物"
        links.append(f"{name}\nhttps://github.com/{github.repo}/actions/runs/{run}/artifacts/{item['id']}")
        if len(links) == 8:
            break
    if not links:
        return ""
    return "测试构建，非正式版。下载需登录 GitHub 并有仓库读取权限；链接会过期。\n" + "\n".join(links)


class Builds:
    def __init__(self, cfg: Config, store: Store, users: Set[int]):
        self.repo = cfg.github_repo
        self.admins = cfg.admin_ids
        self.users = users
        self.db = store.db
        self.db.executescript(_SCHEMA)
        self._resume = 0.0

    def _allowed(self, user: int, kind: str) -> bool:
        return user in self.admins or (kind == "artifacts" and user in self.users)

    def _configured(self, github: GitHub | None) -> bool:
        return bool(github and github.repo == self.repo and re.fullmatch(r"[\w-]+/[\w-][\w.-]*", self.repo, re.ASCII))

    def _backoff(self, exc: Exception) -> None:
        if isinstance(exc, GitHubError) and exc.retry_after is not None:
            self._resume = time.monotonic() + exc.retry_after
        log.warning("Actions 请求失败：%s", type(exc).__name__)

    async def command(self, msg: Message, github: GitHub | None, llm: Summarizer, user_id: int,
                      command: str, arg: str) -> None:
        if msg.chat_id != user_id or not self._allowed(user_id, command):
            return
        arg = arg.strip().lower()
        key = self.repo, user_id, command
        label = "测试包推送" if command == "artifacts" else "构建通知（失败时自动将脱敏日志片段发给 AI 分析）"
        if command == "buildlog":
            if not re.fullmatch(r"[1-9][0-9]{0,18}", arg) or not _id(int(arg)):
                await msg.reply_text("用法：/buildlog RUN_ID（可从 /builds 查看运行编号）")
                return
        elif arg in ("off", "status"):
            if arg == "off":
                self.db.execute("DELETE FROM build_feeds WHERE repo=? AND user=? AND kind=?", key)
            enabled = self.db.execute("SELECT 1 FROM build_feeds WHERE repo=? AND user=? AND kind=?", key).fetchone()
            await msg.reply_text(f"{label}：{'已开启' if enabled else '已关闭'}。")
            return
        elif arg not in ("", "on"):
            await msg.reply_text(f"用法：/{command} [on|off|status]，不填查看最近记录。")
            return
        if not github or not self._configured(github):
            await msg.reply_text("请先配置 GitHub 仓库和具备 Actions 读取权限的 GITHUB_TOKEN。")
            return
        if arg == "on":
            self.db.execute("INSERT OR IGNORE INTO build_feeds(repo,user,kind) VALUES (?,?,?)", key)
            await msg.reply_text(f"{label}已开启。首次轮询仅记录当前进度，不补发历史消息。")
            return
        if time.monotonic() < self._resume:
            await msg.reply_text("GitHub 请求已限流，请稍后重试。")
            return
        try:
            if command == "buildlog":
                text = await analyze_build(github, llm, int(arg))
            elif command == "builds":
                runs = await _runs(github)
                text = "\n\n".join(self._summary(run) for run in runs[:6]) or "暂无已完成的构建。"
            else:
                runs = [run for run in await _runs(github) if run.trusted]
                text = "最近的可信成功构建中没有可下载的测试包。"
                for run in runs[:5]:
                    links = await _links(github, run.id, run.attempt, run.started)
                    if links:
                        text = f"{self._summary(run)}\n{links}"
                        break
        except (GitHubError, HTTPError) as exc:
            self._backoff(exc)
            text = "暂时无法获取 GitHub Actions 数据，请检查 Actions 读取权限或稍后重试。"
        if self._allowed(user_id, command):
            await msg.reply_text(text, link_preview_options=_NO_PREVIEW)

    def _summary(self, run: _Run) -> str:
        return f"{run.title}\nhttps://github.com/{self.repo}/actions/runs/{run.id}"

    def _record(self, runs: list[_Run]) -> None:
        # Re-runs keep their id, and an older run can finish after a newer one.
        with self.db:
            self.db.execute("BEGIN")
            for run in reversed(runs):
                if not self.db.execute(
                    "INSERT INTO build_seen VALUES (?,?,?) ON CONFLICT(repo,run) DO UPDATE SET "
                    "attempt=excluded.attempt WHERE attempt<excluded.attempt", (self.repo, run.id, run.attempt),
                ).rowcount:
                    continue
                task = "analyze" if run.result in ("failure", "timed_out") else "ready"
                self._queue(run, "builds", task)
                if run.trusted:
                    self._queue(run, "artifacts", "links")
            self.db.execute("UPDATE build_feeds SET ready=1 WHERE repo=? AND ready=0", (self.repo,))

    def _queue(self, run: _Run, kind: str, task: str) -> None:
        feeds = self.db.execute("SELECT id FROM build_feeds WHERE repo=? AND kind=? AND ready=1",
                                (self.repo, kind)).fetchall()
        if not feeds:
            return
        event = self.db.execute(
            "INSERT INTO build_events(repo,run,attempt,task,started,text,queued) VALUES (?,?,?,?,?,?,?)",
            (self.repo, run.id, run.attempt, task, run.started, self._summary(run), int(time.time())),
        ).lastrowid
        self.db.executemany("INSERT INTO build_pending(event,feed) VALUES (?,?)", ((event, f[0]) for f in feeds))

    async def _prepare(self, github: GitHub, llm: Summarizer) -> None:
        rows = self.db.execute(
            "SELECT e.*, s.attempt AS latest FROM build_events e JOIN build_seen s USING(repo,run) "
            "WHERE repo=? AND task!='ready' AND due<=? ORDER BY id LIMIT 4", (self.repo, int(time.time())),
        ).fetchall()
        for row in rows:
            if not self.db.execute("SELECT 1 FROM build_pending WHERE event=?", (row['id'],)).fetchone():
                continue
            if row["latest"] != row["attempt"]:
                # /logs refers to the most recent attempt, not necessarily this failure.
                self.db.execute("DELETE FROM build_events WHERE id=?", (row["id"],))
                continue
            try:
                if row["task"] == "links":
                    extra = await _links(github, row["run"], row["attempt"], row["started"])
                else:
                    extra = await analyze_build(github, llm, row["run"])
            except UsageLimit:
                # Background polls have no PTB update; keep delivering the build status.
                extra = "AI 分析已达用量限制，可稍后使用 /buildlog 查看。"
            except (GitHubError, HTTPError) as exc:
                self._backoff(exc)
                if row["errors"] < 3:
                    self.db.execute("UPDATE build_events SET errors=errors+1,due=? WHERE id=?",
                                    (int(time.time()) + _INTERVAL * 2**row["errors"], row["id"]))
                    if time.monotonic() < self._resume:
                        break
                    continue
                extra = "日志分析暂不可用。" if row["task"] == "analyze" else ""
            if extra:
                self.db.execute("UPDATE build_events SET task='ready',text=? WHERE id=?",
                                (row["text"] + "\n" + extra, row["id"]))
            else:
                self.db.execute("DELETE FROM build_events WHERE id=?", (row["id"],))

    async def _deliver(self, bot: Bot) -> None:
        rows = self.db.execute(
            "SELECT p.*,e.text,f.user,f.kind FROM build_pending p JOIN build_events e ON e.id=p.event "
            "JOIN build_feeds f ON f.id=p.feed WHERE e.repo=? AND e.task='ready' AND p.due<=? "
            "ORDER BY p.due,p.event LIMIT 40", (self.repo, int(time.time())),
        ).fetchall()
        for row in rows:
            key = row["event"], row["feed"]
            if self._allowed(row["user"], row["kind"]) and self.db.execute(
                "SELECT 1 FROM build_pending WHERE event=? AND feed=?", key,
            ).fetchone():
                try:
                    await bot.send_message(chat_id=row["user"], text=row["text"], link_preview_options=_NO_PREVIEW)
                except RetryAfter:
                    raise
                except TelegramError as exc:
                    log.warning("构建通知发送失败：%s", type(exc).__name__)
                    self.db.execute("UPDATE build_pending SET due=? WHERE event=? AND feed=?",
                                    (int(time.time()) + _INTERVAL, *key))
                    continue
            self.db.execute("DELETE FROM build_pending WHERE event=? AND feed=?", key)

    def _cleanup(self) -> None:
        self.db.execute("DELETE FROM build_events WHERE repo=? AND (queued<? OR NOT EXISTS "
                        "(SELECT 1 FROM build_pending WHERE event=build_events.id))",
                        (self.repo, int(time.time()) - 7 * 86400))

    async def poll(self, bot: Bot, github: GitHub, llm: Summarizer) -> None:
        if not self._configured(github):
            return
        feeds = self.db.execute("SELECT * FROM build_feeds WHERE repo=?", (self.repo,)).fetchall()
        for feed in feeds:
            if not self._allowed(feed["user"], feed["kind"]):
                self.db.execute("DELETE FROM build_feeds WHERE id=?", (feed["id"],))
        self._cleanup()
        if not self.db.execute("SELECT 1 FROM build_feeds WHERE repo=?", (self.repo,)).fetchone():
            return
        if time.monotonic() >= self._resume:
            try:
                self._record(await _runs(github))
            except (GitHubError, HTTPError) as exc:
                self._backoff(exc)
        if time.monotonic() >= self._resume:
            await self._prepare(github, llm)
        await self._deliver(bot)
        self._cleanup()

    async def run(self, bot: Bot, github: GitHub, llm: Summarizer) -> None:
        while True:
            delay = _INTERVAL
            try:
                await self.poll(bot, github, llm)
            except RetryAfter as exc:
                wait = exc.retry_after
                delay = max(delay, wait.total_seconds() if isinstance(wait, timedelta) else wait)
            except Exception as exc:
                log.warning("构建轮询失败：%s", type(exc).__name__)
            await asyncio.sleep(delay)
