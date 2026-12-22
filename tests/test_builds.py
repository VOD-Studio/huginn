import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from telegram.error import TimedOut

from huginn.builds import Builds
from huginn.store import Store
from huginn.usage import UsageLimit

REPO = "org/project"
CFG = SimpleNamespace(github_repo=REPO, admin_ids={42, 43})


def run(number, result="success", **changes):
    return {"id": number, "run_attempt": 1, "status": "completed", "conclusion": result, "name": "Build",
            "head_branch": "main", "head_repository": {"full_name": REPO}, "event": "push", **changes}


def message(user):
    return SimpleNamespace(chat_id=user, reply_text=AsyncMock())


@pytest.fixture
def actions(tmp_path, monkeypatch):
    runs, requests, artifacts = [], [], {}
    analysis = AsyncMock(return_value="修复建议：检查依赖")
    monkeypatch.setattr("huginn.builds.analyze_build", analysis)

    def respond(req):
        assert req.url.host == "api.github.com"
        path = req.url.path.removeprefix(f"/repos/{REPO}/actions/")
        requests.append(path)
        if path == "runs":
            assert req.url.params["status"] == "completed"
            return httpx.Response(200, json={"workflow_runs": runs})
        assert path.startswith("runs/") and path.endswith("/artifacts")
        result = artifacts[int(path.split("/")[1])]
        return result if isinstance(result, httpx.Response) else httpx.Response(200, json={"artifacts": result})

    http = httpx.AsyncClient(base_url="https://api.github.com", transport=httpx.MockTransport(respond),
                             headers={"Authorization": "Bearer secret"}, follow_redirects=True)
    store = Store(tmp_path / "builds.db")
    users = {45, 46}
    yield SimpleNamespace(store=store, worker=Builds(CFG, store, users), users=users,
                          github=SimpleNamespace(repo=REPO, client=http), bot=SimpleNamespace(send_message=AsyncMock()),
                          requests=requests, analysis=analysis, runs=runs, artifacts=artifacts)
    asyncio.run(http.aclose())
    store.close()


def test_private_commands_access_and_usage(actions):
    a = actions

    async def scenario():
        cmd = a.worker.command
        group, viewer, admin = message(-4), message(45), message(43)
        await cmd(group, a.github, None, 43, "builds", "on")
        await cmd(viewer, a.github, None, 45, "buildlog", "17")
        await cmd(viewer, a.github, None, 45, "builds", "on")
        await cmd(message(99), a.github, None, 99, "artifacts", "on")
        await a.worker.poll(a.bot, a.github, None)
        assert not a.requests
        group.reply_text.assert_not_awaited()
        viewer.reply_text.assert_not_awaited()
        for arg in ("-1", "1/../../", "0", "9" * 300):
            await cmd(admin, a.github, None, 43, "buildlog", arg)
        a.analysis.assert_not_awaited()
        await cmd(admin, a.github, None, 43, "buildlog", "17")
        a.analysis.assert_awaited_once_with(a.github, None, 17)
        assert "检查依赖" in admin.reply_text.await_args.args[0]
        a.analysis.side_effect = UsageLimit("已达上限")
        with pytest.raises(UsageLimit):
            await cmd(admin, a.github, None, 43, "buildlog", "18")
        a.runs.append(run(87, "failure", html_url="https://evil.invalid"))
        await cmd(admin, a.github, None, 43, "builds", "")
        text = admin.reply_text.await_args.args[0]
        assert "失败" in text and "/runs/87" in text and "evil" not in text

    asyncio.run(scenario())


def test_late_completion_rerun_and_retry_without_reanalysis(actions, monkeypatch):
    a = actions
    now = 1000
    monkeypatch.setattr("huginn.builds.time", SimpleNamespace(time=lambda: now, monotonic=lambda: now))

    async def scenario():
        nonlocal now
        for uid in (42, 43):
            msg = message(uid)
            await a.worker.command(msg, a.github, None, uid, "builds", "on")
            assert "AI" in msg.reply_text.await_args.args[0]
        a.runs.extend([run(22, "failure"), run(18, "failure", status="in_progress")])
        await a.worker.poll(a.bot, a.github, None)
        a.bot.send_message.assert_not_awaited()
        a.analysis.assert_not_awaited()
        a.runs[1] = run(18, "failure")
        a.bot.send_message.side_effect = [TimedOut(), None]
        await a.worker.poll(a.bot, a.github, None)
        a.analysis.assert_awaited_once_with(a.github, None, 18)
        calls = a.bot.send_message.await_args_list
        assert {c.kwargs["chat_id"] for c in calls} == {42, 43}
        assert all("检查依赖" in c.kwargs["text"] for c in calls)
        path = a.store.path
        a.store.close()
        reopened = Store(path)
        try:
            worker = Builds(CFG, reopened, a.users)
            a.bot.send_message = AsyncMock()
            now += 360
            await worker.poll(a.bot, a.github, None)
            await worker.poll(a.bot, a.github, None)
            a.bot.send_message.assert_awaited_once_with(**calls[0].kwargs)
            a.analysis.assert_awaited_once()
            await worker.command(message(43), None, None, 43, "builds", "off")
            a.runs[1] = run(18, run_attempt=2)
            await worker.poll(a.bot, a.github, None)
            assert a.bot.send_message.await_count == 2
            assert a.bot.send_message.await_args.kwargs["chat_id"] == 42
            assert "成功" in a.bot.send_message.await_args.kwargs["text"]
        finally:
            reopened.close()

    asyncio.run(scenario())


def test_artifacts_trust_expiry_and_revocation(actions):
    a = actions

    async def scenario():
        viewer = message(45)
        await a.worker.command(viewer, a.github, None, 45, "artifacts", "on")
        await a.worker.poll(a.bot, a.github, None)
        a.runs.extend([run(9, event="pull_request"), run(8, event="pull_request_target"),
                       run(7, head_repository={"full_name": "fork/project"}), run(6, "failure"),
                       run(5, run_attempt=2, run_started_at="2026-01-02T00:00:00Z")])
        item = {"id": 12, "name": "Build-HAP", "expired": False, "created_at": "2026-01-03T00:00:00Z",
                "archive_download_url": "https://evil.invalid/?token=secret"}
        a.artifacts[5] = [item, dict(item, id=13, expired=True), dict(item, id="14/../"),
                          dict(item, id=15, workflow_run={"id": 9}), dict(item, id=16, created_at="2026-01-01T00:00:00Z")]
        await a.worker.poll(a.bot, a.github, None)
        a.analysis.assert_not_awaited()
        a.bot.send_message.assert_awaited_once()
        result = a.bot.send_message.await_args.kwargs
        assert result["chat_id"] == 45 and "登录 GitHub" in result["text"]
        assert f"https://github.com/{REPO}/actions/runs/5/artifacts/12" in result["text"]
        assert result["text"].count("/artifacts/") == 1 and "secret" not in result["text"]
        await a.worker.command(viewer, a.github, None, 45, "artifacts", "")
        assert viewer.reply_text.await_args.args[0] == result["text"]
        a.users.remove(45)
        a.runs.insert(0, run(10))
        await a.worker.poll(a.bot, a.github, None)
        assert a.requests == ["runs", "runs", "runs/5/artifacts", "runs", "runs/5/artifacts"]
        a.bot.send_message.assert_awaited_once()

    asyncio.run(scenario())


def test_artifact_redirect_is_not_followed_and_unsubscribe_cancels_retry(actions, monkeypatch):
    a = actions
    now = 1000
    monkeypatch.setattr("huginn.builds.time", SimpleNamespace(time=lambda: now, monotonic=lambda: now))

    async def scenario():
        nonlocal now
        for uid in (45, 46):
            await a.worker.command(message(uid), a.github, None, uid, "artifacts", "on")
        await a.worker.poll(a.bot, a.github, None)
        a.runs.append(run(19))
        a.artifacts[19] = httpx.Response(302, headers={"Location": "https://evil.invalid/secret"})
        await a.worker.poll(a.bot, a.github, None)
        a.bot.send_message.assert_not_awaited()
        await a.worker.command(message(45), a.github, None, 45, "artifacts", "off")
        await a.worker.command(message(45), a.github, None, 45, "artifacts", "on")
        a.artifacts[19] = [{"id": 77, "expired": False, "name": "HAP"}]
        now += 360
        await Builds(CFG, a.store, a.users).poll(a.bot, a.github, None)
        a.bot.send_message.assert_awaited_once()
        assert a.bot.send_message.await_args.kwargs["chat_id"] == 46

    asyncio.run(scenario())
