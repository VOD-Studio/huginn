import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
from telegram.error import Forbidden

from huginn.notifications import Notifications
from huginn.releases import Releases
from huginn.store import Store


REPO = "org/project"
SHA = "a" * 40


def release(n, body="", **extra):
    return {"id": n, "tag_name": f"v{n}", "body": body, "draft": False, "prerelease": False,
            "published_at": f"2026-01-{n:02}T00:00:00Z", **extra}


def config(*users):
    return SimpleNamespace(github_repo=REPO, chat_user_ids=set(users))


def client(handler):
    return httpx.AsyncClient(base_url="https://api.github.com", transport=httpx.MockTransport(handler))


def test_topics_opt_in_baseline_retry_and_leave(tmp_path):
    async def run():
        path = tmp_path / "groups.db"
        cfg = config()
        store = Store(path)
        for chat in (-1, -2, -3, -4):
            store.enable_chat(chat, "群")
        worker = Releases(cfg, store, Notifications(cfg, [store]))
        worker.set_group(-1, 17, True)
        worker.set_group(-2, None, True)
        worker.set_group(-3, None, True)
        worker.set_group(-3, None, False)
        assert "-1 · 话题 17" in worker.groups_text() and "-3" not in worker.groups_text()
        items = [release(1), release(9, prerelease=True), release(8, draft=True)]

        def respond(req):
            assert req.url.path == f"/repos/{REPO}/releases"
            return httpx.Response(200, json=items)

        delivered = []

        async def send(**kw):
            if kw["chat_id"] == -2:
                raise Forbidden("blocked")
            delivered.append(kw)

        async with client(respond) as http:
            gh = SimpleNamespace(repo=REPO, client=http)
            bot = SimpleNamespace(send_message=send)
            await worker.poll(bot, gh)
            assert not delivered
            worker.set_group(-1, 17, True)  # Repeating on must not lose releases since the last poll.
            items.append(release(2))
            worker.set_group(-3, None, True)  # New group baselines independently.
            await worker.poll(bot, gh)
            assert [(x["chat_id"], x["message_thread_id"]) for x in delivered] == [(-1, 17)]
            assert f"https://github.com/{REPO}/releases/tag/v2" in delivered[0]["text"]
            store.close()
            store = Store(path)
            worker = Releases(cfg, store, Notifications(cfg, [store]))
            bot.send_message = AsyncMock()
            await worker.poll(bot, gh)
            await worker.poll(bot, gh)
            assert [c.kwargs["chat_id"] for c in bot.send_message.await_args_list] == [-2]
            store.disable_chat(-1)
            store.enable_chat(-1, "重新加入")
            store.migrate_chat(-2, -3)
            store.enable_chat(-2, "旧群")
            items.append(release(3))
            await worker.poll(bot, gh)
            assert bot.send_message.await_count == 1
            store.close()

    asyncio.run(run())


def test_fix_evidence_closed_issues_only_and_live_permissions(tmp_path):
    async def run():
        cfg = config(42, 43, 44, 45)
        path = tmp_path / "primary.db"
        store, secondary = Store(path), Store(":memory:")
        draft = secondary.add_draft(secondary.add_job("chat", "原文"), "标题", "内容", [], creator_id=42)
        secondary.mark_created(draft.id, f"https://github.com/{REPO}/issues/7")
        notifications = Notifications(cfg, [store, secondary])
        for number in range(7, 17):
            notifications.created(43, number)
        notifications.created(44, 7)
        notifications.created(45, 7)
        notifications.created(42, 8)
        store.set_subscription(REPO, 8, 42, None)
        worker = Releases(cfg, store, notifications)
        items = [release(1, "Fixes #7")]
        checked = []

        def respond(req):
            assert req.url.host == "api.github.com"
            path = req.url.path.removeprefix(f"/repos/{REPO}/")
            if path == "releases":
                return httpx.Response(200, json=items)
            if path == "compare/v1...v2":
                return httpx.Response(200, json={"commits": [
                    {"sha": SHA, "commit": {"message": "Resolved ORG/project#8\nFixes other/project#12"}},
                    {"sha": SHA, "commit": {"message": 'Revert "Closes #13"'}},
                ]})
            assert path.startswith("issues/")
            number = int(path.split("/")[1])
            checked.append(number)
            if number == 7:
                notifications.users.discard(44)
                store.set_subscription(REPO, 7, 45, None)
            issue = {"number": number, "state": "open" if number == 9 else "closed", "updated_at": "now",
                     "title": "private issue", "labels": [], "body": "private details"}
            if number == 10:
                issue["pull_request"] = {}
            if number == 11:
                issue["state_reason"] = "not_planned"
            return httpx.Response(200, json=issue)

        delivered = []

        async def send(chat_id, text, **kwargs):
            if chat_id == 43 and "#7" in text:
                raise Forbidden("blocked")
            delivered.append((chat_id, text))

        async with client(respond) as http:
            gh = SimpleNamespace(repo=REPO, client=http)
            bot = SimpleNamespace(send_message=send)
            await worker.poll(bot, gh)
            assert not checked and not delivered
            items.append(release(2, "Fixes: #7\nClosed #9\nFix #10\nResolves https://github.com/org/project/issues/11\n"
                                 "fix: crash (#14)\nnot fixed #15\nFixes https://github.com/org/project/pull/16"))
            await worker.poll(bot, gh)
            assert sorted(checked) == [7, 8, 9, 10, 11]
            assert len(delivered) == 2
            messages = dict(delivered)
            assert f"/{REPO}/issues/7" in messages[42]
            assert f"/{REPO}/issues/8" in messages[43] and f"/{REPO}/commit/{SHA}" in messages[43]
            assert all("/releases/tag/v2" in text and "private details" not in text for _, text in delivered)
            store.close()
            store = Store(path)
            worker = Releases(cfg, store, Notifications(cfg, [store, secondary]))
            bot.send_message = AsyncMock()
            await worker.poll(bot, gh)
            await worker.poll(bot, gh)
            bot.send_message.assert_awaited_once()
            assert bot.send_message.await_args.kwargs["chat_id"] == 43
            assert "#7" in bot.send_message.await_args.kwargs["text"]
        secondary.close()
        store.close()

    asyncio.run(run())


def test_empty_baseline_transient_failure_and_cancel_pending_group():
    async def run():
        cfg = config(42)
        store = Store(":memory:")
        notifications = Notifications(cfg, [store])
        notifications.created(42, 3)
        worker = Releases(cfg, store, notifications)
        store.enable_chat(-1, "群")
        worker.set_group(-1, 6, True)
        items = []
        failures = [True, False]

        def respond(req):
            if req.url.path.endswith("/releases"):
                return httpx.Response(200, json=items)
            assert req.url.path.endswith("/issues/3")
            if failures.pop(0):
                return httpx.Response(503)
            return httpx.Response(200, json={"number": 3, "title": "bug", "state": "closed", "updated_at": "t", "labels": []})

        async with client(respond) as http:
            gh = SimpleNamespace(repo=REPO, client=http)
            bot = SimpleNamespace(send_message=AsyncMock(side_effect=Forbidden("blocked")))
            await worker.poll(bot, gh)
            items.append(release(1, "Closes #3"))
            await worker.poll(bot, gh)
            assert bot.send_message.await_args.kwargs["chat_id"] == -1
            store.disable_chat(-1)
            store.enable_chat(-1, "群")
            worker.set_group(-1, 8, True)
            bot.send_message = AsyncMock()
            await worker.poll(bot, gh)
            bot.send_message.assert_awaited_once()
            assert bot.send_message.await_args.kwargs["chat_id"] == 42
        store.close()

    asyncio.run(run())
