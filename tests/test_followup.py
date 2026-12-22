import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
from telegram.error import NetworkError, RetryAfter

from huginn import releases
from huginn.notifications import Notifications
from huginn.releases import Releases
from huginn.store import Store


REPO = "org/project"


def worker(store):
    cfg = SimpleNamespace(github_repo=REPO, chat_user_ids={11, 12, 13, 14, 21, 22}, admin_ids={21, 22})
    return Releases(cfg, store, Notifications(cfg, [store]))


def release(n, **kwargs):
    return {"id": n, "tag_name": f"v{n}", "published_at": f"2026-03-{n:02}T00:00:00Z", "draft": False,
            "prerelease": False, **kwargs}


def client(handler):
    return httpx.AsyncClient(base_url="https://api.github.com", transport=httpx.MockTransport(handler))


def test_download_channels_packages_and_rate_limit():
    async def run():
        store = Store(":memory:")
        service = worker(store)
        msg = SimpleNamespace(reply_text=AsyncMock())
        calls = []
        limited = False

        def respond(req):
            assert req.url.host == "api.github.com" and req.url.path == f"/repos/{REPO}/releases"
            calls.append(req.url.params["page"])
            if limited:
                return httpx.Response(429, headers={"Retry-After": "300"}, text="private error")
            if calls[-1] == "2":
                return httpx.Response(200, json=[release(1, prerelease=True)])
            return httpx.Response(200, headers={"Link": '<https://evil.example>; rel="next"'}, json=[
                release(4, draft=True), release(3, tag_name="v3/arm&64", html_url="https://evil.example", assets=[
                    {"state": "uploaded", "name": "ark.hap", "browser_download_url": "https://evil.example"},
                    {"state": "uploaded", "name": "../escape.hap"}, {"state": "open", "name": "bad.app"},
                ]), release(2),
            ])

        async with client(respond) as http:
            github = SimpleNamespace(client=http, repo=REPO)
            await service.download(msg, github, "")
            text = msg.reply_text.await_args.args[0]
            assert f"https://github.com/{REPO}/releases/tag/v3%2Farm%2664" in text
            assert "测试版" in text and "/tag/v1" in text and "evil" not in text and "v2" not in text and "v4" not in text
            buttons = msg.reply_text.await_args.kwargs["reply_markup"].inline_keyboard
            assert [btn.url for row in buttons for btn in row] == [
                f"https://github.com/{REPO}/releases/download/v3%2Farm%2664/ark.hap",
            ]
            await service.download(msg, github, "stable")
            assert "测试版" not in msg.reply_text.await_args.args[0]
            assert calls == ["1", "2", "1"]
            await service.download(msg, github, "beta")
            assert "正式版" not in msg.reply_text.await_args.args[0]
            assert msg.reply_text.await_args.kwargs["reply_markup"] is None
            limited = True
            await service.download(msg, github, "other")
            assert "用法" in msg.reply_text.await_args.args[0]
            await service.download(msg, github, "")
            assert "private error" not in msg.reply_text.await_args.args[0]
            await service.download(msg, github, "")
            assert calls == ["1", "2", "1", "1", "2", "1"] and "限流" in msg.reply_text.await_args.args[0]
        store.close()

    asyncio.run(run())


def callback(user, message_id, chat=None):
    return SimpleNamespace(from_user=SimpleNamespace(id=user), answer=AsyncMock(), edit_message_text=AsyncMock(),
                           message=SimpleNamespace(chat_id=chat or user, message_id=message_id))


def test_delayed_private_followup_restart_permissions_and_feedback(tmp_path, monkeypatch):
    async def run():
        now = 1000
        monkeypatch.setattr(releases, "time", SimpleNamespace(time=lambda: now, monotonic=lambda: now))
        path = tmp_path / "primary.db"
        store = Store(path)
        service = worker(store)
        for user in (11, 12, 13, 14):
            service.notifications.created(user, 7)
        items = []

        def respond(req):
            assert req.method == "GET"
            if req.url.path.endswith("/releases"):
                return httpx.Response(200, json=items)
            assert req.url.path.endswith("/issues/7")
            return httpx.Response(200, json={"number": 7, "title": "bug", "state": "closed", "updated_at": "t", "labels": []})

        async with client(respond) as http:
            gh = SimpleNamespace(client=http, repo=REPO)
            bot = SimpleNamespace(send_message=AsyncMock())
            await service.poll(bot, gh)
            items.append(release(1, body="Fixes #7"))
            await service.poll(bot, gh)
            store.set_subscription(REPO, 7, 13, None)
            store.close()
            store = Store(path)
            service = worker(store)
            service.notifications.users.remove(14)
            bot.send_message.reset_mock()
            now += 48 * 3600 - 1
            await service.poll(bot, gh)
            bot.send_message.assert_not_awaited()
            now += 1
            bot.send_message.side_effect = [RetryAfter(20), SimpleNamespace(message_id=101), SimpleNamespace(message_id=102)]
            await service.poll(bot, gh)
            await service.poll(bot, gh)
            assert bot.send_message.await_count == 1
            now += 21
            await service.poll(bot, gh)
            await service.poll(bot, gh)
            assert bot.send_message.await_count == 3
            prompts = bot.send_message.await_args_list[1:]
            assert {c.kwargs["chat_id"] for c in prompts} == {11, 12}
            user, other = (c.kwargs["chat_id"] for c in prompts)
            yes, no = (b.callback_data.split(":", 1)[1] for b in prompts[0].kwargs["reply_markup"].inline_keyboard[0])
            other_yes = prompts[1].kwargs["reply_markup"].inline_keyboard[0][0].callback_data.split(":", 1)[1]
            for query in (callback(other, 101), callback(user, 101, -123), callback(user, 102)):
                await service.callback(query, no)
                query.edit_message_text.assert_not_awaited()
            service.notifications.users.remove(user)
            query = callback(user, 101)
            await service.callback(query, no)
            query.edit_message_text.assert_not_awaited()
            service.notifications.users.add(user)
            await service.callback(query, no)
            text = query.edit_message_text.await_args.args[0]
            assert "/comment 7" in text and "/reopen 7" in text
            await service.callback(query, yes)
            assert query.edit_message_text.await_count == 1
            await service.callback(callback(other, 102), other_yes)
            store.close()
            store = Store(path)
            service = worker(store)
            results = store.db.execute("SELECT recipient, number, tag, feedback FROM release_followups WHERE feedback IS NOT NULL")
            assert set(map(tuple, results)) == {(user, 7, "v1", "no"), (other, 7, "v1", "yes")}
            bot.send_message = AsyncMock(side_effect=[NetworkError("offline"), None, None])
            await service.poll(bot, gh)
            await service.poll(bot, gh)
            assert bot.send_message.await_count == 2
            now += 301
            await service.poll(bot, gh)
            calls = bot.send_message.await_args_list
            assert {c.kwargs["chat_id"] for c in calls} == {21, 22}
            assert calls[0].kwargs["chat_id"] == calls[2].kwargs["chat_id"]
            assert all("仍未解决" in c.kwargs["text"] and "#7" in c.kwargs["text"] for c in calls)
        store.close()

    asyncio.run(run())
