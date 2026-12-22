import asyncio
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import httpx
from telegram.error import Forbidden

from huginn.reports import Reports
from huginn.store import Store


REPO = "org/project"
CFG = SimpleNamespace(admin_ids={7, 8}, github_repo=REPO, tz=ZoneInfo("Asia/Shanghai"))


def message(uid=7, kind="private"):
    return SimpleNamespace(chat_id=uid, chat=SimpleNamespace(type=kind), reply_text=AsyncMock())


def client(handler):
    return httpx.AsyncClient(base_url="https://api.github.com", transport=httpx.MockTransport(handler))


def issue_result(state="closed"):
    return {"total_count": 9, "items": [{"number": 5, "title": "连接失败 token=secret", "labels": [],
            "state": state, "updated_at": "2026-03-03T01:00:00Z", "repository_url": f"https://api.github.com/repos/{REPO}"}]}


def commit(n, title):
    return {"sha": f"{n:040x}", "commit": {"message": title + "\nprivate body"}}


def test_daily_per_admin_retry_restart_and_catchup(tmp_path):
    async def run():
        path = tmp_path / "reports.db"
        store = Store(path)
        worker = Reports(CFG, store)
        worker._due = lambda: date(2026, 3, 1)
        bot = SimpleNamespace(send_message=AsyncMock(side_effect=[Forbidden("blocked"), None]))
        periods = []

        def respond(req):
            if req.url.path == "/search/issues":
                query = req.url.params["q"]
                assert query.startswith(f"repo:{REPO} is:issue ")
                return httpx.Response(200, json=issue_result("open" if "is:open" in query else "closed"))
            assert req.url.path == f"/repos/{REPO}/commits"
            periods.append((req.url.params["since"], req.url.params["until"]))
            return httpx.Response(200, json=[commit(1, "fix: 修复连接")])

        async with client(respond) as http:
            gh = SimpleNamespace(repo=REPO, client=http)
            for uid in (7, 8):
                await worker.command(message(uid), gh, "daily", "on", uid)
            await worker.poll(bot, gh)
            assert not periods
            worker._due = lambda: date(2026, 3, 2)
            await worker.command(message(), gh, "daily", "on", 7)
            await worker.poll(bot, gh)
            assert periods == [("2026-03-01T16:00:00Z", "2026-03-02T15:59:59Z")]
            failed, delivered = bot.send_message.await_args_list
            text = delivered.kwargs["text"]
            assert all(label in text for label in ("新建 Issue：9", "关闭 Issue：9", "当前待处理 Issue：9", "修复连接"))
            assert "secret" not in text and "private body" not in text
            store.close()
            store = Store(path)
            worker = Reports(CFG, store)
            worker._due = lambda: date(2026, 3, 3)
            bot.send_message = AsyncMock()
            await worker.poll(bot, gh)
            await worker.poll(bot, gh)
            await worker.poll(bot, gh)
            sent = bot.send_message.await_args_list
            assert [call.kwargs["chat_id"] for call in sent] == [failed.kwargs["chat_id"], delivered.kwargs["chat_id"], failed.kwargs["chat_id"]]
            assert sent[0].kwargs["text"] == text and "2026-03-03 00:00" in sent[2].kwargs["text"]
            for uid in (7, 8):
                await worker.command(message(uid), None, "daily", "off", uid)
            worker._due = lambda: date(2026, 3, 4)
            await worker.poll(bot, gh)
            assert bot.send_message.await_count == 3
        store.close()

    asyncio.run(run())


def test_incomplete_search_retries_and_off_while_fetching():
    async def run():
        store = Store(":memory:")
        worker = Reports(CFG, store)
        worker._due = lambda: date(2026, 3, 1)
        bot = SimpleNamespace(send_message=AsyncMock())
        msg = message()
        queries = []

        async def respond(req):
            if req.url.path == "/search/issues":
                queries.append(req.url.params["q"])
                return httpx.Response(200, json={**issue_result(), "incomplete_results": len(queries) == 1})
            await worker.command(msg, None, "daily", "off", 7)
            return httpx.Response(200, json=[])

        async with client(respond) as http:
            gh = SimpleNamespace(repo=REPO, client=http)
            await worker.command(msg, gh, "daily", "on", 7)
            worker._due = lambda: date(2026, 3, 2)
            await worker.poll(bot, gh)
            await worker.poll(bot, gh)
            assert queries[0] == queries[1] and "created:" in queries[0]
            bot.send_message.assert_not_awaited()
        store.close()

    asyncio.run(run())


def test_changelog_stable_range_grouping_links_and_splitting():
    async def run():
        def respond(req):
            if req.url.path.endswith("/releases"):
                return httpx.Response(200, json=[{"id": n, "tag_name": f"v{n}", "draft": n == 5, "prerelease": n == 4,
                    "published_at": f"2026-03-0{n}T01:00:00Z"} for n in (1, 5, 3, 4, 2)])
            if req.url.path == "/search/issues":
                assert "is:closed closed:2026-03-02T01:00:01Z..2026-03-03T01:00:00Z" in req.url.params["q"]
                return httpx.Response(200, json=issue_result())
            assert req.url.path == f"/repos/{REPO}/compare/v2...v3"
            return httpx.Response(200, json={"total_commits": 70, "commits": [commit(1, "feat: 分流"),
                commit(2, "fix(ui): 黑屏"), *[commit(n, "文档" * 80) for n in range(3, 51)]]})

        store = Store(":memory:")
        msg = message()
        async with client(respond) as http:
            await Reports(CFG, store).command(msg, SimpleNamespace(repo=REPO, client=http), "changelog", "", 7)
        parts = [c.args[0] for c in msg.reply_text.await_args_list]
        text = "\n".join(parts)
        assert len(parts) > 1 and all(len(part.encode("utf-16-le")) <= 8192 for part in parts)
        assert "新增功能\n• feat: 分流" in text and "问题修复\n• fix(ui): 黑屏" in text
        assert "70 条提交（展示 50 条）" in text and "不代表均在此版本修复" in text
        assert f"https://github.com/{REPO}/commit/{50:040x}" in text and f"https://github.com/{REPO}/issues/5" in text
        assert "secret" not in text and "private body" not in text
        store.close()

    asyncio.run(run())


def test_private_admin_only_and_explicit_tag_dates():
    async def run():
        store = Store(":memory:")
        worker = Reports(CFG, store)
        calls = []

        def respond(req):
            calls.append(req.url.path)
            if "/releases/tags/" in req.url.path:
                return httpx.Response(404)
            if "/commits/refs/tags/" in req.url.path:
                day = req.url.path[-1]
                return httpx.Response(200, json={"commit": {"committer": {"date": f"2026-01-0{day}T00:00:00Z"}}})
            if req.url.path == "/search/issues":
                assert "closed:2026-01-01T00:00:01Z..2026-01-02T00:00:00Z" in req.url.params["q"]
                return httpx.Response(200, json={"total_count": 0, "items": []})
            assert req.url.path.endswith("/compare/v1...v2")
            return httpx.Response(200, json={"total_commits": 0, "commits": []})

        async with client(respond) as http:
            gh = SimpleNamespace(repo=REPO, client=http)
            for msg, uid in ((message(-9, "group"), 7), (message(8), 7), (message(9), 9)):
                await worker.command(msg, gh, "daily", "on", uid)
                await worker.command(msg, gh, "changelog", "", uid)
                assert "仅管理员" in msg.reply_text.await_args.args[0]
            msg = message()
            await worker.command(msg, gh, "daily", "status", 7)
            assert "已关闭" in msg.reply_text.await_args.args[0]
            await worker.command(msg, gh, "changelog", "v1 ../other", 7)
            assert not calls
            await worker.command(msg, gh, "changelog", "v1..v2", 7)
            assert "v1 → v2" in msg.reply_text.await_args.args[0]
        store.close()

    asyncio.run(run())
